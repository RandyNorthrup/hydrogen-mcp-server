import asyncio
import os
import socket
import struct
import sys
import tarfile
from io import BytesIO
from pathlib import Path

import pytest
from defusedxml.common import DTDForbidden
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError

from hydrogen_mcp.files import (
    SONG,
    FileRef,
    Settings,
    input_file,
    project_output,
    read_xml,
)
from hydrogen_mcp.native import unpack_kit
from hydrogen_mcp.osc import LiveOsc


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    user = tmp_path / "user"
    user.mkdir()
    return Settings(
        roots={
            "projects": tmp_path / "projects",
            "user": user,
            "factory": tmp_path / "factory",
        },
        config=tmp_path / "hydrogen.conf",
        app="absent-hydrogen",
        cli="absent-h2cli",
        port=61247,
    )


def test_paths_and_xml_security(settings: Settings) -> None:
    original = settings.roots["user"] / "original.h2song"
    original.write_text(
        '<!DOCTYPE song [<!ENTITY unexpected "bad">]><song>&unexpected;</song>',
        encoding="utf-8",
    )
    with pytest.raises(DTDForbidden):
        read_xml(original, "song")
    with pytest.raises(ValueError, match="relative path"):
        project_output(settings, "../original.h2song", SONG)
    with pytest.raises(ValueError, match="relative path"):
        input_file(settings, FileRef(scope="user", path="C:/original.h2song"), SONG)
    with pytest.raises(ValueError, match="relative path"):
        input_file(settings, FileRef(scope="user", path="nul.h2song"), SONG)


def test_osc_datagram_and_feedback() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        peer.settimeout(2)
        live = LiveOsc(peer.getsockname()[1])
        try:
            assert live.send("BPM", [123.5])["delivery"] == "sent_unconfirmed"
            request, source = peer.recvfrom(1024)
            assert request == b"/Hydrogen/BPM\0\0\0,f\0\0" + struct.pack(">f", 123.5)
            peer.sendto(
                b"/Hydrogen/MASTER_VOLUME_ABSOLUTE\0\0\0\0,f\0\0"
                + struct.pack(">f", 0.625),
                source,
            )
            result = live.observe()
            assert result["observed"] == {"MASTER_VOLUME_ABSOLUTE": 0.625}
            assert result["last_feedback_received_at"]
        finally:
            live.close()


def test_drumkit_archive_rejects_escape(tmp_path: Path) -> None:
    target = tmp_path / "kit.h2drumkit"
    staging = tmp_path / "staging"
    staging.mkdir()
    with tarfile.open(target, "w:gz") as archive:
        entry = tarfile.TarInfo("../escape.wav")
        entry.size = 3
        archive.addfile(entry, BytesIO(b"abc"))
    with pytest.raises(ValueError, match="relative path"):
        unpack_kit(target, staging)
    assert not (tmp_path / "escape.wav").exists()


