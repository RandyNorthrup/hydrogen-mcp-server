"""Hydrogen file locations and atomic project output."""

import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

# Construction and serialization only. DefusedXMLParser handles input.
from xml.etree.ElementTree import Element, TreeBuilder, tostring  # nosec B405

from defusedxml.ElementTree import DefusedXMLParser
from pydantic import BaseModel, ConfigDict, Field

Scope = Literal["projects", "user", "factory"]
MAX_XML_BYTES = 16 * 1024 * 1024
SONG = (".h2song",)
PATTERN = (".h2pattern",)
PLAYLIST = (".h2playlist",)
KIT = (".xml", ".h2drumkit")
RENDER_AUDIO = (
    ".wav",
    ".aif",
    ".aiff",
    ".flac",
    ".ogg",
    ".opus",
    ".au",
    ".caf",
    ".w64",
    ".voc",
    ".mp3",
)
AUDIO = (*RENDER_AUDIO, ".aifc")
MIDI = (".mid", ".midi")
MAX_SCAN_ENTRIES = 15_000
INVALID_SEGMENT = re.compile(r'[<>:"|?*\x00-\x1f]|[ .]$')
WINDOWS_DEVICE = re.compile(
    r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I
)
ROOT_VARIABLES: dict[Scope, str] = {
    "projects": "HYDROGEN_PROJECT_DIR",
    "user": "HYDROGEN_USER_DATA",
    "factory": "HYDROGEN_SYSTEM_DATA",
}
MAC_BUNDLE = "/Applications/Hydrogen.app"


