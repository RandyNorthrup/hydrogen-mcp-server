"""Hydrogen CLI jobs and drumkit archive handling."""

import os
import re
import shutil

# Launches configured Hydrogen executables directly with fixed options.
import subprocess  # nosec B404
import tarfile
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from threading import BoundedSemaphore

# Construction only. read_xml handles input with DefusedXMLParser.
from xml.etree.ElementTree import Element  # nosec B405

from .files import Settings, path_parts, publish, read_xml, write_xml
from .project import isolate_instrument, preserve_assets

CLI_TIMEOUT = 120
PROBE_TIMEOUT = 30
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 10_000
_JOBS = BoundedSemaphore(2)
AUDIO_SIGNATURES = {
    ".wav": (b"RIFF", b"RF64"),
    ".flac": (b"fLaC",),
    ".ogg": (b"OggS",),
    ".aiff": (b"FORM",),
    ".aif": (b"FORM",),
    ".au": (b".snd",),
    ".caf": (b"caff",),
    ".w64": (b"riff",),
    ".opus": (b"OggS",),
    ".voc": (b"Crea",),
    ".mp3": (b"ID3",),
}
MAX_STEMS = 128
DUPLICATE_MEMBER = "Drumkit archive contains two entries for the same path."


@dataclass(frozen=True)
class RenderOptions:
    rate: int
    bits: int
    compression: float = 0
    interpolation: int = 0


def _run_cli(settings: Settings, work: Path, args: list[str]) -> None:
    executable = shutil.which(settings.cli)
    if executable is None:
        raise FileNotFoundError(
            f"Hydrogen CLI not found: {settings.cli}. Set HYDROGEN_CLI."
        )
    if os.name == "nt" and Path(executable).suffix.lower() != ".exe":
        raise ValueError("HYDROGEN_CLI must point to a Hydrogen executable.")
    log = work / "hydrogen.log"
    command = [
        executable,
        "--driver",
        "Auto",
        "--osc-port",
        "0",
        "--config",
        str(work / "hydrogen.conf"),
        "--log-file",
        str(log),
    ]
    if settings.roots["factory"].is_dir():
        command.extend(("--data", str(settings.roots["factory"])))
    if settings.roots["user"].is_dir():
        command.extend(("--user-data", str(settings.roots["user"])))
    # The configured Hydrogen executable and fixed CLI flags run directly without a shell.
    with _JOBS, (work / "process.log").open("w+b") as output:
        result = subprocess.run(  # noqa: S603  # nosec B603
            [*command, *args],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=CLI_TIMEOUT,
            check=False,
        )
        if result.returncode != 0:
            output.seek(max(0, output.tell() - 2048))
            reason = output.read().decode(errors="replace").strip()
            if not reason and log.is_file():
                with log.open("rb") as stream:
                    stream.seek(max(0, log.stat().st_size - 2048))
                    reason = stream.read().decode(errors="replace").strip()
            raise ValueError(f"h2cli exited with status {result.returncode}. {reason}")


def _render_to(
    settings: Settings, work: Path, song: Path, audio: Path, options: RenderOptions
) -> int:
    _run_cli(
        settings,
        work,
        [
            "--song",
            str(song),
            "--outfile",
            str(audio),
            "--rate",
            str(options.rate),
            "--bits",
            str(options.bits),
            "--compression-level",
            str(options.compression),
            "--interpolation",
            str(options.interpolation),
        ],
    )
    if not audio.is_file():
        raise ValueError(
            "Hydrogen did not create audio. Check the song, samples and selected format."
        )
    with audio.open("rb") as stream:
        header = stream.read(4)
    size = audio.stat().st_size
    suffix = audio.suffix.lower()
    valid = header.startswith(AUDIO_SIGNATURES[suffix]) or (
        suffix == ".mp3"
        and len(header) >= 2
        and header[0] == 255
        and header[1] & 224 == 224
    )
    if not valid or size < 64:
        raise ValueError(
            "Hydrogen produced invalid or empty audio for the selected format."
        )
    return size


def render(
    settings: Settings, song: Path, destination: Path, options: RenderOptions
) -> int:
    root = read_xml(song, "song")
    if root.find("{*}instrumentList") is None or root.find("{*}patternList") is None:
        raise ValueError("Song requires instrument and pattern lists before rendering.")
    with tempfile.TemporaryDirectory(
        prefix=".hydrogen-mcp-", dir=destination.parent
    ) as temporary:
        work = Path(temporary)
        staged = work / destination.name
        if destination.suffix.lower() == ".aif":
            staged = staged.with_suffix(".aiff")
        size = _render_to(settings, work, song, staged, options)
        publish(staged, destination)
    return size


