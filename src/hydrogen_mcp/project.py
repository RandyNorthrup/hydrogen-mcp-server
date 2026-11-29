"""Offline editing for Hydrogen's sequencer files."""

from collections.abc import Callable
from copy import deepcopy
from os.path import relpath
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

# Construction only. read_xml handles input with DefusedXMLParser.
from xml.etree.ElementTree import Element, SubElement  # nosec B405

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .files import FileRef, read_xml

TICKS_PER_BAR = 192
MAX_PATTERN_TICKS = 4 * TICKS_PER_BAR
MAX_COLUMNS = 4096
MAX_PATTERNS = 400
MAX_INSTRUMENTS = 1000
MAX_SAMPLE_FRAMES = 5_760_000
SONG_FORMAT = "1.2.7"
KIT_NAMESPACE = "http://www.hydrogen-music.org/drumkit"
FIRST_FREE_NOTE = 36
KIT_LAYER_FIELDS = ("filename", "min", "max", "gain", "pitch")
Unit = Annotated[float, Field(ge=0, le=1)]
Pan = Annotated[float, Field(ge=-1, le=1)]
Volume = Annotated[float, Field(ge=0, le=1.5)]
Label = Annotated[str, Field(min_length=1, max_length=200)]
Bpm = Annotated[float, Field(ge=10, le=400)]
Column = Annotated[int, Field(ge=0, lt=MAX_COLUMNS)]
InstrumentId = Annotated[int, Field(ge=0, le=2_147_483_647)]
Fields = dict[str, object]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Note(Model):
    instrument: InstrumentId
    position: int = Field(ge=0, lt=MAX_PATTERN_TICKS)
    velocity: Unit = 0.8
    probability: Unit = 1
    pan: Pan = 0
    leadlag: Pan = 0
    pitch: float = Field(default=0, ge=-60, le=60)
    key: str = Field(default="C0", pattern=r"^(Cs?|D|Ef?|Fs?|G|Af?|Bf?)-?[0-3]$")
    length: int = Field(default=-1, ge=-1, le=MAX_PATTERN_TICKS)
    note_off: bool = False


class Pattern(Model):
    name: Label
    info: str | None = Field(default=None, max_length=2000)
    category: Label | None = None
    size: int | None = Field(default=None, ge=1, le=MAX_PATTERN_TICKS)
    denominator: Literal[1, 2, 4, 8, 16, 32] | None = None
    notes: list[Note] | None = Field(
        default=None,
        max_length=5000,
        description="Replaces all notes when present. Positions are zero-based ticks. A quarter note spans 48 ticks.",
    )
    add_notes: list[Note] | None = Field(
        default=None,
        max_length=5000,
        description="Adds notes and keeps the existing ones.",
    )


class Instrument(Model):
    id: InstrumentId
    name: Label | None = None
    volume: Volume | None = None
    pan: Pan | None = None
    gain: float | None = Field(default=None, ge=0, le=8)
    isMuted: bool | None = None
    isSoloed: bool | None = None
    filterActive: bool | None = None
    filterCutoff: Unit | None = None
    filterResonance: Unit | None = None
    applyVelocity: bool | None = None
    Attack: int | None = Field(default=None, ge=0, le=100_000)
    Decay: int | None = Field(default=None, ge=0, le=100_000)
    Sustain: Unit | None = None
    Release: int | None = Field(default=None, ge=0, le=100_000)
    pitchOffset: float | None = Field(default=None, ge=-24.5, le=24.5)
    randomPitchFactor: Unit | None = None
    muteGroup: int | None = Field(default=None, ge=-1, le=MAX_INSTRUMENTS)
    sampleSelectionAlgo: Literal["VELOCITY", "ROUND_ROBIN", "RANDOM"] | None = None
    FX1Level: Unit | None = None
    FX2Level: Unit | None = None
    FX3Level: Unit | None = None
    FX4Level: Unit | None = None
    midiOutChannel: int | None = Field(default=None, ge=-1, le=15)
    midiOutNote: int | None = Field(default=None, ge=-1, le=127)
    isStopNote: bool | None = Field(
        default=None,
        description="A new note cuts the ringing notes of this instrument.",
    )
    isHihat: int | None = Field(
        default=None,
        ge=-1,
        le=MAX_INSTRUMENTS,
        description="Hi-hat pressure group, or -1 for none.",
    )
    lower_cc: int | None = Field(default=None, ge=0, le=127)
    higher_cc: int | None = Field(default=None, ge=0, le=127)


class TempoMarker(Model):
    column: Column
    bpm: Bpm


class TimelineTag(Model):
    column: Column
    text: Label


