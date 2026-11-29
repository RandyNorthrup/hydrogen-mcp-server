"""Standard MIDI File export and import for Hydrogen songs.

Export follows Hydrogen's own MIDI writer: grid positions, the key of each note on
top of its instrument's output note, channel 10 for instruments without a channel,
and a 12-tick duration for notes that play their whole sample.
"""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from struct import error as StructError
from struct import pack, unpack_from
from typing import Literal

# This module consumes parsed elements. It has no XML parser.
from xml.etree.ElementTree import Element  # nosec B405

from .project import (
    MAX_COLUMNS,
    MAX_PATTERN_TICKS,
    MAX_PATTERNS,
    TICKS_PER_BAR,
    Fields,
    Note,
    Pattern,
    SongEdits,
    TempoMarker,
    TimelineTag,
    arrangement_groups,
)

TICKS_PER_QUARTER = 48
MINUTE_MICROSECONDS = 60_000_000
DEFAULT_CHANNEL = 9
FIRST_DRUM_NOTE = 36
DEFAULT_NOTE_LENGTH = 12
MAX_NOTE_EVENTS = 250_000
MAX_MIDI_BYTES = 16 * 1024 * 1024
MIN_BPM, MAX_BPM = 10, 400
MAX_TAG_LENGTH = 200
LOWEST_KEY, HIGHEST_KEY = -36, 47  # C-3 to B3 around an instrument's output note
KEYS = ("C", "Cs", "D", "Ef", "E", "F", "Fs", "G", "Af", "A", "Bf", "B")
SYSTEM_DATA_BYTES = {0xF1: 1, 0xF2: 2, 0xF3: 1}
NOTE_OFF, NOTE_ON = 0, 1
Event = tuple[int, bytes]
Meter = tuple[int, int]
# MIDI time signature denominators and the pattern denominator Hydrogen shows for them.
DENOMINATORS: dict[int, Literal[1, 2, 4, 8, 16, 32]] = {
    1: 1,
    2: 2,
    4: 4,
    8: 8,
    16: 16,
    32: 32,
    64: 32,
}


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
    if not MIN_BPM <= bpm <= MAX_BPM:
        raise ValueError("MIDI export requires tempo between 10 and 400 BPM.")
    return b"\xff\x51\x03" + round(MINUTE_MICROSECONDS / bpm).to_bytes(3, "big")


def _pitch(key: str, base: int) -> int:
    pitch_class = key.rstrip("-0123456789")
    try:
        return base + KEYS.index(pitch_class) + 12 * int(key[len(pitch_class) :])
    except ValueError:
        return base  # Hydrogen plays a note with an unreadable key as C0.


def instrument_notes(song: Element) -> dict[int, tuple[int, int]]:
    """Map each instrument ID to its MIDI channel and output note."""
    mapping: dict[int, tuple[int, int]] = {}
    for index, item in enumerate(song.findall("{*}instrumentList/{*}instrument")):
        instrument = int(item.findtext("{*}id", str(index)))
        channel = int(item.findtext("{*}midiOutChannel", "-1"))
        base = int(item.findtext("{*}midiOutNote", "-1"))
        mapping[instrument] = (
            channel if 0 <= channel <= 15 else DEFAULT_CHANNEL,
            base if 0 <= base <= 127 else FIRST_DRUM_NOTE + index,
        )
    return mapping


def note_map(song: Element) -> tuple[dict[int, int], list[int]]:
    """Reverse the export mapping: MIDI note to instrument ID.

    The first instrument keeps a note that several instruments share. The second
    value lists the instruments that lose their note this way.
    """
    notes: dict[int, int] = {}
    shadowed: list[int] = []
    for instrument, (_, note) in instrument_notes(song).items():
        if note in notes:
            shadowed.append(instrument)
        else:
            notes[note] = instrument
    return notes, shadowed


@dataclass(frozen=True)
class _Voice:
    """One pattern note prepared for MIDI. A strength of None is an explicit note off."""

    position: int
    channel: int
    pitch: int
    strength: float | None
    duration: int


@dataclass(frozen=True)
class _Part:
    length: int
    denominator: int
    voices: list[_Voice]
    skipped: int


