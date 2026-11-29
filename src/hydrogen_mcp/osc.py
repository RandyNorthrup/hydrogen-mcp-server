"""Hydrogen 1.2.7 live controls and OSC feedback."""

import re
import socket
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from time import monotonic, sleep

LOOPBACK = "127.0.0.1"
PREFIX = "/Hydrogen/"
OSC_ALIGNMENT = 4
FEEDBACK_SECONDS = 0.2
READY_POLL_SECONDS = 0.25
WAVE_GAP_SECONDS = 0.3
SETTLE_SECONDS = 1.0
FEEDBACK_PACKET_LIMIT = 8000
FEEDBACK_NAME = re.compile(
    r"(?:MASTER_VOLUME_ABSOLUTE|TOGGLE_METRONOME|MUTE_TOGGLE|(?:STRIP_VOLUME_ABSOLUTE|PAN_ABSOLUTE(?:_SYM)?|STRIP_MUTE_TOGGLE|STRIP_SOLO_TOGGLE)/[1-9][0-9]{0,3})"
)


@dataclass(frozen=True)
class Number:
    label: str
    low: float
    high: float
    integral: bool = False

    def validate(self, value: float) -> None:
        if not self.low <= value <= self.high or (
            self.integral and not value.is_integer()
        ):
            raise ValueError(
                f"{self.label} must be {'an integer' if self.integral else 'a number'} between {self.low} and {self.high}."
            )


@dataclass(frozen=True)
class Control:
    meaning: str
    arguments: tuple[Number, ...] = ()
    strip: bool = False


INDEX = Number("zero-based index", 0, 65_535, True)
BAR = Number("zero-based song column", 0, 4095, True)
BPM = Number("BPM", 10, 400)
TOGGLE = Number("enabled (0 or 1)", 0, 1, True)
VOLUME = Number("volume", 0, 1.5)
DIRECTION = Number("direction (-1 or 1)", -1, 1, True)
VOLUME_STEP = Number("volume change (-1, 0 to reset, or 1)", -1, 1, True)
NOTE_NUMBER = Number("MIDI note", 36, 127, True)
CONTROLS = {
    "PLAY": Control("Start playback"),
    "STOP": Control("Stop playback and rewind"),
    "PAUSE": Control("Pause at the current position"),
    "PLAY_STOP_TOGGLE": Control("Toggle playback and stop"),
    "PLAY_PAUSE_TOGGLE": Control("Toggle playback and pause"),
    "RECORD_READY": Control("Arm recording"),
    "RECORD_STROBE": Control("Start recording"),
    "RECORD_STROBE_TOGGLE": Control("Toggle recording"),
    "RECORD_EXIT": Control("Stop recording"),
    "NEXT_BAR": Control("Move forward by one bar"),
    "PREVIOUS_BAR": Control("Move back by one bar"),
    "RELOCATE": Control("Seek to a song column", (BAR,)),
    "BPM": Control("Set tempo when Hydrogen uses the song tempo", (BPM,)),
    "BPM_INCR": Control("Increase BPM", (Number("BPM adjustment", 1, 390, True),)),
    "BPM_DECR": Control("Decrease BPM", (Number("BPM adjustment", 1, 390, True),)),
    "TAP_TEMPO": Control("Register a tap-tempo event"),
    "BEATCOUNTER": Control("Register a beat-counter event"),
    "MUTE": Control("Mute the master output"),
    "UNMUTE": Control("Unmute the master output"),
    "MUTE_TOGGLE": Control("Toggle master mute"),
    "MASTER_VOLUME_ABSOLUTE": Control("Set master volume", (VOLUME,)),
    "MASTER_VOLUME_RELATIVE": Control("Adjust or reset master volume", (VOLUME_STEP,)),
    "STRIP_VOLUME_ABSOLUTE": Control(
        "Set instrument strip volume", (VOLUME,), strip=True
    ),
    "STRIP_VOLUME_RELATIVE": Control(
        "Adjust or reset instrument strip volume", (VOLUME_STEP,), strip=True
    ),
    "PAN_ABSOLUTE": Control(
        "Set instrument strip pan from left to right",
        (Number("pan", 0, 1),),
        strip=True,
    ),
    "PAN_ABSOLUTE_SYM": Control(
        "Set symmetric instrument strip pan", (Number("pan", -1, 1),), strip=True
    ),
    "PAN_RELATIVE": Control("Adjust instrument strip pan", (DIRECTION,), strip=True),
    "FILTER_CUTOFF_LEVEL_ABSOLUTE": Control(
        "Set instrument filter cutoff", (Number("cutoff", 0, 127, True),), strip=True
    ),
    "STRIP_MUTE_TOGGLE": Control("Toggle instrument strip mute", strip=True),
    "STRIP_SOLO_TOGGLE": Control("Toggle instrument strip solo", strip=True),
    "INSTRUMENT_PITCH": Control(
        "Set instrument pitch", (INDEX, Number("semitones", -24.5, 24.5))
    ),
    "TOGGLE_METRONOME": Control("Toggle the metronome"),
    "SELECT_NEXT_PATTERN": Control(
        "Queue a pattern toggle for the next cycle", (INDEX,)
    ),
    "SELECT_ONLY_NEXT_PATTERN": Control(
        "Queue one pattern for the next cycle", (INDEX,)
    ),
    "SELECT_AND_PLAY_PATTERN": Control("Select or play a pattern", (INDEX,)),
    "SELECT_INSTRUMENT": Control("Select an instrument", (INDEX,)),
    "PLAYLIST_SONG": Control("Open an entry in the loaded playlist", (INDEX,)),
    "PLAYLIST_NEXT_SONG": Control("Open the next playlist entry"),
    "PLAYLIST_PREV_SONG": Control("Open the previous playlist entry"),
    "UNDO_ACTION": Control("Undo the previous Hydrogen GUI action"),
    "REDO_ACTION": Control("Redo the previous Hydrogen GUI action"),
    "SAVE_SONG": Control("Save the current open song to its existing path"),
    "SAVE_PREFERENCES": Control("Save current Hydrogen preferences"),
    "QUIT": Control("Request that Hydrogen quit"),
    "TIMELINE_ACTIVATION": Control("Enable or disable the tempo timeline", (TOGGLE,)),
    "TIMELINE_ADD_MARKER": Control("Add a tempo marker", (BAR, BPM)),
    "TIMELINE_DELETE_MARKER": Control("Delete a tempo marker", (BAR,)),
    "JACK_TRANSPORT_ACTIVATION": Control(
        "Toggle JACK transport on supported builds", (TOGGLE,)
    ),
    "JACK_TIMEBASE_MASTER_ACTIVATION": Control(
        "Toggle JACK timebase control on supported builds", (TOGGLE,)
    ),
    "SONG_MODE_ACTIVATION": Control(
        "Choose song mode (1) or pattern mode (0)", (TOGGLE,)
    ),
    "LOOP_MODE_ACTIVATION": Control("Enable or disable the song loop", (TOGGLE,)),
    "REMOVE_PATTERN": Control("Delete a pattern by index", (INDEX,)),
    "CLEAR_INSTRUMENT": Control(
        "Clear notes for an instrument in the current pattern", (INDEX,)
    ),
    "CLEAR_SELECTED_INSTRUMENT": Control(
        "Clear notes for the selected instrument in the current pattern"
    ),
    "CLEAR_PATTERN": Control("Clear notes in the current pattern"),
    "NOTE_ON": Control("Trigger a MIDI note", (NOTE_NUMBER, Number("velocity", 0, 1))),
    "NOTE_OFF": Control("Release a MIDI note", (NOTE_NUMBER,)),
    "SONG_EDITOR_TOGGLE_GRID_CELL": Control(
        "Toggle a pattern at a song-grid column and row", (BAR, INDEX)
    ),
}


