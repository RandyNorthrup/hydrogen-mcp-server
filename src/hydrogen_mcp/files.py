"""Hydrogen file locations and atomic project output."""

import os
import re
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
        profile = Path.home() / ".hydrogen"
        windows = os.name == "nt"
        install = Path(
            os.getenv(
                "HYDROGEN_INSTALL_DIR",
                os.getenv("PROGRAMFILES", "C:/Program Files") + "/Hydrogen",
            )
        )
        source_root = Path(__file__).resolve().parents[2]
        default_projects = (
            source_root / "projects"
            if (source_root / "pyproject.toml").is_file()
            else Path.home() / "Hydrogen Projects"
        )
        roots: dict[Scope, Path] = {
            "projects": Path(
                os.getenv("HYDROGEN_PROJECT_DIR", str(default_projects))
            ).expanduser(),
            "user": Path(
                os.getenv("HYDROGEN_USER_DATA", str(profile / "data"))
            ).expanduser(),
            "factory": Path(
                os.getenv(
                    "HYDROGEN_SYSTEM_DATA",
                    str(install / "data") if windows else "/usr/share/hydrogen/data",
                )
            ).expanduser(),
        }
        port = int(os.getenv("HYDROGEN_OSC_PORT", "9000"))
        if not 1 <= port <= 65_535:
            raise ValueError("HYDROGEN_OSC_PORT must be between 1 and 65535.")
        return cls(
            roots={key: path.resolve() for key, path in roots.items()},
            config=Path(os.getenv("HYDROGEN_CONFIG", str(profile / "hydrogen.conf")))
            .expanduser()
            .resolve(),
            app=os.getenv(
                "HYDROGEN_APP", str(install / "hydrogen.exe") if windows else "hydrogen"
            ),
            cli=os.getenv(
                "HYDROGEN_CLI", str(install / "h2cli.exe") if windows else "h2cli"
            ),
            port=port,
        )


def path_parts(name: str) -> list[str]:
    """Validate relative paths against both Windows and POSIX path syntax."""
    parts = re.split(r"[/\\]", name)
    if any(
        part in {"", ".", ".."}
        or INVALID_SEGMENT.search(part)
        or WINDOWS_DEVICE.match(part)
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


def input_file(settings: Settings, ref: FileRef, extensions: tuple[str, ...]) -> Path:
    root = settings.roots[ref.scope].resolve(strict=True)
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
    root = settings.roots["projects"]
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve(strict=True)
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
    root = settings.roots[scope]
    if scope == "projects":
        root.mkdir(parents=True, exist_ok=True)
    root = root.resolve(strict=True)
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


def write_bytes(destination: Path, payload: bytes) -> None:
    with tempfile.TemporaryDirectory(
        prefix=".hydrogen-mcp-", dir=destination.parent
    ) as temporary:
        staged = Path(temporary) / destination.name
        staged.write_bytes(payload)
        destination.hardlink_to(staged)
