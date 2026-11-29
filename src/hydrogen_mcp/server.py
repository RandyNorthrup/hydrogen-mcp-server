"""FastMCP tools, resources and stdio entry point."""

import argparse
import json
import shutil
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PureWindowsPath
from threading import Lock
from time import monotonic, sleep
from typing import Annotated, Literal

# Only these types are imported. read_xml handles input with DefusedXMLParser.
from xml.etree.ElementTree import Element, ParseError  # nosec B405

from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from pydantic import Field

from . import desktop, native
from .audio import audio_details
from .files import (
    AUDIO,
    KIT,
    MIDI,
    PATTERN,
    PLAYLIST,
    RENDER_AUDIO,
    SONG,
    FileRef,
    Scope,
    Settings,
    input_file,
    library_root,
    list_files,
    new_project_path,
    project_output,
    read_xml,
    replace_xml,
    write_bytes,
    write_xml,
)
from .midi import (
    MAX_MIDI_BYTES,
    export_midi,
    import_midi,
    instrument_notes,
    note_map,
)
from .osc import LiveOsc, control_address, describe_controls
from .project import (
    Fields,
    InstrumentId,
    Label,
    Pattern,
    SongEdits,
    blank_song,
    edit_song,
    enable_osc,
    instrument_details,
    kit_details,
    kit_from_song,
    load_pattern,
    load_playlist,
    make_pattern,
    make_playlist,
    preserve_assets,
    relative_asset,
    song_details,
)

READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
NEW_FILE = {"destructiveHint": False, "openWorldHint": False}
LOCAL_CHANGE = {"destructiveHint": True, "openWorldHint": False}
Kind = Literal["songs", "patterns", "playlists", "drumkits", "audio", "midi"]
NoteOffset = Annotated[int, Field(ge=0, le=10_000_000)]
NoteLimit = Annotated[int, Field(ge=1, le=250)]
Output = Annotated[str, Field(min_length=1, max_length=1000)]
SampleRate = Annotated[int, Field(ge=8000, le=192_000)]
BitDepth = Literal[8, 16, 24, 32]
Interpolation = Literal[0, 1, 2, 3, 4]
SAVE_TIMEOUT = 4
SAVE_POLL_SECONDS = 0.08
PACKAGE = "hydrogen-mcp-server"
try:
    VERSION = version(PACKAGE)
except PackageNotFoundError:  # Source tree on the path without an installed package.
    VERSION = "0+unknown"
INSTRUCTIONS = (
    "Use hydrogen_list for local assets and hydrogen_controls for live action names. "
    "File references are paths relative to the projects, user or factory folder. "
    "Timing: 48 ticks per quarter note and 192 per 4/4 bar. Note positions, song columns "
    "and OSC indexes are zero-based. Mixer strip numbers are one-based. "
    "Offline: hydrogen_edit_song composes a new song file from a template or from a blank "
    "song with a drumkit, hydrogen_import_midi converts a MIDI file, hydrogen_render "
    "writes audio and hydrogen_read_audio confirms its length and level. Existing files "
    "are never replaced, so choose a new output path for each version. "
    "Live: hydrogen_launch opens the app with OSC enabled and waits until it answers. "
    "Hydrogen OSC calls report UDP delivery only. hydrogen_status shows observed mixer "
    "feedback and explains missing feedback in a hint. Use hydrogen_save_as for a "
    "verified snapshot of the current song. To change notes or instruments of the open "
    "song, call hydrogen_save_as, then hydrogen_edit_song with that file as source, then "
    "hydrogen_open_song with the result."
)
SESSION_FOLDER = ".hydrogen-mcp"
INTERFACE_SETTLE_SECONDS = 0.25
DEFAULT_PREFERENCES = "hydrogen.default.conf"
EXTENSIONS: dict[Kind, tuple[str, ...]] = {
    "songs": SONG,
    "patterns": PATTERN,
    "playlists": PLAYLIST,
    "drumkits": KIT,
    "audio": AUDIO,
    "midi": MIDI,
}