FILE_CONTROLS = {
    "NEW_SONG": ("hydrogen_new_song", "osc"),
    "OPEN_SONG": ("hydrogen_open_song", "osc"),
    "SAVE_SONG_AS": ("hydrogen_save_as", "osc"),
    "NEW_PATTERN": ("hydrogen_add_live_pattern", "osc"),
    "OPEN_PATTERN": ("hydrogen_open_pattern", "osc"),
    "LOAD_DRUMKIT": ("hydrogen_load_drumkit", "osc"),
    "UPGRADE_DRUMKIT": ("hydrogen_import_drumkit", "native CLI"),
    "VALIDATE_DRUMKIT": ("hydrogen_validate_drumkit", "native CLI"),
    "EXTRACT_DRUMKIT": ("hydrogen_import_drumkit", "archive import"),
}


def _osc_string(value: str) -> bytes:
    if "\0" in value:
        raise ValueError("An OSC string cannot contain a NUL character.")
    data = value.encode("utf-8")
    return data + bytes(OSC_ALIGNMENT - len(data) % OSC_ALIGNMENT)


def encode(address: str, arguments: Sequence[str | float]) -> bytes:
    tags = "," + "".join("s" if isinstance(value, str) else "f" for value in arguments)
    parameters = (
        _osc_string(value) if isinstance(value, str) else struct.pack(">f", value)
        for value in arguments
    )
    return b"".join((_osc_string(address), _osc_string(tags), *parameters))