class VirtualPattern(Model):
    name: Label
    patterns: list[Label] = Field(max_length=MAX_PATTERNS)


class SampleRegion(Model):
    start: int = Field(default=0, ge=0, lt=MAX_SAMPLE_FRAMES)
    end: int = Field(gt=0, le=MAX_SAMPLE_FRAMES)
    loop_start: int | None = Field(default=None, ge=0, lt=MAX_SAMPLE_FRAMES)
    repeats: int = Field(default=0, ge=0, le=64)
    mode: Literal["forward", "reverse", "pingpong"] = "forward"

    @model_validator(mode="after")
    def check_bounds(self) -> "SampleRegion":
        loop = self.start if self.loop_start is None else self.loop_start
        if not self.start <= loop < self.end:
            raise ValueError("Sample region requires start <= loop_start < end.")
        if self.end - self.start + self.repeats * (self.end - loop) > MAX_SAMPLE_FRAMES:
            raise ValueError("Looped sample exceeds the rendered frame limit.")
        return self


class LayerSettings(Model):
    sample: FileRef | None = None
    min_velocity: Unit | None = None
    max_velocity: Unit | None = None
    gain: float | None = Field(default=None, ge=0, le=8)
    pitch: float | None = Field(default=None, ge=-24.5, le=24.5)
    region: SampleRegion | None = None


class SampleLayer(LayerSettings):
    sample: FileRef


class LayerEdit(LayerSettings):
    instrument: InstrumentId
    component: int = Field(default=0, ge=0, le=MAX_INSTRUMENTS)
    layer: int = Field(default=0, ge=0, le=15)


class SampleInstrument(Model):
    id: InstrumentId
    name: Label
    layers: list[SampleLayer] = Field(min_length=1, max_length=16)
    volume: Volume = 1
    pan: Pan = 0
    midi_note: int | None = Field(
        default=None,
        ge=0,
        le=127,
        description="MIDI output note. Defaults to the first note from 36 that no instrument uses.",
    )
    midi_channel: int = Field(default=-1, ge=-1, le=15)


class PlaybackTrack(Model):
    sample: FileRef | None = None
    enabled: bool = True
    volume: Volume = 1


class AutomationPoint(Model):
    column: float = Field(ge=0, lt=MAX_COLUMNS)
    value: float = Field(ge=0, le=2)


class SongEdits(Model):
    name: Label | None = None
    author: str | None = Field(default=None, max_length=300)
    notes: str | None = Field(default=None, max_length=10_000)
    license: str | None = Field(default=None, max_length=300)
    bpm: Bpm | None = None
    volume: Volume | None = None
    metronomeVolume: Volume | None = None
    mode: Literal["song", "pattern"] | None = None
    loopEnabled: bool | None = None
    isMuted: bool | None = None
    isTimelineActivated: bool | None = None
    swing_factor: Unit | None = None
    humanize_time: Unit | None = None
    humanize_velocity: Unit | None = None
    drumkit: FileRef | None = Field(
        default=None,
        description="A drumkit.xml manifest whose instruments replace those of the song. Notes for instrument IDs missing from the kit are removed.",
    )
    instruments: list[Instrument] = Field(default_factory=list, max_length=1000)
    sample_instruments: list[SampleInstrument] = Field(
        default_factory=list, max_length=MAX_INSTRUMENTS
    )
    sample_layers: list[LayerEdit] = Field(
        default_factory=list, max_length=MAX_INSTRUMENTS
    )
    remove_instruments: list[InstrumentId] = Field(
        default_factory=list, max_length=MAX_INSTRUMENTS
    )
    playback_track: PlaybackTrack | None = None
    velocity_automation: list[AutomationPoint] | None = Field(
        default=None, max_length=MAX_COLUMNS
    )
    reset_patterns: bool = Field(
        default=False,
        description="Clear existing patterns, arrangement, and virtual links before applying edits.",
    )
    remove_patterns: list[Label] = Field(
        default_factory=list,
        max_length=MAX_PATTERNS,
        description="Existing patterns to delete, also from the arrangement and virtual links.",
    )
    patterns: list[Pattern] = Field(default_factory=list, max_length=MAX_PATTERNS)
    arrangement: list[Annotated[list[Label], Field(max_length=MAX_PATTERNS)]] | None = (
        Field(
            default=None,
            max_length=MAX_COLUMNS,
            description="Song columns in order. Each column holds the names of simultaneous patterns.",
        )
    )
    virtual_patterns: list[VirtualPattern] | None = Field(
        default=None, max_length=MAX_PATTERNS
    )
    tempo_markers: list[TempoMarker] | None = Field(
        default=None, max_length=MAX_COLUMNS
    )
    tags: list[TimelineTag] | None = Field(default=None, max_length=MAX_COLUMNS)