def _saved_config(settings: Settings) -> Fields:
    found = settings.config.is_file()
    report: Fields = {
        "preferences_file": str(settings.config),
        "preferences_found": found,
    }
    if not found:
        return report
    try:
        osc = read_xml(settings.config, "hydrogen_preferences").find(
            ".//{*}osc_configuration"
        )
    except (OSError, ParseError, ValueError) as error:
        return {**report, "preferences_error": str(error)}
    for key, tag in (
        ("saved_osc_enabled", "oscEnabled"),
        ("saved_osc_feedback", "oscFeedbackEnabled"),
        ("saved_osc_port", "oscServerPort"),
    ):
        report[key] = osc.findtext(f"{{*}}{tag}") if osc is not None else None
    return report


def _file_stamp(path: Path) -> tuple[int, int] | None:
    """Identify one written version of a file, or None while it does not exist."""
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size


def _osc_hint(settings: Settings, saved: Fields) -> str:
    """Name the most likely reason that no OSC feedback arrived."""
    if native.osc_support(settings.app) is False:
        return (
            "This Hydrogen build has no OSC support, so live control is unavailable. "
            "The official macOS app is built without it."
        )
    if not saved.get("preferences_found") or "preferences_error" in saved:
        return (
            f"No readable Hydrogen preferences at {settings.config}. Open Hydrogen "
            "with hydrogen_launch, or set HYDROGEN_CONFIG to its preferences file."
        )
    if saved.get("saved_osc_enabled") != "true":
        return (
            "OSC support is off in Hydrogen's preferences. Open Hydrogen with "
            "hydrogen_launch, which enables OSC for that session, or enable OSC support "
            "and OSC feedback under Preferences > OSC and restart Hydrogen."
        )
    if saved.get("saved_osc_port") != str(settings.port):
        return (
            f"Hydrogen's preferences use OSC port {saved.get('saved_osc_port')}, and this "
            f"server sends to port {settings.port}. Set HYDROGEN_OSC_PORT to match, or "
            "open Hydrogen with hydrogen_launch."
        )
    if saved.get("saved_osc_feedback") != "true":
        return (
            "OSC feedback is off in Hydrogen's preferences. Commands still arrive. "
            "Enable OSC feedback under Preferences > OSC to read the mixer state."
        )
    return (
        "Hydrogen is not answering on this port. Open it with hydrogen_launch. If it is "
        "already open, restart it: Hydrogen opens its OSC listener at startup."
    )


def _session_preferences(settings: Settings) -> Path | None:
    """Copy the preferences with OSC enabled, for one launched instance.

    The copy lives in the projects folder. The preferences file itself stays unchanged.
    """
    for source in (settings.config, settings.roots["factory"] / DEFAULT_PREFERENCES):
        try:
            document = read_xml(source, "hydrogen_preferences")
        except (OSError, ParseError, ValueError):
            continue
        enable_osc(document, settings.port)
        root = library_root(settings, "projects")
        destination = root / SESSION_FOLDER / "hydrogen.conf"
        replace_xml(root, destination, document)
        return destination
    return None


def _kit_manifest(settings: Settings, ref: FileRef) -> Path:
    manifest = input_file(settings, ref, (".xml",))
    if manifest.name.lower() != "drumkit.xml":
        raise ValueError("Select a drumkit.xml manifest from hydrogen_list.")
    return manifest


def _environment(settings: Settings) -> Fields:
    return {
        "server_version": VERSION,
        "application_available": shutil.which(settings.app) is not None,
        "cli_available": shutil.which(settings.cli) is not None,
        "osc_supported": native.osc_support(settings.app),
        "windows_desktop_controls": sys.platform == "win32",
        "roots": {key: str(path) for key, path in settings.roots.items()},
        "missing_roots": [
            key for key, path in settings.roots.items() if not path.is_dir()
        ],
        **_saved_config(settings),
    }