def test_stdio_compose_read_validate_and_preserve(settings: Settings) -> None:
    source = settings.roots["user"] / "source.h2song"
    original = b"<song><name>Template</name><bpm>120</bpm><instrumentList><instrument><id>7</id><name>Kick</name></instrument></instrumentList><patternList/><untouched>kept</untouched><patternSequence/></song>"
    source.write_bytes(original)
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "hydrogen_mcp.server"],
        env={
            **os.environ,
            "HYDROGEN_PROJECT_DIR": str(settings.roots["projects"]),
            "HYDROGEN_USER_DATA": str(settings.roots["user"]),
            "HYDROGEN_SYSTEM_DATA": str(settings.roots["factory"]),
            "HYDROGEN_OSC_PORT": str(settings.port),
            "HYDROGEN_CONFIG": str(settings.config),
        },
    )

    async def user_flow() -> None:
        async with Client(transport) as client:
            discovered = {tool.name for tool in await client.list_tools()}
            assert {
                "hydrogen_live",
                "hydrogen_render",
                "hydrogen_edit_song",
                "hydrogen_save_as",
            } <= discovered
            assert len(discovered) >= 20
            assert await client.list_resources()
            catalog = (await client.call_tool("hydrogen_controls")).structured_content
            assert catalog
            actions = {entry["action"]: entry["tool"] for entry in catalog["result"]}
            assert len(actions) == 67
            assert actions["SAVE_SONG_AS"] == "hydrogen_save_as"
            assert set(actions.values()) <= discovered
            template = {"scope": "user", "path": "source.h2song"}
            changes = {
                "name": "New Groove",
                "bpm": 106,
                "reset_patterns": True,
                "patterns": [
                    {"name": "Beat", "notes": [{"instrument": 7, "position": 48}]}
                ],
                "arrangement": [["Beat"], [], ["Beat"]],
                "tempo_markers": [{"column": 2, "bpm": 112}],
            }
            request = {"source": template, "output": "A/groove.h2song", "edit": changes}
            created = await client.call_tool("hydrogen_edit_song", request)
            assert created.structured_content
            assert created.structured_content["pattern_count"] == 1
            groove = {"path": "A/groove.h2song"}
            result = (
                await client.call_tool(
                    "hydrogen_read_song", {"source": groove, "pattern": "Beat"}
                )
            ).structured_content
            assert result
            assert result["arrangement"] == [["Beat"], [], ["Beat"]]
            assert result["tempo_markers"] == [{"BAR": "2", "BPM": "112.0"}]
            assert result["selected_pattern"]["notes"][0]["position"] == "48"
            await client.call_tool(
                "hydrogen_export_midi", {"source": groove, "output": "groove.mid"}
            )
            midi = (settings.roots["projects"] / "groove.mid").read_bytes()
            assert midi[:14] == b"MThd\x00\x00\x00\x06\x00\x01\x00\x02\x00\x30"
            assert b"\x30\x99\x24\x66\x0c\x89\x24\x00" in midi
            with pytest.raises(ToolError, match="Destination exists"):
                await client.call_tool("hydrogen_edit_song", request)
            with pytest.raises(ToolError, match="outside pattern"):
                await client.call_tool(
                    "hydrogen_write_pattern",
                    {
                        "output": "bad.h2pattern",
                        "drumkit": "Kit",
                        "pattern": {
                            "name": "Bad",
                            "size": 48,
                            "notes": [{"instrument": 7, "position": 48}],
                        },
                    },
                )
            await client.call_tool(
                "hydrogen_write_pattern",
                {
                    "output": "beat.h2pattern",
                    "drumkit": "Kit",
                    "pattern": {
                        "name": "Beat",
                        "notes": [{"instrument": 7, "position": 48}],
                    },
                },
            )
            pattern = (
                await client.call_tool(
                    "hydrogen_read_pattern", {"source": {"path": "beat.h2pattern"}}
                )
            ).structured_content
            assert pattern
            assert pattern["note_count"] == 1
            assert pattern["drumkit"] == "Kit"
            await client.call_tool(
                "hydrogen_write_playlist",
                {"output": "set.h2playlist", "name": "Set", "songs": [groove]},
            )
            playlist = (
                await client.call_tool(
                    "hydrogen_read_playlist", {"source": {"path": "set.h2playlist"}}
                )
            ).structured_content
            assert playlist
            assert playlist["songs"][0]["scriptEnabled"] == "false"
            with pytest.raises(ToolError, match="numeric values"):
                await client.call_tool("hydrogen_live", {"action": "BPM", "values": []})

    asyncio.run(user_flow())
    assert source.read_bytes() == original
    assert (
        read_xml(settings.roots["projects"] / "A" / "groove.h2song", "song").findtext(
            "untouched"
        )
        == "kept"
    )
    assert not (settings.roots["projects"] / "bad.h2pattern").exists()