def relative_asset(path: Path, target: Path) -> str:
    try:
        name = Path(relpath(path, target.parent)).as_posix()
    except ValueError:  # Drive letters can differ on Windows.
        return path.as_posix()
    return f"./{name}"


def preserve_assets(root: Element, source: Path, target: Path) -> None:
    """Keep song-relative sample and playback references valid in a published copy."""
    if source.parent == target.parent:
        return
    for sample in root.findall("{*}instrumentList/.//{*}layer/{*}filename"):
        name = (sample.text or "").replace("\\", "/")
        if "/" in name and not (
            Path(name).is_absolute() or PureWindowsPath(name).is_absolute()
        ):
            sample.text = relative_asset(source.parent / name, target)
    playback = root.find("{*}playbackTrackFilename")
    if playback is not None and playback.text:
        name = playback.text.replace("\\", "/")
        if name.startswith("./"):
            playback.text = relative_asset(source.parent / name, target)


def isolate_instrument(root: Element, instrument_id: int) -> None:
    _fields(root, {"isMuted": False, "playbackTrackEnabled": False})
    playback = root.find("{*}playbackTrackInstrument")
    if playback is not None:
        root.remove(playback)
    for instrument in root.findall("{*}instrumentList/{*}instrument"):
        selected = instrument.findtext("{*}id") == str(instrument_id)
        _fields(instrument, {"isMuted": not selected, "isSoloed": selected})


def _fields(parent: Element, fields: Fields) -> None:
    for tag, value in fields.items():
        node = parent.find(f"{{*}}{tag}")
        if node is None:
            node = SubElement(parent, tag)
        node.text = str(value).lower() if isinstance(value, bool) else str(value)


def _values(node: Element, *names: str) -> dict[str, str | None]:
    return {name: node.findtext(f"{{*}}{name}") for name in names}


def _replace(parent: Element, tag: str) -> Element:
    existing = parent.find(f"{{*}}{tag}")
    if existing is not None:
        existing.clear()
        return existing
    return SubElement(parent, tag)


def _pan(instrument: Element) -> str | None:
    """Read pan from -1 to 1. Hydrogen 1.2 saves a left and right gain pair."""
    pan = instrument.findtext("{*}pan")
    if pan is not None:
        return pan
    try:
        left = float(instrument.findtext("{*}pan_L", ""))
        right = float(instrument.findtext("{*}pan_R", ""))
    except ValueError:
        return None
    if left < 0 or right < 0 or left == right == 0:
        return "0"
    return f"{right / left - 1 if left >= right else 1 - left / right:.6g}"


def _set_pan(instrument: Element, pan: float) -> None:
    left, right = (1 - pan, 1) if pan >= 0 else (1, 1 + pan)
    _fields(instrument, {"pan": pan, "pan_L": left, "pan_R": right})


def _plain(element: Element) -> Element:
    """Copy a subtree without XML namespaces, the form Hydrogen uses in songs."""
    copy = deepcopy(element)
    for node in copy.iter():
        if isinstance(node.tag, str):
            node.tag = node.tag.rsplit("}", maxsplit=1)[-1]
    return copy


def blank_song() -> Element:
    """Build an empty song. Its instruments come from a drumkit or sample edits."""
    root = Element("song")
    _fields(
        root,
        {
            "version": SONG_FORMAT,
            "bpm": 120,
            "volume": 0.5,
            "metronomeVolume": 0.5,
            "name": "Untitled Song",
            "author": "",
            "notes": "",
            "license": "",
            "loopEnabled": False,
            "patternModeMode": True,
            "mode": "song",
            "humanize_time": 0,
            "humanize_velocity": 0,
            "swing_factor": 0,
        },
    )
    for tag in (
        "componentList",
        "instrumentList",
        "patternList",
        "virtualPatternList",
        "patternSequence",
    ):
        SubElement(root, tag)
    return root


