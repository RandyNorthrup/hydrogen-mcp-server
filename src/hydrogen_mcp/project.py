"""Offline editing for Hydrogen's sequencer files."""

from collections.abc import Callable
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
    midi_note: int = Field(default=36, ge=0, le=127)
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
    mode: Literal["song", "pattern"] | None = None
    loopEnabled: bool | None = None
    isMuted: bool | None = None
    isTimelineActivated: bool | None = None
    swing_factor: Unit | None = None
    humanize_time: Unit | None = None
    humanize_velocity: Unit | None = None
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
        ),
        "instruments": [
            {
                "index": index,
                **_values(
                    instrument,
                    "id",
                    "name",
                    "drumkit",
                    "volume",
                    "pan",
                    "midiOutNote",
                    "isMuted",
                    "isSoloed",
                ),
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
    _fields(pattern, edits.model_dump(exclude_none=True, exclude={"notes"}))
    size = int(pattern.findtext("{*}size", str(TICKS_PER_BAR)))
    if edits.notes is None:
        if edits.size is not None and any(
            int(note.findtext("{*}position", "0")) >= size
            for note in pattern.findall("{*}noteList/{*}note")
        ):
            raise ValueError(
                f"Pattern {edits.name} has existing notes outside the requested size."
            )
        return
    notes = _replace(pattern, "noteList")
    for note in sorted(edits.notes, key=lambda item: item.position):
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
    instrument = SubElement(instrument_list, "instrument")
    _fields(
        instrument,
        {
            "id": change.id,
            "name": change.name,
            "volume": change.volume,
            "pan": change.pan,
            "gain": 1,
            "applyVelocity": True,
            "sampleSelectionAlgo": "VELOCITY",
            "midiOutNote": change.midi_note,
            "midiOutChannel": change.midi_channel,
            "Attack": 0,
            "Decay": 0,
            "Sustain": 1,
            "Release": 1000,
        },
    )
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


def edit_song(
    root: Element, edit: SongEdits, resolve_sample: Callable[[FileRef], str]
) -> None:
    collections = {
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
            instruments[change.id], change.model_dump(exclude_none=True, exclude={"id"})
        )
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
    if removed:
        for note_list in patterns.findall("{*}pattern/{*}noteList"):
            for note in note_list.findall("{*}note"):
                if int(note.findtext("{*}instrument", "-1")) in removed:
                    note_list.remove(note)
    instrument_ids = set(instruments)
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
            item.tag: item.text
            for item in instrument
            if isinstance(item.tag, str) and len(item) == 0
        },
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
            _values(song, "path", "scriptEnabled")
            for song in root.findall("{*}songs/{*}song")
        ],
    }


def kit_details(path: Path) -> Fields:
    root = read_xml(path, "drumkit_info")
    return {
        **_values(root, "name", "author", "info", "license"),
        "instruments": [
            _values(item, "id", "name", "midiOutNote")
            for item in root.findall("{*}instrumentList/{*}instrument")
        ],
    }