def render_stems(
    settings: Settings,
    song: Path,
    destination: Path,
    ids: list[int] | None,
    options: RenderOptions,
) -> list[dict[str, object]]:
    source = read_xml(song, "song")
    instruments = {
        int(item.findtext("{*}id", "-1")): item.findtext("{*}name", "Instrument")
        for item in source.findall("{*}instrumentList/{*}instrument")
    }
    selected = list(instruments) if ids is None else list(dict.fromkeys(ids))
    if not selected or len(selected) > MAX_STEMS:
        raise ValueError(
            f"Choose between 1 and {MAX_STEMS} instruments per stem export."
        )
    if missing := set(selected) - instruments.keys():
        raise ValueError(f"Unknown instrument IDs: {sorted(missing)}.")
    with tempfile.TemporaryDirectory(
        prefix=".hydrogen-stems-", dir=destination.parent
    ) as temporary:
        work = Path(temporary)
        audio_dir = work / "audio"
        audio_dir.mkdir()
        stems = []
        for instrument_id in selected:
            isolated = deepcopy(source)
            isolate_instrument(isolated, instrument_id)
            track = work / f"track-{instrument_id}.h2song"
            preserve_assets(isolated, song, track)
            write_xml(track, isolated)
            name = (
                re.sub(r"[^\w -]", "_", instruments[instrument_id]).strip()[:64]
                or "Instrument"
            )
            filename = f"{instrument_id:03d}-{name}.wav"
            size = _render_to(settings, work, track, audio_dir / filename, options)
            stems.append(
                {"instrument": instrument_id, "filename": filename, "bytes": size}
            )
        if destination.exists(follow_symlinks=False):
            raise FileExistsError(
                "Stem destination exists. Choose a new project folder."
            )
        audio_dir.rename(destination)
    return stems


def _asset_parts(name: str) -> list[str]:
    """Split a sample path stored in a drumkit. Hydrogen accepts a leading ./ there."""
    cleaned = name.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return path_parts(cleaned)


def unpack_kit(source: Path, staging: Path) -> Path:
    """Open a Hydrogen tar archive with file count, size and path checks."""
    if source.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("Drumkit archive exceeds 512 MiB.")
    tally = 0
    seen: set[str] = set()
    with tarfile.open(source, "r|*") as archive:
        for index, member in enumerate(archive, start=1):
            name = member.name.removeprefix("./").rstrip("/")
            if not name and member.isdir():
                continue
            parts = path_parts(name)
            key = "/".join(parts)
            if key in seen or index > MAX_ARCHIVE_MEMBERS:
                raise ValueError(
                    "Drumkit archive contains duplicate paths or too many entries."
                )
            seen.add(key)
            target = staging.joinpath(*parts)
            if member.isdir():
                try:
                    target.mkdir(parents=True, exist_ok=True)
                except FileExistsError:
                    raise ValueError(DUPLICATE_MEMBER) from None
                continue
            if not member.isreg() or member.issparse():
                raise ValueError(
                    "Drumkit archives may contain regular files and directories only."
                )
            tally += member.size
            if not 0 <= member.size <= tally <= MAX_ARCHIVE_BYTES:
                raise ValueError("Expanded drumkit exceeds 512 MiB.")
            content = archive.extractfile(member)
            if content is None:
                raise ValueError("Could not read drumkit archive member.")
            # Exclusive creation also catches names that differ only by case
            # where this file system treats them as one file.
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                output = target.open("xb")
            except FileExistsError:
                raise ValueError(DUPLICATE_MEMBER) from None
            with content, output:
                shutil.copyfileobj(content, output)
    manifests = list(staging.rglob("drumkit.xml"))
    if len(manifests) != 1:
        raise ValueError("Expected exactly one drumkit.xml in the archive.")
    manifest = manifests[0]
    drumkit = read_xml(manifest, "drumkit_info")
    for filename in drumkit.findall(".//{*}filename"):
        if filename.text:
            _asset_parts(filename.text)
    return manifest


def validate_kit(settings: Settings, source: Path, legacy: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="hydrogen-validate-") as temporary:
        work = Path(temporary)
        if source.suffix.lower() == ".h2drumkit":
            archive = work / "kit"
            archive.mkdir()
            source = unpack_kit(source, archive)
        read_xml(source, "drumkit_info")
        _run_cli(
            settings, work, ["--legacy-check" if legacy else "--check", str(source)]
        )


def export_kit(settings: Settings, manifest: Path, destination: Path) -> int:
    drumkit = read_xml(manifest, "drumkit_info")
    name = drumkit.findtext("{*}name") or manifest.parent.name
    if len(path_parts(name)) != 1:
        raise ValueError("Drumkit name must be suitable for one archive folder.")
    root = manifest.parent.resolve(strict=True)
    files = {"drumkit.xml": manifest}
    candidates = drumkit.findall(".//{*}filename") + drumkit.findall("{*}image")
    for candidate in candidates:
        if not candidate.text:
            continue
        parts = _asset_parts(candidate.text)
        path = root.joinpath(*parts).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Drumkit asset must resolve to a file in its kit folder.")
        files["/".join(parts)] = path
    if (
        len(files) > MAX_ARCHIVE_MEMBERS
        or sum(path.stat().st_size for path in files.values()) > MAX_ARCHIVE_BYTES
    ):
        raise ValueError("Drumkit exceeds the archive limits.")
    validate_kit(settings, manifest, legacy=True)
    with tempfile.TemporaryDirectory(
        prefix=".hydrogen-kit-", dir=destination.parent
    ) as temporary:
        staged = Path(temporary) / destination.name
        with tarfile.open(staged, "w:gz") as archive:
            for relative, path in files.items():
                archive.add(path, arcname=f"{name}/{relative}", recursive=False)
        size = staged.stat().st_size
        publish(staged, destination)
    return size