def use_drumkit(root: Element, kit: Element, folder: Path) -> None:
    """Replace the instruments and components of a song with an installed drumkit."""
    kit_instruments = kit.findall("{*}instrumentList/{*}instrument")
    if not kit_instruments:
        raise ValueError("The drumkit has no instruments.")
    name = kit.findtext("{*}name") or folder.name
    instrument_list = _replace(root, "instrumentList")
    for item in kit_instruments:
        instrument = _plain(item)
        for tag in ("drumkitPath", "drumkit", "drumkitLookup"):
            for stale in instrument.findall(tag):
                instrument.remove(stale)
        # Hydrogen resolves the plain sample names of a kit against this folder. It
        # reads a song layer that names a folder relative to the song, so such a
        # sample gets its full path in the kit.
        for sample in instrument.iter("filename"):
            plain = (sample.text or "").replace("\\", "/")
            if (
                not plain
                or Path(plain).is_absolute()
                or PureWindowsPath(plain).is_absolute()
            ):
                continue
            while plain.startswith("./"):
                plain = plain[2:]
            sample.text = (
                str(folder.joinpath(*plain.split("/"))) if "/" in plain else plain
            )
        _fields(instrument, {"drumkitPath": folder, "drumkit": name})
        instrument_list.append(instrument)
    components = _replace(root, "componentList")
    kit_components = kit.findall("{*}componentList/{*}drumkitComponent")
    for component in kit_components:
        components.append(_plain(component))
    if not kit_components:
        _fields(
            SubElement(components, "drumkitComponent"),
            {"id": 0, "name": "Main", "volume": 1},
        )
    _fields(root, {"last_loaded_drumkit": folder, "last_loaded_drumkit_name": name})


def pattern_details(pattern: Element, offset: int, limit: int) -> Fields:
    notes = pattern.findall("{*}noteList/{*}note")
    return {
        **_values(pattern, "name", "info", "category", "size", "denominator"),
        "note_count": len(notes),
        "notes": [
            _values(
                note,
                "position",
                "instrument",
                "velocity",
                "probability",
                "length",
                "key",
                "pitch",
                "leadlag",
                "pan",
                "pan_L",
                "pan_R",
                "note_off",
            )
            for note in notes[offset : offset + limit]
        ],
        "next_offset": offset + limit if offset + limit < len(notes) else None,
    }


def arrangement_groups(root: Element) -> list[list[str]]:
    groups = root.findall("{*}patternSequence/{*}group")
    if groups:
        return [
            [item.text for item in column.findall("{*}patternID") if item.text]
            for column in groups
        ]
    return [
        [item.text]
        for item in root.findall("{*}patternSequence/{*}patternID")
        if item.text
    ]


def song_details(root: Element, pattern: str | None, offset: int, limit: int) -> Fields:
    patterns = root.findall("{*}patternList/{*}pattern")
    selected = (
        next((item for item in patterns if item.findtext("{*}name") == pattern), None)
        if pattern is not None
        else None
    )
    if pattern is not None and selected is None:
        raise ValueError(f"Unknown pattern: {pattern}.")
    return {
        **_values(
            root,
            "name",
            "bpm",
            "volume",
            "author",
            "notes",
            "license",
            "version",
            "mode",
            "loopEnabled",
            "isMuted",
            "isTimelineActivated",
            "metronomeVolume",
            "swing_factor",
            "humanize_time",
            "humanize_velocity",
        ),
        "drumkit": root.findtext("{*}last_loaded_drumkit_name"),
        "drumkit_path": root.findtext("{*}last_loaded_drumkit"),
        "playback_track": {
            "sample": root.findtext("{*}playbackTrackFilename"),
            "enabled": root.findtext("{*}playbackTrackEnabled"),
            "volume": root.findtext("{*}playbackTrackVolume"),
        },
        "velocity_automation": [
            {"column": point.get("x"), "value": point.get("y")}
            for path in root.findall("{*}automationPaths/{*}path")
            if path.get("adjust", "velocity") == "velocity"
            for point in path.findall("{*}point")
        ],
        "instruments": [
            {
                "index": index,
                **_values(
                    instrument,
                    "id",
                    "name",
                    "drumkit",
                    "volume",
                    "midiOutNote",
                    "isMuted",
                    "isSoloed",
                ),
                "pan": _pan(instrument),
            }
            for index, instrument in enumerate(
                root.findall("{*}instrumentList/{*}instrument")
            )
        ],
        "patterns": [
            {"index": index, **pattern_details(item, 0, 0)}
            for index, item in enumerate(patterns)
        ],
        "selected_pattern": pattern_details(selected, offset, limit)
        if selected is not None
        else None,
        "arrangement": arrangement_groups(root),
        "tempo_markers": [
            _values(marker, "BAR", "BPM")
            for marker in root.findall("{*}BPMTimeLine/{*}newBPM")
        ],
        "tags": [
            _values(tag, "BAR", "TAG")
            for tag in root.findall("{*}timeLineTag/{*}newTAG")
        ],
        "virtual_patterns": [
            {
                "name": entry.findtext("{*}name"),
                "patterns": [item.text for item in entry.findall("{*}virtual")],
            }
            for entry in root.findall("{*}virtualPatternList/{*}pattern")
        ],
    }