def _feedback(data: bytes) -> tuple[str, float] | None:
    terminator = data.find(b"\0")
    if terminator < 0:
        return None
    offset = terminator + (OSC_ALIGNMENT - terminator % OSC_ALIGNMENT)
    if (
        len(data) != offset + 2 * OSC_ALIGNMENT
        or data[offset : offset + OSC_ALIGNMENT] != b",f\0\0"
    ):
        return None
    name = data[:terminator].decode("ascii", errors="replace")
    if not name.startswith(PREFIX) or not FEEDBACK_NAME.fullmatch(
        name.removeprefix(PREFIX)
    ):
        return None
    return name.removeprefix(PREFIX), float(
        struct.unpack_from(">f", data, offset + OSC_ALIGNMENT)[0]
    )


def describe_controls() -> list[dict[str, object]]:
    controls: list[dict[str, object]] = [
        {
            "action": name,
            "tool": "hydrogen_live",
            "description": control.meaning,
            "strip_index": "one-based" if control.strip else None,
            "values": [
                {
                    "name": item.label,
                    "min": item.low,
                    "max": item.high,
                    "integer": item.integral,
                }
                for item in control.arguments
            ],
        }
        for name, control in CONTROLS.items()
    ]
    return controls + [
        {"action": name, "tool": tool, "implementation": implementation}
        for name, (tool, implementation) in FILE_CONTROLS.items()
    ]


def control_address(name: str, values: list[float], strip: int | None) -> str:
    control = CONTROLS.get(name)
    if control is None:
        raise ValueError("Unknown OSC action. Call hydrogen_controls for the catalog.")
    if control.strip != (strip is not None) or (
        strip is not None and not 1 <= strip <= 1000
    ):
        raise ValueError(
            "Only strip actions require a one-based strip index (1 to 1000)."
        )
    if len(values) != len(control.arguments):
        raise ValueError(f"{name} requires {len(control.arguments)} numeric values.")
    for argument, value in zip(control.arguments, values, strict=True):
        argument.validate(value)
        if argument is DIRECTION and value == 0:
            raise ValueError("Relative controls require direction -1 or 1.")
    return name if strip is None else f"{name}/{strip}"


class LiveOsc:
    def __init__(self, port: int) -> None:
        self.port = port
        self._socket: socket.socket | None = None
        self._values: dict[str, float] = {}
        self._received_at: str | None = None
        self._packets = 0
        self._last_packet: float | None = None
        self._lock = Lock()

    def _client(self) -> socket.socket:
        if self._socket is None:
            self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._socket.bind((LOOPBACK, 0))
            self._socket.settimeout(FEEDBACK_SECONDS)
        return self._socket

    def send(
        self, control: str, arguments: Sequence[str | float] = ()
    ) -> dict[str, object]:
        address = PREFIX + control
        with self._lock:
            self._client().sendto(encode(address, arguments), (LOOPBACK, self.port))
        return {"address": address, "port": self.port, "delivery": "sent_unconfirmed"}

    def observe(self) -> dict[str, object]:
        with self._lock:
            client = self._client()
            if self._received_at is None:
                # Hydrogen registers source addresses before looking up the command.
                client.sendto(
                    encode(PREFIX + "MCP_DISCOVERY", ()), (LOOPBACK, self.port)
                )
            deadline = monotonic() + FEEDBACK_SECONDS
            count = 0
            while (
                remaining := deadline - monotonic()
            ) > 0 and count < FEEDBACK_PACKET_LIMIT:
                client.settimeout(remaining)
                try:
                    data, source = client.recvfrom(1024)
                except TimeoutError:
                    break
                except ConnectionResetError:
                    # Windows may signal a closed UDP port after a probe.
                    break
                count += 1
                state = _feedback(data) if source[0] == LOOPBACK else None
                if state:
                    name, value = state
                    self._values[name] = value
                    self._received_at = datetime.now(UTC).isoformat()
                    self._packets += 1
                    self._last_packet = monotonic()
            return {
                "port": self.port,
                "last_feedback_received_at": self._received_at,
                "observed": dict(self._values),
            }

    def wait_for_startup(self, seconds: float) -> tuple[bool, bool]:
        """Wait for a starting Hydrogen: whether it answered, and whether it settled.

        Hydrogen broadcasts its mixer state when the song loads, and again while it
        builds the mixer window. That second wave followed by a quiet second marks
        an interface that has finished loading.
        """
        deadline = monotonic() + seconds
        first_wave: int | None = None
        while True:
            self.observe()
            now = monotonic()
            with self._lock:
                packets, last = self._packets, self._last_packet
            if last is not None:
                quiet = now - last
                if first_wave is None and quiet >= WAVE_GAP_SECONDS:
                    first_wave = packets
                if (
                    first_wave is not None
                    and packets > first_wave
                    and quiet >= SETTLE_SECONDS
                ):
                    return True, True
            if now >= deadline:
                return last is not None, False
            if last is None:
                sleep(READY_POLL_SECONDS)

    def close(self) -> None:
        with self._lock:
            if self._socket is not None:
                self._socket.close()
                self._socket = None
                self._values.clear()
                self._received_at = None
                self._packets = 0
                self._last_packet = None