def create_server(settings: Settings) -> FastMCP:
    live = LiveOsc(settings.port)
    save_lock = Lock()

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncIterator[None]:
        try:
            yield
        finally:
            live.close()

    mcp = FastMCP(
        "Hydrogen Drum Machine",
        version=VERSION,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
        strict_input_validation=True,
    )

    def load_kit(ref: FileRef) -> tuple[Element, Path]:
        manifest = _kit_manifest(settings, ref)
        return read_xml(manifest, "drumkit_info"), manifest.parent

    def template_song(source: FileRef | None, destination: Path) -> Element:
        """Load a copy of a template for a new destination, or start a blank song."""
        if source is None:
            return blank_song()
        original = input_file(settings, source, SONG)
        song = read_xml(original, "song")
        preserve_assets(song, original, destination)
        return song

    def apply(song: Element, edit: SongEdits, destination: Path) -> None:
        edit_song(
            song,
            edit,
            lambda ref: relative_asset(input_file(settings, ref, AUDIO), destination),
            load_kit,
        )

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_controls() -> list[Fields]:
        """List live OSC actions and their argument order, ranges and indexing."""
        return describe_controls()

    @mcp.resource("hydrogen://reference/osc", mime_type="application/json")
    def osc_reference() -> str:
        return json.dumps(describe_controls(), indent=2)

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_status(refresh: bool = False) -> Fields:
        """Report local paths, saved OSC settings and timestamped live mixer feedback."""
        if refresh:
            live.close()
        environment = _environment(settings)
        feedback = live.observe()
        if feedback["last_feedback_received_at"] is None:
            feedback["hint"] = _osc_hint(settings, environment)
        return {**environment, "osc": feedback}

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_desktop_windows() -> list[Fields]:
        """List visible Windows dialogs and windows owned by the configured Hydrogen executable."""
        return desktop.list_windows(settings.app)

    @mcp.tool(annotations=READ_ONLY, timeout=10)
    def hydrogen_desktop_image(window: Annotated[int, Field(gt=0)]) -> Image:
        """Capture the client area of a selected Hydrogen window as PNG, using its own window surface."""
        return Image(data=desktop.capture(settings.app, window), format="png")

    @mcp.tool(annotations=LOCAL_CHANGE)
    def hydrogen_desktop_input(
        window: Annotated[int, Field(gt=0)],
        command: Annotated[desktop.Command, Field(discriminator="action")],
    ) -> Fields:
        """Interact with a selected Hydrogen window. Use image coordinates for click, right click, double click, drag and scroll, or send a keyboard chord or literal text."""
        desktop.send_input(settings.app, window, command)
        return {
            "window": window,
            "action": command.action,
            "delivery": "sent_to_foreground",
        }

    @mcp.tool(annotations=LOCAL_CHANGE)
    def hydrogen_live(
        action: Annotated[str, Field(min_length=1, max_length=64)],
        values: Annotated[list[float] | None, Field(max_length=2)] = None,
        strip: int | None = None,
    ) -> Fields:
        """Send a live action for transport, recording, tempo, mixer, timeline, playlist, triggering or pattern controls. Discover exact arguments with hydrogen_controls. Mutating actions affect the active Hydrogen session."""
        arguments = values if values is not None else []
        return live.send(control_address(action, arguments, strip), arguments)

    @mcp.tool(annotations=LOCAL_CHANGE)
    def hydrogen_open_song(source: FileRef) -> Fields:
        """Open an existing song in Hydrogen, replacing the current session. Save current edits first."""
        path = input_file(settings, source, SONG)
        read_xml(path, "song")
        return live.send("OPEN_SONG", [str(path)])

    @mcp.tool(annotations=LOCAL_CHANGE)
    def hydrogen_new_song(output: Output) -> Fields:
        """Start a blank song at a new project path. Replaces the active song and writes when saved."""
        destination = project_output(settings, output, SONG)
        return {"path": str(destination), **live.send("NEW_SONG", [str(destination)])}

    @mcp.tool(annotations=LOCAL_CHANGE)
    def hydrogen_save_as(output: Output) -> Fields:
        """Save the current song to a new project path, make it active and verify valid song XML was written."""
        with save_lock:
            destination = project_output(settings, output, SONG)
            live.send("SAVE_SONG_AS", [str(destination)])
            deadline = monotonic() + SAVE_TIMEOUT
            while monotonic() < deadline:
                try:
                    saved = read_xml(destination, "song")
                except (FileNotFoundError, PermissionError, ParseError):
                    sleep(SAVE_POLL_SECONDS)
                    continue
                return {
                    "path": str(destination),
                    "name": saved.findtext("{*}name"),
                    "delivery": "verified_file",
                }
        raise ValueError(
            "Hydrogen did not write the song in time. Check that the app is open and OSC uses the configured port."
        )

    @mcp.tool(annotations=LOCAL_CHANGE)
    def hydrogen_add_live_pattern(name: Label) -> Fields:
        """Create an empty pattern in the active Hydrogen song."""
        return live.send("NEW_PATTERN", [name])

    @mcp.tool(annotations=LOCAL_CHANGE)
    def hydrogen_open_pattern(source: FileRef) -> Fields:
        """Import a standalone pattern into the active Hydrogen song."""
        path = input_file(settings, source, PATTERN)
        load_pattern(path, 0, 1)
        return live.send("OPEN_PATTERN", [str(path)])

    @mcp.tool(annotations=LOCAL_CHANGE)
    def hydrogen_load_drumkit(
        source: FileRef, keep_used_instruments: bool = True
    ) -> Fields:
        """Load an installed drumkit given its drumkit.xml manifest through the live app."""
        manifest = _kit_manifest(settings, source)
        kit_details(manifest)
        return live.send(
            "LOAD_DRUMKIT", [str(manifest.parent), float(keep_used_instruments)]
        )

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_launch(
        song: FileRef | None = None,
        playlist: FileRef | None = None,
        wait_seconds: Annotated[float, Field(ge=0, le=60)] = 15,
        enable_osc: bool = True,
    ) -> Fields:
        """Open a new desktop Hydrogen process with an optional song or script-free playlist, then wait up to wait_seconds until it answers over OSC and its interface has loaded. Fails when a Hydrogen instance already answers on the OSC port. When the saved preferences have OSC off or use another port, enable_osc starts this instance from a copy of the preferences with OSC and feedback on. The copy lives in the projects folder, and the preferences file itself stays unchanged."""
        if song is not None and playlist is not None:
            raise ValueError("Choose one startup file.")
        song_path = input_file(settings, song, SONG) if song is not None else None
        playlist_path = (
            input_file(settings, playlist, PLAYLIST) if playlist is not None else None
        )
        if song_path is not None:
            read_xml(song_path, "song")
        if playlist_path is not None:
            root = read_xml(playlist_path, "playlist")
            if any(
                entry.findtext("{*}scriptEnabled", "false").strip().lower()
                not in {"false", "0"}
                for entry in root.findall("{*}songs/{*}song")
            ):
                raise ValueError(
                    "Launch requires a playlist with all scripts disabled."
                )
        native.application(settings)
        # A second instance could not bind the port, and OSC would keep reaching the first.
        live.close()
        if live.observe()["last_feedback_received_at"] is not None:
            raise ValueError(
                f"A Hydrogen instance already answers on OSC port {settings.port}. "
                "Control it with the live tools, or close it first with the QUIT action."
            )
        saved = _saved_config(settings)
        supported = native.osc_support(settings.app) is not False
        answers = (
            supported
            and saved.get("saved_osc_enabled") == "true"
            and saved.get("saved_osc_feedback") == "true"
            and saved.get("saved_osc_port") == str(settings.port)
        )
        preferences = settings.config
        if supported and enable_osc and not answers:
            session = _session_preferences(settings)
            if session is not None:
                preferences, answers = session, True
        written = _file_stamp(preferences)
        pid = native.launch(settings, song_path, playlist_path, preferences)
        # Drop feedback from an earlier instance. Readiness must come from this one.
        live.close()
        started = monotonic()
        ready = answers and live.wait_for_feedback(wait_seconds)
        # OSC answers a few seconds before the interface accepts actions such as QUIT.
        # Hydrogen saves its preferences as the last step before its interface is ready.
        while not (loaded := _file_stamp(preferences) != written):
            if monotonic() - started >= wait_seconds:
                break
            sleep(SAVE_POLL_SECONDS)
        if loaded:
            sleep(INTERFACE_SETTLE_SECONDS)
        result: Fields = {
            "launcher_pid": pid,
            "requested_osc_port": settings.port,
            "preferences_file": str(preferences),
            "session_preferences": preferences != settings.config,
            "osc_ready": ready,
            "interface_ready": loaded,
            "waited_seconds": round(monotonic() - started, 1),
        }
        if not ready:
            result["osc_hint"] = (
                "Hydrogen has not answered yet. Call hydrogen_status in a few seconds."
                if answers
                else _osc_hint(settings, saved)
                if not supported or not enable_osc
                else "No preferences file could be copied to enable OSC. Enable OSC "
                "support and OSC feedback under Preferences > OSC."
            )
        return result

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_list(
        kind: Kind,
        scope: Scope = "projects",
        folder: Output | None = None,
        limit: Annotated[int, Field(ge=1, le=1000)] = 100,
    ) -> Fields:
        """Find native songs, patterns, playlists, drumkit manifests and archives, or rendered audio."""
        return list_files(settings, scope, folder, EXTENSIONS[kind], limit)

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_read_song(
        source: FileRef,
        pattern: Label | None = None,
        note_offset: NoteOffset = 0,
        note_limit: NoteLimit = 100,
    ) -> Fields:
        """Inspect a song's mixer, instrument IDs, pattern list, arrangement and timeline. Supply a pattern name to read its notes in pages."""
        return song_details(
            read_xml(input_file(settings, source, SONG), "song"),
            pattern,
            note_offset,
            note_limit,
        )

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_edit_song(
        output: Output, edit: SongEdits, source: FileRef | None = None
    ) -> Fields:
        """Create a new song from a template, or from a blank song when source is omitted. Edit sequencer, mixer, instruments, sample layers, playback track or velocity automation. Set drumkit to use the instruments of an installed kit, and reset_patterns to start with an empty sequence."""
        destination = project_output(settings, output, SONG)
        song = template_song(source, destination)
        apply(song, edit, destination)
        write_xml(destination, song)
        return {
            "path": str(destination),
            "name": song.findtext("{*}name"),
            "pattern_count": len(song.findall("{*}patternList/{*}pattern")),
            "instrument_count": len(song.findall("{*}instrumentList/{*}instrument")),
        }

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_import_midi(
        source: FileRef,
        output: Output,
        template: FileRef | None = None,
        drumkit: FileRef | None = None,
        channel: Annotated[int, Field(ge=1, le=16)] | None = None,
        pitched_instrument: InstrumentId | None = None,
        note_lengths: bool = False,
        pattern_prefix: Label = "MIDI",
    ) -> Fields:
        """Convert a Standard MIDI File into a new song with one pattern per distinct bar. Instruments come from the template song or the drumkit.xml manifest. A MIDI note plays the instrument whose MIDI output note it matches, the same mapping hydrogen_export_midi writes. Set pitched_instrument to play every other note as a key of that instrument, for a bass line or melody. Set channel 1 to 16 to read a single channel, such as 10 for drums. Notes play their whole sample unless note_lengths keeps the MIDI durations. Time signatures set the pattern sizes, and tempo changes and markers snap to bar starts."""
        midi = input_file(settings, source, MIDI)
        if midi.stat().st_size > MAX_MIDI_BYTES:
            raise ValueError("The MIDI file exceeds the 16 MiB limit.")
        destination = project_output(settings, output, SONG)
        song = template_song(template, destination)
        if drumkit is not None:
            apply(song, SongEdits(drumkit=drumkit), destination)
        bases = instrument_notes(song)
        if not bases:
            raise ValueError("Choose a template song or a drumkit with instruments.")
        if pitched_instrument is not None and pitched_instrument not in bases:
            raise ValueError(f"Unknown instrument ID {pitched_instrument}.")
        notes, shadowed = note_map(song)
        edit, report = import_midi(
            midi.read_bytes(),
            notes,
            channel=None if channel is None else channel - 1,
            prefix=pattern_prefix,
            pitched=None
            if pitched_instrument is None
            else (pitched_instrument, bases[pitched_instrument][1]),
            keep_lengths=note_lengths,
        )
        apply(song, edit, destination)
        write_xml(destination, song)
        return {
            "path": str(destination),
            **report,
            "instruments_sharing_a_note": shadowed,
        }

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_read_instrument(source: FileRef, instrument: InstrumentId) -> Fields:
        """Read one instrument of a song or of a drumkit.xml manifest: parameters, components, sample layers and region settings."""
        if source.path.lower().endswith(".xml"):
            return instrument_details(
                read_xml(_kit_manifest(settings, source), "drumkit_info"), instrument
            )
        song = read_xml(input_file(settings, source, SONG), "song")
        return instrument_details(song, instrument)

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_read_audio(source: FileRef) -> Fields:
        """Report channels, sample rate, frame count and duration of an audio file, such as a render or a sample, in any format Hydrogen renders: WAV, Wave64, AIFF, AU, CAF, FLAC, Ogg Vorbis, Opus, MP3 and VOC. PCM and float files in WAV, Wave64, AIFF, AU and CAF also report bit depth, peak level and whether they are silent."""
        return audio_details(input_file(settings, source, AUDIO))

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_read_pattern(
        source: FileRef, note_offset: NoteOffset = 0, note_limit: NoteLimit = 100
    ) -> Fields:
        """Inspect a standalone pattern and read its notes in pages."""
        return load_pattern(
            input_file(settings, source, PATTERN), note_offset, note_limit
        )

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_write_pattern(
        output: Output, drumkit: Label, pattern: Pattern
    ) -> Fields:
        """Create a native .h2pattern file for the named drumkit and note instrument IDs."""
        destination = project_output(settings, output, PATTERN)
        write_xml(destination, make_pattern(drumkit, pattern))
        return {"path": str(destination), "name": pattern.name}

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_read_playlist(source: FileRef) -> Fields:
        """Read ordered song paths and script-enabled flags in a playlist."""
        return load_playlist(input_file(settings, source, PLAYLIST))

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_write_playlist(
        output: Output,
        name: Label,
        songs: Annotated[list[FileRef], Field(max_length=1000)],
    ) -> Fields:
        """Create a native playlist of the selected songs in order, with scripts disabled."""
        destination = project_output(settings, output, PLAYLIST)
        paths = [input_file(settings, source, SONG) for source in songs]
        write_xml(destination, make_playlist(name, paths))
        return {"path": str(destination), "songs": len(paths)}

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_read_drumkit(source: FileRef) -> Fields:
        """Inspect a drumkit.xml manifest, including instrument IDs and metadata."""
        return kit_details(_kit_manifest(settings, source))

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_validate_drumkit(source: FileRef, legacy: bool = False) -> Fields:
        """Validate a drumkit.xml manifest or .h2drumkit archive with Hydrogen's native CLI."""
        path = input_file(settings, source, KIT)
        native.validate_kit(settings, path, legacy)
        return {"valid": True, "path": str(path), "legacy": legacy}

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_import_drumkit(
        source: FileRef,
        destination: Literal["projects", "user"] = "user",
        folder: Label | None = None,
        upgrade: bool = False,
    ) -> Fields:
        """Extract a drumkit archive to a new folder. Upgrade mode accepts an archive or drumkit.xml and converts a copy to the current format."""
        path = input_file(settings, source, KIT if upgrade else (".h2drumkit",))
        if path.suffix.lower() == ".xml":
            path = _kit_manifest(settings, source)
        directory = settings.roots[destination] / "drumkits"
        if not directory.resolve().is_relative_to(settings.roots[destination]):
            raise ValueError("Drumkit directory resolves outside the destination root.")
        return {
            "path": str(
                native.import_kit(settings, path, directory, folder, upgrade=upgrade)
            ),
            "upgraded": upgrade,
        }

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_create_drumkit(
        source: FileRef,
        name: Label,
        destination: Literal["projects", "user"] = "user",
        folder: Label | None = None,
        instruments: Annotated[
            list[InstrumentId] | None, Field(min_length=1, max_length=1000)
        ] = None,
        author: Annotated[str, Field(max_length=300)] = "",
        info: Annotated[str, Field(max_length=10_000)] = "",
        license: Annotated[str, Field(max_length=300)] = "",
    ) -> Fields:
        """Create a drumkit in a new folder from the instruments of a song, such as one built with sample_instruments. Pass instrument IDs or use all instruments. The samples are copied into the kit, and Hydrogen writes and validates its manifest. The result holds a drumkit reference for hydrogen_edit_song, hydrogen_load_drumkit and hydrogen_export_drumkit. A drumkit stores whole samples, so sample trims and loops stay with the song."""
        song_path = input_file(settings, source, SONG)

        def locate(instrument: Element, filename: str) -> Path:
            """Find a layer sample the way Hydrogen does, and keep it inside the roots."""
            plain = filename.replace("\\", "/")
            kit = instrument.findtext("{*}drumkit", "")
            kits = [
                Path(path) for path in (instrument.findtext("{*}drumkitPath"),) if path
            ] + [
                settings.roots[scope] / "drumkits" / kit
                for scope in ("user", "factory")
                if kit
            ]
            # A name with a folder is relative to the song first, as in Hydrogen.
            named = "/" in plain or PureWindowsPath(plain).is_absolute()
            folders = [song_path.parent, *kits] if named else kits
            for base in folders:
                candidate = (base / plain).resolve()
                if candidate.is_file() and any(
                    candidate.is_relative_to(root) for root in settings.roots.values()
                ):
                    return candidate
            raise ValueError(
                f"Sample {filename} of instrument {instrument.findtext('{*}name')} "
                "is not a file inside the projects, user or factory folder."
            )

        manifest, samples = kit_from_song(
            read_xml(song_path, "song"),
            {"name": name, "author": author, "info": info, "license": license},
            instruments,
            locate,
        )
        directory = settings.roots[destination] / "drumkits"
        if not directory.resolve().is_relative_to(settings.roots[destination]):
            raise ValueError("Drumkit directory resolves outside the destination root.")
        created = native.create_kit(
            settings, manifest, samples, directory, folder or name
        )
        return {
            "path": str(created),
            "drumkit": {
                "scope": destination,
                "path": f"drumkits/{created.name}/drumkit.xml",
            },
            "instruments": len(manifest.findall("instrumentList/instrument")),
            "samples": len(samples),
        }

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_export_drumkit(source: FileRef, output: Output) -> Fields:
        """Export a native drumkit manifest and its samples to a new .h2drumkit archive."""
        manifest = _kit_manifest(settings, source)
        destination = project_output(settings, output, (".h2drumkit",))
        return {
            "path": str(destination),
            "bytes": native.export_kit(settings, manifest, destination),
        }

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_render(
        source: FileRef,
        output: Output,
        sample_rate: SampleRate = 44_100,
        bit_depth: BitDepth = 16,
        compression: Annotated[float, Field(ge=0, le=1)] = 0,
        interpolation: Interpolation = 0,
    ) -> Fields:
        """Render a song using h2cli. Select the format via the output extension. Interpolation 0 to 4 selects linear, cosine, third, cubic or Hermite. Codec support depends on the installed build."""
        song = input_file(settings, source, SONG)
        destination = project_output(settings, output, RENDER_AUDIO)
        size = native.render(
            settings,
            song,
            destination,
            native.RenderOptions(sample_rate, bit_depth, compression, interpolation),
        )
        return {
            "path": str(destination),
            "bytes": size,
            "sample_rate": sample_rate,
            "requested_bit_depth": bit_depth,
        }

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_render_stems(
        source: FileRef,
        output_folder: Output,
        instruments: Annotated[
            list[InstrumentId] | None, Field(min_length=1, max_length=native.MAX_STEMS)
        ] = None,
        sample_rate: SampleRate = 44_100,
        bit_depth: BitDepth = 24,
        interpolation: Interpolation = 0,
    ) -> Fields:
        """Render separate stereo WAV stems in a new project folder. Pass instrument IDs or use all instruments. Stems use their mixer settings and exclude the playback track."""
        song = input_file(settings, source, SONG)
        destination = new_project_path(settings, output_folder)
        options = native.RenderOptions(
            sample_rate, bit_depth, interpolation=interpolation
        )
        return {
            "path": str(destination),
            "stems": native.render_stems(
                settings, song, destination, instruments, options
            ),
        }

    @mcp.tool(annotations=NEW_FILE)
    def hydrogen_export_midi(source: FileRef, output: Output) -> Fields:
        """Export an arranged song as Standard MIDI File type 1 the way Hydrogen does: tempo and time signatures, timeline tags as markers, notes on each instrument's MIDI output note and channel, and velocity automation. skipped_notes counts notes that make no sound, sit outside their pattern, belong to no instrument or fall outside the MIDI pitch range. columns_without_time_signature counts columns whose length no MIDI time signature can express."""
        song = read_xml(input_file(settings, source, SONG), "song")
        destination = project_output(settings, output, MIDI)
        payload, report = export_midi(song)
        write_bytes(destination, payload)
        return {"path": str(destination), "bytes": len(payload), **report}

    return mcp


mcp = create_server(Settings.from_env())


def main() -> None:
    """Launch the local MCP stdio transport, or report the installation with --check."""
    parser = argparse.ArgumentParser(
        prog="hydrogen-mcp",
        description="Local MCP server for the Hydrogen drum machine. Runs over stdio.",
    )
    parser.add_argument("--version", action="version", version=f"{PACKAGE} {VERSION}")
    parser.add_argument(
        "--check",
        action="store_true",
        help="print the detected Hydrogen paths as JSON and exit with status 1 when the app or h2cli is missing",
    )
    if parser.parse_args().check:
        report = _environment(Settings.from_env())
        print(json.dumps(report, indent=2))
        available = report["application_available"] and report["cli_available"]
        raise SystemExit(0 if available else 1)
    mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