def _new_pattern(parent: Element, name: str) -> Element:
    pattern = SubElement(parent, "pattern")
    _fields(
        pattern,
        {
            "name": name,
            "info": "",
            "category": "not_categorized",
            "size": TICKS_PER_BAR,
            "denominator": 4,
        },
    )
    SubElement(pattern, "noteList")
    return pattern


def _edit_pattern(
    pattern: Element, edits: Pattern, instruments: set[int] | None = None
) -> None:
    _fields(
        pattern, edits.model_dump(exclude_none=True, exclude={"notes", "add_notes"})
    )
    size = int(pattern.findtext("{*}size", str(TICKS_PER_BAR)))
    if edits.notes is not None:
        notes = _replace(pattern, "noteList")
    else:
        existing = pattern.find("{*}noteList")
        notes = SubElement(pattern, "noteList") if existing is None else existing
        if edits.size is not None and any(
            int(note.findtext("{*}position", "0")) >= size
            for note in notes.findall("{*}note")
        ):
            raise ValueError(
                f"Pattern {edits.name} has existing notes outside the requested size."
            )
    additions = [*(edits.notes or ()), *(edits.add_notes or ())]
    for note in sorted(additions, key=lambda item: item.position):
        if note.position >= size:
            raise ValueError(
                f"Note position {note.position} is outside pattern {edits.name} ({size} ticks)."
            )
        if instruments is not None and note.instrument not in instruments:
            raise ValueError(f"Unknown instrument ID {note.instrument}.")
        _fields(
            SubElement(notes, "note"),
            {
                "position": note.position,
                "leadlag": note.leadlag,
                "velocity": note.velocity,
                "pan": note.pan,
                "pitch": note.pitch,
                "key": note.key,
                "length": note.length,
                "instrument": note.instrument,
                "note_off": note.note_off,
                "probability": note.probability,
            },
        )
    if edits.add_notes:
        # Hydrogen keeps the notes of a pattern in position order.
        notes[:] = sorted(
            notes, key=lambda item: int(item.findtext("{*}position", "0"))
        )


def _virtual_patterns(
    root: Element, changes: list[VirtualPattern], names: set[str]
) -> None:
    links = {entry.name: list(dict.fromkeys(entry.patterns)) for entry in changes}
    if len(links) != len(changes):
        raise ValueError("Each virtual pattern parent can appear once.")
    for parent, children in links.items():
        missing = {parent, *children} - names
        if missing:
            raise ValueError(
                f"Unknown virtual pattern names: {', '.join(sorted(missing))}."
            )
    # Removing dependencies before parents detects direct and indirect cycles.
    pending = set(links)
    while pending:
        ready = {
            parent for parent in pending if not pending.intersection(links[parent])
        }
        if not ready:
            raise ValueError("Virtual pattern links contain a cycle.")
        pending -= ready
    destination = _replace(root, "virtualPatternList")
    for parent, children in links.items():
        pattern = SubElement(destination, "pattern")
        SubElement(pattern, "name").text = parent
        for name in children:
            SubElement(pattern, "virtual").text = name


def _layer_fields(
    layer: Element, edit: LayerSettings, resolve_sample: Callable[[FileRef], str]
) -> None:
    low = (
        edit.min_velocity
        if edit.min_velocity is not None
        else float(layer.findtext("{*}min", "0"))
    )
    high = (
        edit.max_velocity
        if edit.max_velocity is not None
        else float(layer.findtext("{*}max", "1"))
    )
    if low > high:
        raise ValueError("Layer minimum velocity exceeds maximum velocity.")
    fields: Fields = {"min": low, "max": high}
    if edit.gain is not None:
        fields["gain"] = edit.gain
    if edit.pitch is not None:
        fields["pitch"] = edit.pitch
    if edit.sample is not None:
        fields.update({"filename": resolve_sample(edit.sample), "ismodified": False})
    if edit.region is not None:
        region = edit.region
        fields.update(
            {
                "ismodified": True,
                "smode": region.mode,
                "startframe": region.start,
                "loopframe": region.start
                if region.loop_start is None
                else region.loop_start,
                "endframe": region.end,
                "loops": region.repeats,
            }
        )
    _fields(layer, fields)