def _parts(song: Element, mapping: dict[int, tuple[int, int]]) -> dict[str, _Part]:
    parts: dict[str, _Part] = {}
    for pattern in song.findall("{*}patternList/{*}pattern"):
        name = pattern.findtext("{*}name", "")
        if name in parts:
            raise ValueError(f"MIDI export requires unique pattern names: {name}.")
        length = int(pattern.findtext("{*}size", str(TICKS_PER_BAR)))
        if length <= 0:
            raise ValueError(f"Pattern {name} has no valid length.")
        voices: list[_Voice] = []
        skipped = 0
        for note in pattern.findall("{*}noteList/{*}note"):
            instrument = int(note.findtext("{*}instrument", "-1"))
            position = int(note.findtext("{*}position", "-1"))
            if (
                instrument not in mapping
                or not 0 <= position < length
                or float(note.findtext("{*}probability", "1")) <= 0
            ):
                skipped += 1
                continue
            channel, base = mapping[instrument]
            pitch = _pitch(note.findtext("{*}key", "C0"), base)
            if not 0 <= pitch <= 127:
                skipped += 1
                continue
            if note.findtext("{*}note_off") == "true":
                voices.append(_Voice(position, channel, pitch, None, 0))
                continue
            strength = min(float(note.findtext("{*}velocity", "0.8")), 1.0)
            if strength <= 0:
                skipped += 1
                continue
            duration = int(note.findtext("{*}length", "-1"))
            voices.append(
                _Voice(
                    position,
                    channel,
                    pitch,
                    strength,
                    DEFAULT_NOTE_LENGTH if duration < 0 else max(1, duration),
                )
            )
        denominator = int(pattern.findtext("{*}denominator", "4"))
        parts[name] = _Part(length, denominator, voices, skipped)
    return parts


def _automation(song: Element) -> list[tuple[float, float]]:
    return sorted(
        (float(point.get("x", "0")), float(point.get("y", "1")))
        for path in song.findall("{*}automationPaths/{*}path")
        if path.get("adjust", "velocity") == "velocity"
        for point in path.findall("{*}point")
    )


def _automation_value(points: list[tuple[float, float]], x: float) -> float:
    """Interpolate the velocity automation path the way Hydrogen does."""
    if not points:
        return 1.0
    if x <= points[0][0]:
        return points[0][1]
    if x >= points[-1][0]:
        return points[-1][1]
    index = bisect_right(points, (x, float("inf")))
    (x1, y1), (x2, y2) = points[index - 1], points[index]
    return y1 + (y2 - y1) * (x - x1) / (x2 - x1)


def _meter(length: int, denominator: int) -> Meter | None:
    """Express a column length as a time signature when one fits exactly.

    A 64th note is three ticks, so a length that is no multiple of three has no MIDI meter.
    """
    for candidate in dict.fromkeys((denominator, 4, 8, 16, 32, 64)):
        numerator, remainder = divmod(length * candidate, TICKS_PER_BAR)
        if candidate in DENOMINATORS and remainder == 0 and 1 <= numerator <= 255:
            return numerator, candidate
    return None