def create_kit(
    settings: Settings,
    manifest: Element,
    samples: dict[str, Path],
    root: Path,
    folder: str,
) -> Path:
    """Build a drumkit folder from a draft manifest. Hydrogen writes the final manifest."""
    if (
        len(samples) > MAX_ARCHIVE_MEMBERS
        or sum(path.stat().st_size for path in samples.values()) > MAX_ARCHIVE_BYTES
    ):
        raise ValueError("Drumkit exceeds the archive limits.")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".hydrogen-kit-", dir=root) as temporary:
        draft = Path(temporary) / "draft"
        draft.mkdir()
        for name, source in samples.items():
            (part,) = path_parts(name)
            shutil.copyfile(source, draft / part)
        write_xml(draft / "drumkit.xml", manifest)
        return import_kit(settings, draft / "drumkit.xml", root, folder, upgrade=True)


def import_kit(
    settings: Settings,
    source: Path,
    root: Path,
    folder: str | None,
    *,
    upgrade: bool = False,
) -> Path:
    if source.suffix.lower() != ".h2drumkit" and not upgrade:
        raise ValueError("Import requires a .h2drumkit archive.")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".hydrogen-mcp-", dir=root) as temporary:
        work = Path(temporary)
        manifest = source
        if source.suffix.lower() == ".h2drumkit":
            archive = work / "kit"
            archive.mkdir()
            manifest = unpack_kit(source, archive)
        kit = read_xml(manifest, "drumkit_info")
        name = (
            folder
            if folder is not None
            else (kit.findtext("{*}name") or source.stem).strip()
        )
        parts = path_parts(name)
        if len(parts) != 1:
            raise ValueError("The drumkit destination must be a single folder name.")
        destination = root / parts[0]
        if destination.exists(follow_symlinks=False):
            raise FileExistsError("A drumkit destination already exists.")
        staged = manifest.parent
        if upgrade:
            staged = work / "upgraded"
            _run_cli(
                settings, work, ["--upgrade", str(manifest), "--target", str(staged)]
            )
            _run_cli(settings, work, ["--check", str(staged / "drumkit.xml")])
        else:
            _run_cli(settings, work, ["--legacy-check", str(manifest)])
        staged.rename(destination)
        return destination


def application(settings: Settings) -> str:
    """Locate the configured Hydrogen desktop application."""
    executable = shutil.which(settings.app)
    if executable is None:
        raise FileNotFoundError(
            f"Hydrogen application not found: {settings.app}. Set HYDROGEN_APP."
        )
    if os.name == "nt" and Path(executable).suffix.lower() != ".exe":
        raise ValueError("HYDROGEN_APP must point to a Hydrogen executable.")
    return executable


@cache
def osc_support(app: str) -> bool | None:
    """Ask a Hydrogen application whether it was built with OSC. None means unknown.

    Hydrogen knows the --osc-port option only when OSC is compiled in, and it exits
    with status 1 for an unknown option. The official macOS app is built without OSC.
    """
    executable = shutil.which(app)
    if executable is None:
        return None

    def status(*options: str) -> int | None:
        try:
            # The configured Hydrogen executable runs directly with fixed options.
            return subprocess.run(  # noqa: S603  # nosec B603
                [executable, *options, "--version"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={**os.environ, "QT_COMMAND_LINE_PARSER_NO_GUI_MESSAGE_BOXES": "1"},
                timeout=PROBE_TIMEOUT,
                check=False,
            ).returncode
        except (OSError, subprocess.TimeoutExpired):
            return None

    if status() != 0:
        return None
    return status("--osc-port", "9000") == 0


def launch(
    settings: Settings, song: Path | None, playlist: Path | None, config: Path
) -> int:
    """Start the desktop application. The OSC port comes from the preferences file."""
    command = [
        application(settings),
        "--config",
        str(config),
    ]
    if settings.roots["factory"].is_dir():
        command.extend(("--data", str(settings.roots["factory"])))
    if settings.roots["user"].is_dir():
        command.extend(("--user-data", str(settings.roots["user"])))
    if song is not None:
        command.extend(("--song", str(song)))
    if playlist is not None:
        command.extend(("--playlist", str(playlist)))
    # The user invokes this tool to open the configured interactive application.
    process = subprocess.Popen(  # noqa: S603  # nosec B603
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return process.pid