def _add_sample_instrument(
    root: Element,
    instrument_list: Element,
    change: SampleInstrument,
    resolve_sample: Callable[[FileRef], str],
) -> Element:
    components = root.find("{*}componentList")
    if components is None:
        components = SubElement(root, "componentList")
    if not any(
        item.findtext("{*}id") == "0"
        for item in components.findall("{*}drumkitComponent")
    ):
        _fields(
            SubElement(components, "drumkitComponent"),
            {"id": 0, "name": "Main", "volume": 1},
        )
    note = change.midi_note
    if note is None:
        used = {
            item.findtext("{*}midiOutNote")
            for item in instrument_list.findall("{*}instrument")
        }
        note = next(
            (free for free in range(FIRST_FREE_NOTE, 128) if str(free) not in used),
            FIRST_FREE_NOTE,
        )
    instrument = SubElement(instrument_list, "instrument")
    _fields(
        instrument,
        {
            "id": change.id,
            "name": change.name,
            "volume": change.volume,
            "gain": 1,
            "applyVelocity": True,
            "sampleSelectionAlgo": "VELOCITY",
            "midiOutNote": note,
            "midiOutChannel": change.midi_channel,
            "Attack": 0,
            "Decay": 0,
            "Sustain": 1,
            "Release": 1000,
        },
    )
    _set_pan(instrument, change.pan)
    component = SubElement(instrument, "instrumentComponent")
    _fields(component, {"component_id": 0, "gain": 1})
    for sample in change.layers:
        layer = SubElement(component, "layer")
        _fields(layer, {"gain": 1, "pitch": 0})
        _layer_fields(layer, sample, resolve_sample)
    return instrument


def _set_velocity_automation(root: Element, points: list[AutomationPoint]) -> None:
    paths = root.find("{*}automationPaths")
    if paths is None:
        paths = SubElement(root, "automationPaths")
    for path in paths.findall("{*}path"):
        if path.get("adjust") == "velocity":
            paths.remove(path)
    velocity = SubElement(paths, "path", {"adjust": "velocity"})
    for column, value in sorted(
        {point.column: point.value for point in points}.items()
    ):
        SubElement(velocity, "point", {"x": str(column), "y": str(value)})


def _remove_patterns(root: Element, names: set[str]) -> None:
    for parent in (
        *root.findall("{*}patternSequence"),
        *root.findall("{*}patternSequence/{*}group"),
    ):
        for item in parent.findall("{*}patternID"):
            if item.text in names:
                parent.remove(item)
    for links in root.findall("{*}virtualPatternList"):
        for entry in links.findall("{*}pattern"):
            if entry.findtext("{*}name") in names:
                links.remove(entry)
                continue
            for item in entry.findall("{*}virtual"):
                if item.text in names:
                    entry.remove(item)