class FileRef(BaseModel):
    """Path relative to a configured library root."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=1000)
    scope: Scope = "projects"


@dataclass(frozen=True)
class Settings:
    roots: dict[Scope, Path]
    config: Path
    app: str
    cli: str
    port: int

    @classmethod
    def from_env(cls) -> Self:
        home = Path.home()
        profile = home / ".hydrogen"
        app: Path | str = "hydrogen"
        cli: Path | str = "h2cli"
        factory: Path | str = "/usr/share/hydrogen/data"
        if os.name == "nt":
            install = Path(
                os.getenv(
                    "HYDROGEN_INSTALL_DIR",
                    os.getenv("PROGRAMFILES", "C:/Program Files") + "/Hydrogen",
                )
            )
            app, cli, factory = (
                install / "hydrogen.exe",
                install / "h2cli.exe",
                install / "data",
            )
        elif sys.platform == "darwin":
            # Locations used by Hydrogen's macOS application bundle.
            profile = home / "Library" / "Application Support" / "Hydrogen"
            bundle = Path(os.getenv("HYDROGEN_INSTALL_DIR", MAC_BUNDLE)) / "Contents"
            factory = bundle / "Resources" / "data"
            if (bundle / "MacOS" / "hydrogen").is_file():
                app = bundle / "MacOS" / "hydrogen"
            if (bundle / "MacOS" / "h2cli").is_file():
                cli = bundle / "MacOS" / "h2cli"
        elif os.getenv("HYDROGEN_INSTALL_DIR"):
            # An extracted AppImage, or a prefix such as /usr/local.
            prefix = Path(os.environ["HYDROGEN_INSTALL_DIR"]).expanduser()
            usr = prefix / "usr" if (prefix / "usr" / "bin").is_dir() else prefix
            # AppRun prepares the bundled Qt libraries before it starts the application.
            start = prefix / "AppRun"
            app = start if start.is_file() else usr / "bin" / "hydrogen"
            cli, factory = usr / "bin" / "h2cli", usr / "share" / "hydrogen" / "data"
        source_root = Path(__file__).resolve().parents[2]
        default_projects = (
            source_root / "projects"
            if (source_root / "pyproject.toml").is_file()
            else home / "Hydrogen Projects"
        )
        roots: dict[Scope, Path] = {
            "projects": Path(
                os.getenv("HYDROGEN_PROJECT_DIR", str(default_projects))
            ).expanduser(),
            "user": Path(
                os.getenv("HYDROGEN_USER_DATA", str(profile / "data"))
            ).expanduser(),
            "factory": Path(
                os.getenv("HYDROGEN_SYSTEM_DATA", str(factory))
            ).expanduser(),
        }
        try:
            port = int(os.getenv("HYDROGEN_OSC_PORT", "9000"))
        except ValueError:
            port = 0
        if not 1 <= port <= 65_535:
            raise ValueError("HYDROGEN_OSC_PORT must be a number between 1 and 65535.")
        return cls(
            roots={key: path.resolve() for key, path in roots.items()},
            config=Path(os.getenv("HYDROGEN_CONFIG", str(profile / "hydrogen.conf")))
            .expanduser()
            .resolve(),
            app=os.getenv("HYDROGEN_APP", str(app)),
            cli=os.getenv("HYDROGEN_CLI", str(cli)),
            port=port,
        )


def path_parts(name: str) -> list[str]:
    """Validate relative paths against both Windows and POSIX path syntax."""
    parts = re.split(r"[/\\]", name)
    if any(
        part in {"", ".", ".."}
        or INVALID_SEGMENT.search(part)
        # Names such as con.wav are ordinary files everywhere except Windows.
        or (os.name == "nt" and WINDOWS_DEVICE.match(part))
        for part in parts
    ):
        raise ValueError(
            "Use a relative path inside the requested library or project folder."
        )
    return parts


def check_extension(path: Path, extensions: tuple[str, ...]) -> None:
    if path.suffix.lower() not in extensions:
        raise ValueError(f"Expected file extension: {', '.join(extensions)}.")


def _contained(root: Path, path: Path) -> Path:
    if not path.is_relative_to(root):
        raise ValueError("Path resolves outside its configured root.")
    return path


def library_root(settings: Settings, scope: Scope) -> Path:
    root = settings.roots[scope]
    if scope == "projects":
        root.mkdir(parents=True, exist_ok=True)
    try:
        return root.resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(
            f"The {scope} folder does not exist: {root}. Set {ROOT_VARIABLES[scope]}."
        ) from None


def input_file(settings: Settings, ref: FileRef, extensions: tuple[str, ...]) -> Path:
    root = library_root(settings, ref.scope)
    candidate = root.joinpath(*path_parts(ref.path))
    check_extension(candidate, extensions)
    resolved = _contained(root, candidate.resolve(strict=True))
    check_extension(resolved, extensions)
    if not resolved.is_file():
        raise ValueError("Expected a regular file.")
    return resolved


def project_output(settings: Settings, name: str, extensions: tuple[str, ...]) -> Path:
    check_extension(Path(path_parts(name)[-1]), extensions)
    return new_project_path(settings, name)


def new_project_path(settings: Settings, name: str) -> Path:
    parts = path_parts(name)
    root = library_root(settings, "projects")
    parent = root
    for part in parts[:-1]:
        parent = _contained(root, (parent / part).resolve())
        parent.mkdir(exist_ok=True)
    destination = parent / parts[-1]
    if destination.exists(follow_symlinks=False):
        raise FileExistsError("Destination exists. Choose a new project path.")
    return destination


def list_files(
    settings: Settings,
    scope: Scope,
    folder: str | None,
    extensions: tuple[str, ...],
    limit: int,
) -> dict[str, object]:
    root = library_root(settings, scope)
    start = (
        _contained(root, root.joinpath(*path_parts(folder)).resolve(strict=True))
        if folder
        else root
    )
    entries: list[str] = []
    scanned = 0
    for directory, subdirectories, files in start.walk():
        subdirectories[:] = sorted(
            name
            for name in subdirectories
            if not name.startswith(".") and not (directory / name).is_junction()
        )
        scanned += len(subdirectories) + len(files)
        if scanned > MAX_SCAN_ENTRIES:
            return {"entries": entries, "truncated": True}
        for name in sorted(files):
            path = directory / name
            if (
                name.startswith(".")
                or path.is_symlink()
                or path.suffix.lower() not in extensions
            ):
                continue
            if (
                extensions == KIT
                and path.suffix.lower() == ".xml"
                and name.lower() != "drumkit.xml"
            ):
                continue
            if len(entries) == limit:
                return {"entries": entries, "truncated": True}
            entries.append(path.relative_to(root).as_posix())
    return {"entries": entries, "truncated": False}


def read_xml(path: Path, expected_root: str) -> Element:
    with path.open("rb") as stream:
        xml = stream.read(MAX_XML_BYTES + 1)
    if len(xml) > MAX_XML_BYTES:
        raise ValueError("Hydrogen XML file exceeds the 16 MiB limit.")
    root = _parse_xml(xml)
    if root.tag.rsplit("}", maxsplit=1)[-1] != expected_root:
        raise ValueError(f"Expected Hydrogen <{expected_root}> XML.")
    return root


def _parse_xml(xml: bytes) -> Element:
    builder = TreeBuilder(insert_comments=True, insert_pis=True)
    parser = DefusedXMLParser(target=builder, forbid_dtd=True)
    parser.feed(xml)
    return parser.close()


def write_xml(destination: Path, document: Element) -> None:
    payload = tostring(document, encoding="UTF-8", xml_declaration=True)
    if len(payload) > MAX_XML_BYTES:
        raise ValueError("Output XML exceeds the 16 MiB limit.")
    _parse_xml(payload)
    write_bytes(destination, payload)


def publish(staged: Path, destination: Path) -> None:
    """Give a finished file its final name. An existing destination is never replaced.

    staged must sit on the same volume. Readers never see partly written content.
    Where a POSIX file system has no hard links, the name is claimed with an empty
    file for the instant before the finished file takes its place.
    """
    try:
        destination.hardlink_to(staged)
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # exFAT, FAT32 and some network shares have no hard links.
    if os.name == "nt":
        staged.rename(destination)  # Windows refuses to rename onto an existing file.
        return
    # A POSIX rename replaces silently. Claim the name first, then move the file onto it.
    # The claim is private to the owner. The finished file brings its own permissions.
    os.close(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        staged.replace(destination)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def replace_xml(root: Path, destination: Path, document: Element) -> None:
    """Write a file this server owns under root, replacing an earlier version in one step."""
    payload = tostring(document, encoding="UTF-8", xml_declaration=True)
    _parse_xml(payload)
    destination.parent.mkdir(parents=True, exist_ok=True)
    _contained(root, destination.parent.resolve(strict=True))
    with tempfile.TemporaryDirectory(
        prefix=".hydrogen-mcp-", dir=destination.parent
    ) as temporary:
        staged = Path(temporary) / destination.name
        staged.write_bytes(payload)
        staged.replace(destination)


def write_bytes(destination: Path, payload: bytes) -> None:
    with tempfile.TemporaryDirectory(
        prefix=".hydrogen-mcp-", dir=destination.parent
    ) as temporary:
        staged = Path(temporary) / destination.name
        staged.write_bytes(payload)
        publish(staged, destination)
