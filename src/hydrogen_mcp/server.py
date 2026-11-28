"""FastMCP tools, resources and stdio entry point."""

import json
import shutil
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from typing import Annotated, Literal

# Only the exception type is imported. read_xml handles input with DefusedXMLParser.
from xml.etree.ElementTree import ParseError  # nosec B405

from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from pydantic import Field

from . import desktop, native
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
    list_files,
    new_project_path,
    project_output,
    read_xml,
    write_bytes,
    write_xml,
)
from .midi import export_midi
from .osc import LiveOsc, control_address, describe_controls
from .project import (
    Fields,
    InstrumentId,
    Label,
    Pattern,
    SongEdits,
    edit_song,
    instrument_details,
    kit_details,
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
EXTENSIONS: dict[Kind, tuple[str, ...]] = {
    "songs": SONG,
    "patterns": PATTERN,
    "playlists": PLAYLIST,
    "drumkits": KIT,
    "audio": AUDIO,
    "midi": MIDI,
}


def _saved_config(settings: Settings) -> Fields:
    if not settings.config.is_file():
        return {"preferences_file": str(settings.config), "preferences_found": False}
    osc_config = read_xml(settings.config, "hydrogen_preferences").find(
        ".//{*}osc_configuration"
    )
    return {
        "preferences_file": str(settings.config),
        "preferences_found": True,
        "saved_osc_enabled": osc_config.findtext("{*}oscEnabled")
        if osc_config is not None
        else None,
        "saved_osc_feedback": osc_config.findtext("{*}oscFeedbackEnabled")
        if osc_config is not None
        else None,
        "saved_osc_port": osc_config.findtext("{*}oscServerPort")
        if osc_config is not None
        else None,
    }


def _kit_manifest(settings: Settings, ref: FileRef) -> Path:
    manifest = input_file(settings, ref, (".xml",))
    if manifest.name.lower() != "drumkit.xml":
        raise ValueError("Select a drumkit.xml manifest from hydrogen_list.")
    return manifest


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
        version="0.2.0",
        instructions=(
            "Use hydrogen_list for local assets and hydrogen_controls for live action names. "
            "Hydrogen OSC calls report UDP delivery. hydrogen_status shows observed mixer feedback. "
            "Use hydrogen_save_as when you need a verified snapshot of the current song, and "
            "hydrogen_edit_song to compose or change files while preserving the original."
        ),
        lifespan=lifespan,
        strict_input_validation=True,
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
        return {
            "application_available": shutil.which(settings.app) is not None,
            "cli_available": shutil.which(settings.cli) is not None,
            "windows_desktop_controls": sys.platform == "win32",
            "roots": {key: str(path) for key, path in settings.roots.items()},
            "osc": live.observe(),
            **_saved_config(settings),
        }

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
        song: FileRef | None = None, playlist: FileRef | None = None
    ) -> Fields:
        """Open a new desktop Hydrogen process with an optional song or script-free playlist. Configure OSC in Hydrogen preferences to enable live control."""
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
        return {
            "launcher_pid": native.launch(settings, song_path, playlist_path),
            "requested_osc_port": settings.port,
        }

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
    def hydrogen_edit_song(source: FileRef, output: Output, edit: SongEdits) -> Fields:
        """Create a new song from a template. Edit sequencer, mixer, instruments, sample layers, playback track or velocity automation. Select reset_patterns to start with an empty sequence."""
        original = input_file(settings, source, SONG)
        song = read_xml(original, "song")
        destination = project_output(settings, output, SONG)
        preserve_assets(song, original, destination)
        edit_song(
            song,
            edit,
            lambda ref: relative_asset(input_file(settings, ref, AUDIO), destination),
        )
        write_xml(destination, song)
        return {
            "path": str(destination),
            "name": song.findtext("{*}name"),
            "pattern_count": len(song.findall("{*}patternList/{*}pattern")),
        }

    @mcp.tool(annotations=READ_ONLY)
    def hydrogen_read_instrument(source: FileRef, instrument: InstrumentId) -> Fields:
        """Read a saved instrument's parameters, components, sample layers and region settings."""
        song = read_xml(input_file(settings, source, SONG), "song")
        return instrument_details(song, instrument)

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
        """Export an arranged song as Standard MIDI File type 1, with tempo, instrument MIDI mappings and note events."""
        song = read_xml(input_file(settings, source, SONG), "song")
        destination = project_output(settings, output, MIDI)
        payload, event_count = export_midi(song)
        write_bytes(destination, payload)
        return {
            "path": str(destination),
            "bytes": len(payload),
            "note_events": event_count,
        }

    return mcp


mcp = create_server(Settings.from_env())


def main() -> None:
    """Launch the local MCP stdio transport."""
    mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