def export_midi(song: Element) -> tuple[bytes, Fields]:
    mapping = instrument_notes(song)
    parts = _parts(song, mapping)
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
    tags = {
        int(tag.findtext("{*}BAR", "-1")): tag.findtext("{*}TAG", "")
        for tag in song.findall("{*}timeLineTag/{*}newTAG")
    }
    automation = _automation(song)
    notes: list[tuple[int, int, bytes]] = []
    conductor = [(0, _tempo(tempos.pop(0, float(song.findtext("{*}bpm", "120")))))]
    meter: Meter | None = None
    skipped = unmetered = 0
    cursor = 0
    for column, entries in enumerate(sequence):
        if column in tempos:
            conductor.append((cursor, _tempo(tempos[column])))
        # Expand virtual layers once per column, even when shared by several patterns.
        pending = list(entries)
        playing: dict[str, _Part] = {}
        for name in pending:
            if name in playing:
                continue
            if name not in parts:
                raise ValueError(
                    f"MIDI arrangement references unknown pattern: {name}."
                )
            playing[name] = parts[name]
            pending.extend(links.get(name, ()))
        longest = max(playing.values(), key=lambda part: part.length, default=None)
        length = TICKS_PER_BAR if longest is None else longest.length
        signature = _meter(length, 4 if longest is None else longest.denominator)
        unmetered += signature is None
        if signature is not None and signature != meter:
            meter = signature
            conductor.append(
                (
                    cursor,
                    bytes((0xFF, 0x58, 4, meter[0], meter[1].bit_length() - 1, 24, 8)),
                )
            )
        if tags.get(column):
            text = tags[column].encode("utf-8")
            conductor.append((cursor, b"\xff\x06" + _variable_length(len(text)) + text))
        for part in playing.values():
            skipped += part.skipped
            for voice in part.voices:
                tick = cursor + voice.position
                if voice.strength is None:
                    notes.append(
                        (tick, NOTE_OFF, bytes((0x80 | voice.channel, voice.pitch, 0)))
                    )
                    continue
                level = voice.strength * _automation_value(
                    automation, column + voice.position / length
                )
                if level <= 0:
                    skipped += 1
                    continue
                velocity = min(127, max(1, round(127 * level)))
                notes.append(
                    (
                        tick,
                        NOTE_ON,
                        bytes((0x90 | voice.channel, voice.pitch, velocity)),
                    )
                )
                notes.append(
                    (
                        tick + voice.duration,
                        NOTE_OFF,
                        bytes((0x80 | voice.channel, voice.pitch, 0)),
                    )
                )
        if len(notes) > MAX_NOTE_EVENTS:
            raise ValueError("MIDI export exceeds the 250,000 note event limit.")
        cursor += length
    if not notes:
        raise ValueError("The arranged song produced no MIDI note events.")
    # A note that ends on a tick must release before the same pitch starts again there.
    ordered = [
        (tick, payload) for tick, _, payload in sorted(notes, key=lambda e: e[:2])
    ]
    header = b"MThd" + pack(">IHHH", 6, 1, 2, TICKS_PER_QUARTER)
    return header + _track(conductor, cursor) + _track(ordered, cursor), {
        "note_events": len(notes),
        "skipped_notes": skipped,
        "columns_without_time_signature": unmetered,
    }


@dataclass
class _Hit:
    tick: int
    channel: int
    note: int
    velocity: int
    duration: int = -1


@dataclass
class _Performance:
    division: int
    # Tick, channel, note and velocity of every note on and note off, in file order.
    notes: list[tuple[int, int, int, int]] = field(default_factory=list)
    tempos: dict[int, float] = field(default_factory=dict)
    meters: dict[int, Meter] = field(default_factory=dict)
    markers: dict[int, str] = field(default_factory=dict)


