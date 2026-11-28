"""Standard MIDI export for arranged Hydrogen songs."""

from struct import pack

# This module consumes parsed elements. It has no XML parser.
from xml.etree.ElementTree import Element  # nosec B405

from .project import TICKS_PER_BAR, arrangement_groups

TICKS_PER_QUARTER = 48
MINUTE_MICROSECONDS = 60_000_000
DEFAULT_CHANNEL = 9
FIRST_DRUM_NOTE = 36
DEFAULT_NOTE_LENGTH = 12
MAX_NOTE_EVENTS = 250_000
KEYS = ("C", "Cs", "D", "Ef", "E", "F", "Fs", "G", "Af", "A", "Bf", "B")
Event = tuple[int, bytes]


def _variable_length(value: int) -> bytes:
    if not 0 <= value < (1 << 28):
        raise ValueError("MIDI event delta exceeds the file format limit.")
    result = [value & 127]
    while value >> 7:
        value >>= 7
        result.append(128 | (value & 127))
    return bytes(reversed(result))


def _track(events: list[Event], end_tick: int) -> bytes:
    contents = bytearray()
    previous = 0
    for tick, payload in sorted(events, key=lambda event: event[0]):
        contents.extend(_variable_length(tick - previous))
        contents.extend(payload)
        previous = tick
    contents.extend(_variable_length(max(0, end_tick - previous)))
    contents.extend(b"\xff\x2f\x00")
    return b"MTrk" + pack(">I", len(contents)) + contents


def _tempo(bpm: float) -> bytes:
    if not 10 <= bpm <= 400:
        raise ValueError("MIDI export requires tempo between 10 and 400 BPM.")
    return b"\xff\x51\x03" + round(MINUTE_MICROSECONDS / bpm).to_bytes(3, "big")


def _pitch(key: str, base: int) -> int:
    pitch_class = key.rstrip("-0123456789")
    try:
        return base + KEYS.index(pitch_class) + 12 * int(key[len(pitch_class) :])
    except ValueError as error:
        raise ValueError(f"Invalid Hydrogen note key: {key}.") from error


def _instruments(song: Element) -> dict[int, tuple[int, int]]:
    mapping: dict[int, tuple[int, int]] = {}
    for index, item in enumerate(song.findall("{*}instrumentList/{*}instrument")):
        instrument = int(item.findtext("{*}id", str(index)))
        channel = int(item.findtext("{*}midiOutChannel", "-1"))
        base = int(item.findtext("{*}midiOutNote", "-1"))
        mapping[instrument] = (
            channel if 0 <= channel <= 15 else DEFAULT_CHANNEL,
            base if base >= 0 else FIRST_DRUM_NOTE + index,
        )
    return mapping


def _patterns(
    song: Element, mapping: dict[int, tuple[int, int]]
) -> dict[str, tuple[int, list[Event]]]:
    patterns: dict[str, tuple[int, list[Event]]] = {}
    for pattern in song.findall("{*}patternList/{*}pattern"):
        name = pattern.findtext("{*}name", "")
        length = int(pattern.findtext("{*}size", str(TICKS_PER_BAR)))
        if length <= 0:
            raise ValueError(f"Pattern {name} has no valid length.")
        events: list[Event] = []
        for note in pattern.findall("{*}noteList/{*}note"):
            instrument = int(note.findtext("{*}instrument", "-1"))
            position = int(note.findtext("{*}position", "-1"))
            if instrument not in mapping or not 0 <= position < length:
                continue
            if float(note.findtext("{*}probability", "1")) <= 0:
                continue
            channel, base = mapping[instrument]
            pitch = _pitch(note.findtext("{*}key", "C0"), base)
            if not 0 <= pitch <= 127:
                continue
            if note.findtext("{*}note_off") == "true":
                events.append((position, bytes((0x80 | channel, pitch, 0))))
                continue
            strength = float(note.findtext("{*}velocity", "0.8"))
            if not 0 < strength <= 1:
                continue
            velocity = max(1, round(127 * strength))
            duration = int(note.findtext("{*}length", "-1"))
            if duration < 0:
                duration = DEFAULT_NOTE_LENGTH
            events.append((position, bytes((0x90 | channel, pitch, velocity))))
            events.append(
                (position + max(1, duration), bytes((0x80 | channel, pitch, 0)))
            )
        patterns[name] = (length, events)
    return patterns


def export_midi(song: Element) -> tuple[bytes, int]:
    mapping = _instruments(song)
    patterns = _patterns(song, mapping)
    sequence = arrangement_groups(song)
    if not sequence:
        raise ValueError("MIDI export requires an arranged song.")
    links = {
        entry.findtext("{*}name", ""): [
            item.text for item in entry.findall("{*}virtual") if item.text
        ]
        for entry in song.findall("{*}virtualPatternList/{*}pattern")
    }
    tempos = (
        {
            int(marker.findtext("{*}BAR", "-1")): float(
                marker.findtext("{*}BPM", "120")
            )
            for marker in song.findall("{*}BPMTimeLine/{*}newBPM")
        }
        if song.findtext("{*}isTimelineActivated") == "true"
        else {}
    )
    notes: list[Event] = []
    tempo_map = [(0, _tempo(tempos.pop(0, float(song.findtext("{*}bpm", "120")))))]
    cursor = 0
    for column, entries in enumerate(sequence):
        if column in tempos:
            tempo_map.append((cursor, _tempo(tempos[column])))
        # Expand virtual layers once per column, even when shared by several patterns.
        pending = list(entries)
        visited: set[str] = set()
        lengths: list[int] = []
        for name in pending:
            if name in visited:
                continue
            visited.add(name)
            if name not in patterns:
                raise ValueError(
                    f"MIDI arrangement references unknown pattern: {name}."
                )
            length, events = patterns[name]
            if len(notes) + len(events) > MAX_NOTE_EVENTS:
                raise ValueError("MIDI export exceeds the 250,000 note event limit.")
            notes.extend((cursor + tick, payload) for tick, payload in events)
            lengths.append(length)
            pending.extend(links.get(name, ()))
        cursor += max(lengths, default=TICKS_PER_BAR)
    if not notes:
        raise ValueError("The arranged song produced no MIDI note events.")
    header = b"MThd" + pack(">IHHH", 6, 1, 2, TICKS_PER_QUARTER)
    return header + _track(tempo_map, cursor) + _track(notes, cursor), len(notes)