def edit_song(
    root: Element,
    edit: SongEdits,
    resolve_sample: Callable[[FileRef], str],
    load_kit: Callable[[FileRef], tuple[Element, Path]],
) -> None:
    collections = {
        "drumkit",
        "remove_patterns",
        "instruments",
        "sample_instruments",
        "sample_layers",
        "remove_instruments",
        "playback_track",
        "velocity_automation",
        "reset_patterns",
        "patterns",
        "arrangement",
        "virtual_patterns",
        "tempo_markers",
        "tags",
    }
    _fields(root, edit.model_dump(exclude_none=True, exclude=collections))
    if edit.drumkit is not None:
        use_drumkit(root, *load_kit(edit.drumkit))
    instrument_list = root.find("{*}instrumentList")
    if instrument_list is None:
        instrument_list = SubElement(root, "instrumentList")
    instruments = {
        int(item.findtext("{*}id", "-1")): item
        for item in instrument_list.findall("{*}instrument")
    }
    removed = set(edit.remove_instruments)
    for instrument_id in removed:
        if instrument_id not in instruments:
            raise ValueError(f"Unknown instrument ID {instrument_id}.")
        instrument_list.remove(instruments.pop(instrument_id))
    for sample_instrument in edit.sample_instruments:
        if sample_instrument.id in instruments or sample_instrument.id in removed:
            raise ValueError(
                f"Instrument ID {sample_instrument.id} is already used in this edit."
            )
        if len(instruments) >= MAX_INSTRUMENTS:
            raise ValueError("Song exceeds Hydrogen's instrument limit.")
        instruments[sample_instrument.id] = _add_sample_instrument(
            root, instrument_list, sample_instrument, resolve_sample
        )
    for change in edit.instruments:
        if change.id not in instruments:
            raise ValueError(f"Unknown instrument ID {change.id}.")
        _fields(
            instruments[change.id],
            change.model_dump(exclude_none=True, exclude={"id", "pan"}),
        )
        if change.pan is not None:
            _set_pan(instruments[change.id], change.pan)
    for layer_edit in edit.sample_layers:
        if layer_edit.instrument not in instruments:
            raise ValueError(f"Unknown instrument ID {layer_edit.instrument}.")
        components = instruments[layer_edit.instrument].findall(
            "{*}instrumentComponent"
        )
        component = next(
            (
                item
                for item in components
                if item.findtext("{*}component_id") == str(layer_edit.component)
            ),
            None,
        )
        layers = component.findall("{*}layer") if component is not None else []
        if layer_edit.layer >= len(layers):
            raise ValueError(
                f"Unknown layer {layer_edit.layer} on instrument {layer_edit.instrument}, component {layer_edit.component}."
            )
        _layer_fields(layers[layer_edit.layer], layer_edit, resolve_sample)
    if edit.playback_track is not None:
        playback = edit.playback_track
        if playback.enabled and playback.sample is None:
            raise ValueError("An enabled playback track requires a sample.")
        _fields(
            root,
            {
                "playbackTrackFilename": resolve_sample(playback.sample)
                if playback.sample is not None
                else "",
                "playbackTrackEnabled": playback.enabled,
                "playbackTrackVolume": playback.volume,
            },
        )
    if edit.velocity_automation is not None:
        _set_velocity_automation(root, edit.velocity_automation)
    patterns = root.find("{*}patternList")
    if edit.reset_patterns or patterns is None:
        patterns = _replace(root, "patternList")
    if edit.reset_patterns:
        _replace(root, "patternSequence")
        _replace(root, "virtualPatternList")
    by_name = {
        item.findtext("{*}name", ""): item for item in patterns.findall("{*}pattern")
    }
    for name in dict.fromkeys(edit.remove_patterns):
        if name not in by_name:
            raise ValueError(f"Unknown pattern: {name}.")
        patterns.remove(by_name.pop(name))
    if edit.remove_patterns:
        _remove_patterns(root, set(edit.remove_patterns))
    instrument_ids = set(instruments)
    if removed or edit.drumkit is not None:
        for note_list in patterns.findall("{*}pattern/{*}noteList"):
            for note in note_list.findall("{*}note"):
                note_id = int(note.findtext("{*}instrument", "-1"))
                if note_id in removed or (
                    edit.drumkit is not None and note_id not in instrument_ids
                ):
                    note_list.remove(note)
    for pattern_edit in edit.patterns:
        if pattern_edit.name not in by_name:
            by_name[pattern_edit.name] = _new_pattern(patterns, pattern_edit.name)
        _edit_pattern(by_name[pattern_edit.name], pattern_edit, instrument_ids)
    if edit.arrangement is not None:
        sequence = _replace(root, "patternSequence")
        for column in edit.arrangement:
            group = SubElement(sequence, "group")
            for name in dict.fromkeys(column):
                if name not in by_name:
                    raise ValueError(f"Arrangement references unknown pattern: {name}.")
                SubElement(group, "patternID").text = name
    if edit.virtual_patterns is not None:
        _virtual_patterns(root, edit.virtual_patterns, set(by_name))
    if edit.tempo_markers is not None:
        timeline = _replace(root, "BPMTimeLine")
        for column_index, bpm in sorted(
            {marker.column: marker.bpm for marker in edit.tempo_markers}.items()
        ):
            _fields(SubElement(timeline, "newBPM"), {"BAR": column_index, "BPM": bpm})
    if edit.tags is not None:
        timeline = _replace(root, "timeLineTag")
        for column_index, text in sorted(
            {tag.column: tag.text for tag in edit.tags}.items()
        ):
            _fields(SubElement(timeline, "newTAG"), {"BAR": column_index, "TAG": text})


def instrument_details(song: Element, instrument_id: int) -> Fields:
    """Describe one instrument of a song or of a drumkit manifest."""
    instrument = next(
        (
            item
            for item in song.findall("{*}instrumentList/{*}instrument")
            if item.findtext("{*}id") == str(instrument_id)
        ),
        None,
    )
    if instrument is None:
        raise ValueError(f"Unknown instrument ID {instrument_id}.")
    return {
        **{
            item.tag.rsplit("}", maxsplit=1)[-1]: item.text
            for item in instrument
            if isinstance(item.tag, str) and len(item) == 0
        },
        "pan": _pan(instrument),
        "components": [
            {
                **_values(component, "component_id", "gain"),
                "layers": [
                    _values(
                        layer,
                        "filename",
                        "min",
                        "max",
                        "gain",
                        "pitch",
                        "ismodified",
                        "startframe",
                        "endframe",
                        "loopframe",
                        "loops",
                        "smode",
                    )
                    for layer in component.findall("{*}layer")
                ],
            }
            for component in instrument.findall("{*}instrumentComponent")
        ],
    }