def _quantity(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for _ in range(4):
        byte = data[offset]
        offset += 1
        value = value << 7 | byte & 127
        if byte < 128:
            return value, offset
    raise ValueError("The MIDI file has an invalid variable-length value.")


def _read_meta(kind: int, body: bytes, tick: int, result: _Performance) -> None:
    if kind == 0x51 and len(body) == 3 and any(body):
        result.tempos.setdefault(
            tick, round(MINUTE_MICROSECONDS / int.from_bytes(body, "big"), 3)
        )
    elif kind == 0x58 and len(body) >= 2:
        result.meters.setdefault(tick, (body[0], 1 << body[1]))
    elif kind == 0x06:
        text = body.decode("utf-8", errors="replace").strip()[:MAX_TAG_LENGTH]
        if text:
            result.markers.setdefault(tick, text)


def _read_track(data: bytes, offset: int, end: int, result: _Performance) -> None:
    tick = 0
    running = 0
    while offset < end:
        delta, offset = _quantity(data, offset)
        tick += delta
        status = data[offset]
        if status >= 0x80:
            offset += 1
        elif running:
            status = running
        else:
            raise ValueError("A MIDI event has data bytes without a status byte.")
        if status == 0xFF:
            kind = data[offset]
            length, offset = _quantity(data, offset + 1)
            if kind == 0x2F:
                return
            _read_meta(kind, data[offset : offset + length], tick, result)
            offset += length
            running = 0
        elif status in {0xF0, 0xF7}:
            length, offset = _quantity(data, offset)
            offset += length
            running = 0
        elif status >= 0xF1:
            offset += SYSTEM_DATA_BYTES.get(status, 0)
            if status < 0xF8:  # Real-time messages leave running status in place.
                running = 0
        else:
            running = status
            size = 1 if 0xC0 <= status < 0xE0 else 2
            first, second = data[offset], data[offset + size - 1]
            offset += size
            if status & 0xE0 == 0x80:  # Note off and note on.
                if len(result.notes) >= 2 * MAX_NOTE_EVENTS:
                    raise ValueError("MIDI import exceeds the 250,000 note limit.")
                velocity = second if status & 0xF0 == 0x90 else 0
                result.notes.append((tick, status & 15, first, velocity))


def _read_file(data: bytes) -> _Performance:
    if len(data) > MAX_MIDI_BYTES:
        raise ValueError("The MIDI file exceeds the 16 MiB limit.")
    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("Expected a Standard MIDI File.")
    length, layout, tracks, division = unpack_from(">IHHH", data, 4)
    if layout not in {0, 1}:
        raise ValueError("MIDI import reads format 0 and format 1 files.")
    if division & 0x8000 or division == 0:
        raise ValueError("MIDI import requires a time division in ticks per quarter.")
    result = _Performance(division)
    offset = 8 + length
    try:
        for _ in range(tracks):
            if data[offset : offset + 4] != b"MTrk":
                raise ValueError("The MIDI file has a damaged track header.")
            size = unpack_from(">I", data, offset + 4)[0]
            offset += 8
            _read_track(data, offset, min(offset + size, len(data)), result)
            offset += size
    except (IndexError, StructError):
        raise ValueError("The MIDI file ends inside an event.") from None
    return result


def _hits(performance: _Performance) -> list[_Hit]:
    """Pair every note on with its note off. The tracks of a file play together."""
    hits: list[_Hit] = []
    sounding: dict[tuple[int, int], list[_Hit]] = {}
    # A stable sort keeps file order within a tick, with note offs first.
    for tick, channel, note, velocity in sorted(
        performance.notes, key=lambda event: (event[0], event[3] > 0)
    ):
        if velocity > 0:
            if len(hits) >= MAX_NOTE_EVENTS:
                raise ValueError("MIDI import exceeds the 250,000 note limit.")
            hit = _Hit(tick, channel, note, velocity)
            hits.append(hit)
            sounding.setdefault((channel, note), []).append(hit)
        elif sounding.get((channel, note)):
            started = sounding[channel, note].pop(0)
            started.duration = tick - started.tick
    return hits


def _bar_length(meter: Meter) -> int | None:
    """Length in Hydrogen ticks of one bar, or None when no pattern can hold it."""
    numerator, denominator = meter
    if denominator not in DENOMINATORS:
        return None
    length, remainder = divmod(TICKS_PER_BAR * numerator, denominator)
    return length if remainder == 0 and 1 <= length <= MAX_PATTERN_TICKS else None


def _bar_starts(meters: dict[int, Meter], last: int) -> tuple[list[int], list[Meter]]:
    """Lay out bars up to the last note. A meter change applies from the next bar start."""
    changes = sorted(meters.items())
    starts: list[int] = []
    shapes: list[Meter] = []
    start = 0
    while start <= last:
        index = bisect_right(changes, (start, (256, 0)))
        meter = changes[index - 1][1] if index else (4, 4)
        if len(starts) >= MAX_COLUMNS:
            raise ValueError("The MIDI file is longer than 4096 bars.")
        starts.append(start)
        shapes.append(meter)
        start += _bar_length(meter) or TICKS_PER_BAR
    return starts, shapes


def import_midi(
    data: bytes,
    notes: dict[int, int],
    *,
    channel: int | None = None,
    prefix: str = "MIDI",
    pitched: tuple[int, int] | None = None,
    keep_lengths: bool = False,
) -> tuple[SongEdits, Fields]:
    """Turn a MIDI performance into one pattern per distinct bar and an arrangement.

    notes maps MIDI note numbers to instrument IDs. pitched names an instrument ID
    and its output note: every other note becomes a key of that instrument.
    """
    performance = _read_file(data)

    def position(tick: int) -> int:
        """Round a MIDI tick to the nearest Hydrogen tick."""
        return (2 * tick * TICKS_PER_QUARTER + performance.division) // (
            2 * performance.division
        )

    placed: list[tuple[int, int, str, int, int]] = []
    unmapped: Counter[int] = Counter()
    for hit in _hits(performance):
        if channel is not None and hit.channel != channel:
            continue
        if hit.note in notes:
            instrument, key = notes[hit.note], "C0"
        elif pitched is not None and LOWEST_KEY <= hit.note - pitched[1] <= HIGHEST_KEY:
            octave, step = divmod(hit.note - pitched[1], 12)
            instrument, key = pitched[0], f"{KEYS[step]}{octave}"
        else:
            unmapped[hit.note] += 1
            continue
        start = position(hit.tick)
        length = -1
        if keep_lengths and hit.duration >= 0:
            length = min(
                max(1, position(hit.tick + hit.duration) - start), MAX_PATTERN_TICKS
            )
        placed.append((start, instrument, key, hit.velocity, length))
    if not placed:
        raise ValueError(
            "No MIDI note matches an instrument. Check the drumkit and channel."
        )
    # A meter that no Hydrogen pattern can hold is ignored: the earlier one stays.
    meters = {
        position(tick): meter
        for tick, meter in performance.meters.items()
        if _bar_length(meter) is not None
    }
    starts, shapes = _bar_starts(meters, max(item[0] for item in placed))

    def column(tick: int) -> int:
        return bisect_right(starts, position(tick)) - 1

    bars: dict[int, dict[tuple[int, int, str], tuple[int, int]]] = {}
    for start, instrument, key, velocity, length in placed:
        bar = bisect_right(starts, start) - 1
        cell = bars.setdefault(bar, {})
        place = (start - starts[bar], instrument, key)
        cell[place] = max(cell.get(place, (0, -1)), (velocity, length))
    names: dict[tuple[object, ...], str] = {}
    patterns: list[Pattern] = []
    arrangement: list[list[str]] = []
    for bar, meter in enumerate(shapes):
        if bar not in bars:
            arrangement.append([])
            continue
        size, denominator = _bar_length(meter) or TICKS_PER_BAR, DENOMINATORS[meter[1]]
        content = (
            size,
            denominator,
            *sorted((*place, *value) for place, value in bars[bar].items()),
        )
        if content not in names:
            if len(names) >= MAX_PATTERNS:
                raise ValueError("The MIDI file has more than 400 distinct bars.")
            names[content] = f"{prefix} {len(names) + 1:03d}"
            patterns.append(
                Pattern(
                    name=names[content],
                    size=size,
                    denominator=denominator,
                    notes=[
                        Note(
                            instrument=instrument,
                            position=offset,
                            velocity=round(velocity / 127, 4),
                            key=key,
                            length=length,
                        )
                        for (offset, instrument, key), (velocity, length) in sorted(
                            bars[bar].items()
                        )
                    ],
                )
            )
        arrangement.append([names[content]])
    end = starts[-1] + (_bar_length(shapes[-1]) or TICKS_PER_BAR)
    # The earliest tempo event and marker in a bar belong to that whole column.
    tempos = {
        column(tick): min(max(bpm, MIN_BPM), MAX_BPM)
        for tick, bpm in sorted(performance.tempos.items(), reverse=True)
        if position(tick) < end
    }
    tags = {
        column(tick): text
        for tick, text in sorted(performance.markers.items(), reverse=True)
        if position(tick) < end
    }
    bpm = tempos.get(0, 120.0)
    changes = len({bpm, *tempos.values()}) > 1
    edits = SongEdits(
        bpm=bpm,
        mode="song",
        reset_patterns=True,
        patterns=patterns,
        arrangement=arrangement,
        isTimelineActivated=changes,
        # Empty lists clear the markers and tags of a template song.
        tempo_markers=[
            TempoMarker(column=bar, bpm=value) for bar, value in sorted(tempos.items())
        ]
        if changes
        else [],
        tags=[TimelineTag(column=bar, text=text) for bar, text in sorted(tags.items())],
    )
    signatures = [f"{numerator}/{denominator}" for numerator, denominator in shapes]
    return edits, {
        "bars": len(arrangement),
        "patterns": len(patterns),
        "notes": sum(len(cell) for cell in bars.values()),
        "bpm": round(bpm, 3),
        "time_signatures": list(dict.fromkeys(signatures)),
        "ignored_time_signatures": sum(
            _bar_length(meter) is None for meter in performance.meters.values()
        ),
        "tempo_markers": len(tempos) if changes else 0,
        "tags": len(tags),
        "unmapped_notes": {
            str(number): count for number, count in sorted(unmapped.items())
        },
    }