def make_pattern(drumkit: str, edits: Pattern) -> Element:
    root = Element(
        "drumkit_pattern", {"xmlns": "http://www.hydrogen-music.org/drumkit_pattern"}
    )
    SubElement(root, "drumkit_name").text = drumkit
    _edit_pattern(_new_pattern(root, edits.name), edits)
    return root


def load_pattern(path: Path, offset: int, limit: int) -> Fields:
    root = read_xml(path, "drumkit_pattern")
    pattern = root.find("{*}pattern")
    if pattern is None:
        raise ValueError("Hydrogen pattern file has no pattern element.")
    return {
        "drumkit": root.findtext("{*}drumkit_name"),
        **pattern_details(pattern, offset, limit),
    }


def make_playlist(name: str, songs: list[Path]) -> Element:
    root = Element("playlist", {"xmlns": "http://www.hydrogen-music.org/playlist"})
    SubElement(root, "name").text = name
    entries = SubElement(root, "songs")
    for path in songs:
        _fields(
            SubElement(entries, "song"),
            {"path": str(path), "scriptPath": "", "scriptEnabled": False},
        )
    return root


def load_playlist(path: Path) -> Fields:
    root = read_xml(path, "playlist")
    return {
        "name": root.findtext("{*}name"),
        "songs": [
            _values(song, "path", "scriptPath", "scriptEnabled")
            for song in root.findall("{*}songs/{*}song")
        ],
    }


def kit_from_song(
    song: Element,
    details: Fields,
    selected: list[int] | None,
    locate: Callable[[Element, str], Path],
) -> tuple[Element, dict[str, Path]]:
    """Draft a drumkit manifest from song instruments.

    Returns the manifest and the sample files it needs, keyed by their name in the
    kit folder. A drumkit stores whole samples, so trims and loops are left out.
    """
    instruments = song.findall("{*}instrumentList/{*}instrument")
    if selected is not None:
        by_id = {item.findtext("{*}id"): item for item in instruments}
        missing = [number for number in selected if str(number) not in by_id]
        if missing:
            raise ValueError(f"Unknown instrument IDs: {missing}.")
        instruments = [by_id[str(number)] for number in dict.fromkeys(selected)]
    if not instruments:
        raise ValueError("The song has no instruments for a drumkit.")
    root = Element("drumkit_info", {"xmlns": KIT_NAMESPACE})
    _fields(root, details)
    components = SubElement(root, "componentList")
    for component in song.findall("{*}componentList/{*}drumkitComponent"):
        components.append(_plain(component))
    if len(components) == 0:
        _fields(
            SubElement(components, "drumkitComponent"),
            {"id": 0, "name": "Main", "volume": 1},
        )
    listing = SubElement(root, "instrumentList")
    files: dict[str, Path] = {}
    names: dict[Path, str] = {}
    for instrument in instruments:
        copy = _plain(instrument)
        for tag in ("drumkitPath", "drumkit", "drumkitLookup"):
            for stale in copy.findall(tag):
                copy.remove(stale)
        for layer in copy.iter("layer"):
            filename = layer.findtext("filename")
            if not filename:
                continue
            source = locate(instrument, filename)
            if source not in names:
                # The manifest owns the name drumkit.xml in the kit folder.
                taken = {name.casefold() for name in files} | {"drumkit.xml"}
                name, count = source.name, 1
                while name.casefold() in taken:
                    count += 1
                    name = f"{source.stem}-{count}{source.suffix}"
                names[source] = name
                files[name] = source
            for field in list(layer):
                if field.tag not in KIT_LAYER_FIELDS:
                    layer.remove(field)
            _fields(layer, {"filename": names[source]})
        listing.append(copy)
    return root, files


def enable_osc(preferences: Element, port: int) -> None:
    """Switch on OSC control and feedback in a Hydrogen preferences document."""
    engine = preferences.find("{*}audio_engine")
    if engine is None:
        engine = SubElement(preferences, "audio_engine")
    osc = engine.find("{*}osc_configuration")
    if osc is None:
        osc = SubElement(engine, "osc_configuration")
    _fields(
        osc, {"oscServerPort": port, "oscEnabled": True, "oscFeedbackEnabled": True}
    )


def kit_details(path: Path) -> Fields:
    root = read_xml(path, "drumkit_info")
    return {
        **_values(root, "name", "author", "info", "license"),
        "instruments": [
            _values(item, "id", "name", "midiOutNote")
            for item in root.findall("{*}instrumentList/{*}instrument")
        ],
    }
