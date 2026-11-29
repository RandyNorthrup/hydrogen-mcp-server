import asyncio
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import wave
from array import array
from collections.abc import Awaitable, Callable
from importlib import metadata
from io import BytesIO
from pathlib import Path
from typing import Any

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
    replace_xml,
    write_bytes,
)
from hydrogen_mcp.native import osc_support, unpack_kit
from hydrogen_mcp.osc import LiveOsc
from hydrogen_mcp.project import kit_from_song
from hydrogen_mcp.server import create_server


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
    reserved = FileRef(scope="user", path="aux.h2song")
    if os.name == "nt":
        with pytest.raises(ValueError, match="relative path"):
            input_file(settings, reserved, SONG)
    else:
        (settings.roots["user"] / "aux.h2song").write_text("<song/>", encoding="utf-8")
        assert input_file(settings, reserved, SONG).name == "aux.h2song"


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


def kit_archive(target: Path, members: dict[str, bytes]) -> None:
    with tarfile.open(target, "w:gz") as archive:
        for name, payload in members.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(payload)
            archive.addfile(entry, BytesIO(payload))


def test_drumkit_archive_sample_names_and_duplicates(tmp_path: Path) -> None:
    manifest = (
        b"<drumkit_info><name>Kit</name><instrumentList><instrument><id>0</id>"
        b"<layer><filename>./kick.wav</filename></layer></instrument></instrumentList>"
        b"</drumkit_info>"
    )
    prefixed = tmp_path / "prefixed"
    prefixed.mkdir()
    kit_archive(
        tmp_path / "prefixed.h2drumkit",
        {"Kit/drumkit.xml": manifest, "Kit/kick.wav": b"RIFF"},
    )
    # Hydrogen loads a sample stored as ./kick.wav from the kit folder.
    found = unpack_kit(tmp_path / "prefixed.h2drumkit", prefixed)
    assert found == prefixed / "Kit" / "drumkit.xml"
    assert (prefixed / "Kit" / "kick.wav").read_bytes() == b"RIFF"
    escaping = tmp_path / "escaping"
    escaping.mkdir()
    kit_archive(
        tmp_path / "escaping.h2drumkit",
        {"Kit/drumkit.xml": manifest.replace(b"./kick.wav", b"./../kick.wav")},
    )
    with pytest.raises(ValueError, match="relative path"):
        unpack_kit(tmp_path / "escaping.h2drumkit", escaping)
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    kit_archive(
        tmp_path / "mixed.h2drumkit",
        {"Kit/drumkit.xml": manifest, "Kit/kick.wav": b"low", "Kit/Kick.wav": b"UP"},
    )
    (tmp_path / "Probe").touch()
    if (tmp_path / "probe").exists():  # Names that differ by case are one file here.
        with pytest.raises(ValueError, match="two entries for the same path"):
            unpack_kit(tmp_path / "mixed.h2drumkit", mixed)
    else:
        unpack_kit(tmp_path / "mixed.h2drumkit", mixed)
        assert (mixed / "Kit" / "Kick.wav").read_bytes() == b"UP"
        assert (mixed / "Kit" / "kick.wav").read_bytes() == b"low"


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
            assert len(discovered) == 31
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
            assert playlist["songs"][0]["scriptPath"] == ""
            assert Path(playlist["songs"][0]["path"]).name == "groove.h2song"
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


KIT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<drumkit_info xmlns="http://www.hydrogen-music.org/drumkit" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
 <name>Test Kit</name><author>Tester</author><info>Two voices</info><license>CC0</license>
 <componentList><drumkitComponent><id>0</id><name>Main</name><volume>1</volume></drumkitComponent></componentList>
 <instrumentList>
  <instrument><id>3</id><name>Low</name><volume>1</volume><pan_L>1</pan_L><pan_R>0.7</pan_R><midiOutNote>36</midiOutNote>
   <instrumentComponent><component_id>0</component_id><gain>1</gain>
    <layer><filename>low.wav</filename><min>0</min><max>1</max><gain>1</gain><pitch>0</pitch></layer>
   </instrumentComponent></instrument>
  <instrument><id>5</id><name>High</name><volume>0.8</volume><pan_L>0.7</pan_L><pan_R>1</pan_R><midiOutNote>38</midiOutNote>
   <instrumentComponent><component_id>0</component_id><gain>1</gain>
    <layer><filename>high.wav</filename><min>0</min><max>1</max><gain>1</gain><pitch>0</pitch></layer>
   </instrumentComponent></instrument>
 </instrumentList>
</drumkit_info>"""
TEST_KIT = {"scope": "user", "path": "drumkits/Test Kit/drumkit.xml"}
Content = dict[str, Any]


def add_kit(settings: Settings, folder: str = "Test Kit", xml: str = KIT_XML) -> Path:
    kit = settings.roots["user"] / "drumkits" / folder
    kit.mkdir(parents=True)
    (kit / "drumkit.xml").write_text(xml, encoding="utf-8")
    return kit


def read_xml_text(text: str, folder: Path) -> Any:
    path = folder / "document.xml"
    path.write_text(text, encoding="utf-8")
    return read_xml(path, "hydrogen_preferences")


def session(settings: Settings, flow: Callable[[Client[Any]], Awaitable[None]]) -> None:
    async def main() -> None:
        async with Client(create_server(settings)) as client:
            await flow(client)

    asyncio.run(main())


async def call(client: Client[Any], tool: str, **arguments: object) -> Content:
    content = (await client.call_tool(tool, arguments)).structured_content
    assert content is not None
    return content


def test_song_read_reports_saved_pan_pairs_and_mix_settings(settings: Settings) -> None:
    # Hydrogen 1.2.7 saves the 1.2.0 demo pans 0, -0.3 and 0.3 as these left/right pairs.
    (settings.roots["user"] / "saved.h2song").write_text(
        "<song><name>Saved</name><bpm>115</bpm><isMuted>true</isMuted>"
        "<humanize_time>0.14</humanize_time><swing_factor>0.5</swing_factor>"
        "<playbackTrackFilename>./loop.wav</playbackTrackFilename>"
        "<playbackTrackEnabled>true</playbackTrackEnabled>"
        "<playbackTrackVolume>0.9</playbackTrackVolume>"
        "<last_loaded_drumkit_name>GMRockKit</last_loaded_drumkit_name><instrumentList>"
        "<instrument><id>0</id><name>Kick</name><pan_L>1</pan_L><pan_R>1</pan_R></instrument>"
        "<instrument><id>1</id><name>Stick</name><pan_L>1</pan_L><pan_R>0.7</pan_R></instrument>"
        "<instrument><id>3</id><name>Clap</name><pan_L>0.7</pan_L><pan_R>1</pan_R></instrument>"
        "<instrument><id>4</id><name>Old</name><pan>-0.25</pan><pan_L>1</pan_L><pan_R>1</pan_R></instrument>"
        "</instrumentList><patternList/><patternSequence/><automationPaths>"
        '<path adjust="velocity"><point x="0" y="1"/><point x="2.5" y="0.5"/></path>'
        "</automationPaths></song>",
        encoding="utf-8",
    )
    saved = {"scope": "user", "path": "saved.h2song"}

    async def flow(client: Client[Any]) -> None:
        song = await call(client, "hydrogen_read_song", source=saved)
        assert [item["pan"] for item in song["instruments"]] == [
            "0",
            "-0.3",
            "0.3",
            "-0.25",
        ]
        assert song["isMuted"] == "true"
        assert song["humanize_time"] == "0.14"
        assert song["swing_factor"] == "0.5"
        assert song["drumkit"] == "GMRockKit"
        assert song["playback_track"] == {
            "sample": "./loop.wav",
            "enabled": "true",
            "volume": "0.9",
        }
        assert song["velocity_automation"] == [
            {"column": "0", "value": "1"},
            {"column": "2.5", "value": "0.5"},
        ]
        stick = await call(
            client, "hydrogen_read_instrument", source=saved, instrument=1
        )
        assert stick["pan"] == "-0.3"
        await call(
            client,
            "hydrogen_edit_song",
            source=saved,
            output="panned.h2song",
            edit={"instruments": [{"id": 1, "pan": 0.5}, {"id": 3, "pan": -1}]},
        )
        panned = await call(
            client, "hydrogen_read_song", source={"path": "panned.h2song"}
        )
        assert [item["pan"] for item in panned["instruments"]] == [
            "0",
            "0.5",
            "-1.0",
            "-0.25",
        ]

    session(settings, flow)
    written = read_xml(settings.roots["projects"] / "panned.h2song", "song")
    pairs = [
        (item.findtext("pan_L"), item.findtext("pan_R"))
        for item in written.findall("instrumentList/instrument")
    ]
    assert pairs == [("1", "1"), ("0.5", "1"), ("1", "0.0"), ("1", "1")]


def test_blank_song_drumkit_swap_and_pattern_changes(settings: Settings) -> None:
    kit = add_kit(settings)
    add_kit(
        settings,
        "Small Kit",
        KIT_XML.replace("Test Kit", "Small Kit").replace("<id>5</id>", "<id>6</id>"),
    )
    notes = [{"instrument": 3, "position": 0}, {"instrument": 5, "position": 96}]

    async def flow(client: Client[Any]) -> None:
        made = await call(
            client,
            "hydrogen_edit_song",
            output="new.h2song",
            edit={
                "name": "From nothing",
                "drumkit": TEST_KIT,
                "patterns": [
                    {"name": "A", "notes": notes},
                    {"name": "B", "notes": notes},
                ],
                "arrangement": [["A"], ["A", "B"], ["B"]],
                "virtual_patterns": [{"name": "A", "patterns": ["B"]}],
            },
        )
        assert made["instrument_count"] == 2
        assert made["pattern_count"] == 2
        new = {"path": "new.h2song"}
        song = await call(client, "hydrogen_read_song", source=new)
        assert song["drumkit"] == "Test Kit"
        assert song["drumkit_path"] == str(kit.resolve())
        assert [
            (item["id"], item["name"], item["pan"]) for item in song["instruments"]
        ] == [
            ("3", "Low", "-0.3"),
            ("5", "High", "0.3"),
        ]
        layer = await call(
            client, "hydrogen_read_instrument", source=TEST_KIT, instrument=5
        )
        assert layer["name"] == "High"
        assert layer["components"][0]["layers"][0]["filename"] == "high.wav"
        with pytest.raises(ToolError, match="Unknown pattern: Missing"):
            await call(
                client,
                "hydrogen_edit_song",
                source=new,
                output="bad.h2song",
                edit={"remove_patterns": ["Missing"]},
            )
        with pytest.raises(ToolError, match="outside pattern A"):
            await call(
                client,
                "hydrogen_edit_song",
                source=new,
                output="bad.h2song",
                edit={
                    "patterns": [
                        {"name": "A", "add_notes": [{"instrument": 3, "position": 192}]}
                    ]
                },
            )
        await call(
            client,
            "hydrogen_edit_song",
            source=new,
            output="trimmed.h2song",
            edit={
                "remove_patterns": ["B"],
                "patterns": [
                    {"name": "A", "add_notes": [{"instrument": 5, "position": 48}]}
                ],
            },
        )
        trimmed = await call(
            client, "hydrogen_read_song", source={"path": "trimmed.h2song"}, pattern="A"
        )
        assert [item["name"] for item in trimmed["patterns"]] == ["A"]
        assert trimmed["arrangement"] == [["A"], ["A"], []]
        assert trimmed["virtual_patterns"] == [{"name": "A", "patterns": []}]
        assert [
            (note["position"], note["instrument"])
            for note in trimmed["selected_pattern"]["notes"]
        ] == [("0", "3"), ("48", "5"), ("96", "5")]
        await call(
            client,
            "hydrogen_edit_song",
            source=new,
            output="swapped.h2song",
            edit={
                "drumkit": {"scope": "user", "path": "drumkits/Small Kit/drumkit.xml"}
            },
        )
        swapped = await call(
            client, "hydrogen_read_song", source={"path": "swapped.h2song"}, pattern="A"
        )
        assert [item["id"] for item in swapped["instruments"]] == ["3", "6"]
        assert [
            note["instrument"] for note in swapped["selected_pattern"]["notes"]
        ] == ["3"]

    session(settings, flow)
    assert not (settings.roots["projects"] / "bad.h2song").exists()
    text = (settings.roots["projects"] / "new.h2song").read_text(encoding="utf-8")
    # Hydrogen reads songs without namespaces. A prefixed tag would hide every instrument.
    assert "ns0" not in text
    assert "xmlns" not in text
    song = read_xml(settings.roots["projects"] / "new.h2song", "song")
    assert song.findtext("instrumentList/instrument/drumkitPath") == str(kit.resolve())
    assert song.findtext("instrumentList/instrument/drumkit") == "Test Kit"
    assert song.findtext("componentList/drumkitComponent/name") == "Main"
    assert song.findtext("last_loaded_drumkit") == str(kit.resolve())


def riff(
    tag: int, channels: int, rate: int, bits: int, data: bytes, claim: int | None = None
) -> bytes:
    frame = channels * bits // 8
    body = (
        b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, tag, channels, rate, rate * frame, frame, bits)
        + b"data"
        + struct.pack("<I", len(data) if claim is None else claim)
        + data
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def test_audio_details_report_length_format_and_peak(settings: Settings) -> None:
    projects = settings.roots["projects"]
    projects.mkdir()
    half_24 = (-4_194_304).to_bytes(3, "little", signed=True)
    (projects / "pcm16.wav").write_bytes(
        riff(1, 1, 48_000, 16, struct.pack("<4h", 0, 16_384, -8_192, 100))
    )
    (projects / "pcm24.wav").write_bytes(
        riff(1, 2, 44_100, 24, bytes(6) + half_24 + bytes(3))
    )
    (projects / "pcm8.wav").write_bytes(riff(1, 1, 8_000, 8, bytes([128, 64, 160])))
    (projects / "float.wav").write_bytes(
        riff(3, 2, 96_000, 32, struct.pack("<4f", 0.25, -0.75, 0.0, 0.5))
    )
    (projects / "silent.wav").write_bytes(riff(1, 2, 44_100, 16, bytes(400)))
    (projects / "short.wav").write_bytes(
        riff(1, 1, 44_100, 16, struct.pack("<2h", 1, -32_768), claim=4000)
    )
    # 44100 Hz as an 80-bit extended float, the constant found in CD-quality AIFF headers.
    common = struct.pack(">hIh", 2, 1000, 16) + bytes.fromhex("400eac44000000000000")
    (projects / "tone.aiff").write_bytes(
        b"FORM"
        + struct.pack(">I", 4 + 8 + len(common))
        + b"AIFFCOMM"
        + struct.pack(">I", len(common))
        + common
    )
    # Stream information of a 44.1 kHz, stereo, 16-bit FLAC file holding 202073 frames.
    info = bytes(10) + bytes.fromhex("0ac442f000031559") + bytes(16)
    (projects / "tone.flac").write_bytes(b"fLaC\x80\x00\x00\x22" + info)
    (projects / "other.ogg").write_bytes(b"OggS" + bytes(60))
    (projects / "words.wav").write_bytes(b"This file holds no audio at all.")
    # A format chunk that claims 4 GiB must not be read into memory.
    (projects / "greedy.wav").write_bytes(
        b"RIFF\xff\xff\xff\xffWAVEfmt \xff\xff\xff\xff" + bytes(8)
    )

    async def flow(client: Client[Any]) -> None:
        async def read(name: str) -> Content:
            return await call(client, "hydrogen_read_audio", source={"path": name})

        pcm16 = await read("pcm16.wav")
        assert (pcm16["channels"], pcm16["sample_rate"], pcm16["bit_depth"]) == (
            1,
            48_000,
            16,
        )
        assert pcm16["frames"] == 4
        assert pcm16["duration_seconds"] == pytest.approx(4 / 48_000, abs=1e-6)
        assert pcm16["peak"] == 0.5
        assert pcm16["peak_dbfs"] == -6.02
        assert pcm16["silent"] is False
        pcm24 = await read("pcm24.wav")
        assert (pcm24["channels"], pcm24["bit_depth"], pcm24["frames"]) == (2, 24, 2)
        assert pcm24["peak"] == 0.5
        assert (await read("pcm8.wav"))["peak"] == 0.5
        floating = await read("float.wav")
        assert (floating["encoding"], floating["frames"], floating["peak"]) == (
            "float",
            2,
            0.75,
        )
        silent = await read("silent.wav")
        assert (
            silent["frames"],
            silent["peak"],
            silent["peak_dbfs"],
            silent["silent"],
        ) == (
            100,
            0.0,
            None,
            True,
        )
        short = await read("short.wav")
        assert (short["frames"], short["peak"]) == (2, 1.0)
        aiff = await read("tone.aiff")
        assert (
            aiff["format"],
            aiff["channels"],
            aiff["sample_rate"],
            aiff["bit_depth"],
        ) == (
            "aiff",
            2,
            44_100,
            16,
        )
        assert (aiff["frames"], aiff["duration_seconds"], aiff["peak"]) == (
            1000,
            pytest.approx(1000 / 44_100, abs=1e-6),
            None,
        )
        flac = await read("tone.flac")
        assert (
            flac["format"],
            flac["channels"],
            flac["sample_rate"],
            flac["bit_depth"],
        ) == (
            "flac",
            2,
            44_100,
            16,
        )
        assert flac["frames"] == 202_073
        with pytest.raises(ToolError, match="neither Vorbis nor Opus"):
            await read("other.ogg")
        with pytest.raises(ToolError, match="Audio details are available for"):
            await read("words.wav")
        with pytest.raises(ToolError, match="no usable format and data chunks"):
            await read("greedy.wav")

    session(settings, flow)


def test_audio_details_cover_every_rendered_format(settings: Settings) -> None:
    """The fixtures are Hydrogen 1.2.7 renders of one song that plays an original 440 Hz tone."""
    fixtures = Path(__file__).parent / "fixtures" / "audio"
    projects = settings.roots["projects"]
    shutil.copytree(fixtures, projects)
    with wave.open(str(fixtures / "tone.wav")) as reference:
        frames = reference.getnframes()
        samples = array("h", reference.readframes(frames))
        if sys.byteorder == "big":
            samples.byteswap()
        assert (reference.getframerate(), reference.getnchannels()) == (8000, 2)
    peak = round(max(max(samples), -min(samples)) / 32_768, 6)
    assert (frames, peak) == (1224, 0.195282)
    expected = {
        "tone.wav": ("wav", "pcm", 8000, 16, frames, peak),
        "tone.w64": ("wave64", "pcm", 8000, 16, frames, peak),
        "tone.aiff": ("aiff", "pcm", 8000, 16, frames, peak),
        "tone.au": ("au", "pcm", 8000, 16, frames, peak),
        "tone.caf": ("caf", "pcm", 8000, 16, frames, peak),
        "tone.voc": ("voc", "pcm", 8000, 8, frames, None),
        "tone.flac": ("flac", "flac", 8000, 16, frames, None),
        "tone.ogg": ("ogg", "vorbis", 8000, None, frames, None),
        "tone.mp3": ("mp3", "mp3", 8000, None, frames, None),
        # Opus always plays at 48 kHz. A 48 kHz WAV render of the song has 11464 frames.
        "tone.opus": ("ogg", "opus", 48_000, None, 11_464, None),
    }
    assert {path.name for path in fixtures.iterdir()} == set(expected)
    mp3 = (fixtures / "tone.mp3").read_bytes()
    assert mp3[:2] == b"\xff\xe3"  # MPEG 2.5 Layer III without a checksum.
    # The same file with a checksum: two extra bytes sit between header and side data.
    (projects / "checksum.mp3").write_bytes(b"\xff\xe2" + mp3[2:4] + bytes(2) + mp3[4:])
    # The same audio without the first frame, which holds the length header. At
    # 32 kbit/s and 8 kHz a frame is 72 * 32000 / 8000 = 288 bytes long.
    assert mp3[288:290] == bytes([0xFF, 0xE3])
    # The length header of the fixture counts five audio frames after it.
    assert (mp3[21:25], int.from_bytes(mp3[29:33], "big")) == (b"Xing", 5)
    (projects / "headerless.mp3").write_bytes(mp3[288:])

    async def flow(client: Client[Any]) -> None:
        for name, values in expected.items():
            found = await call(client, "hydrogen_read_audio", source={"path": name})
            assert (
                found["format"],
                found["encoding"],
                found["sample_rate"],
                found["bit_depth"],
                found["frames"],
                found["peak"],
            ) == values, name
            assert found["channels"] == 2, name
            assert found["silent"] is (None if values[5] is None else False), name
            assert found["duration_seconds"] == pytest.approx(
                values[4] / values[2], abs=1e-6
            ), name
        checksum = await call(
            client, "hydrogen_read_audio", source={"path": "checksum.mp3"}
        )
        assert checksum["frames"] == frames
        # Five audio frames of 576 samples, with the encoder delay still in them.
        headerless = await call(
            client, "hydrogen_read_audio", source={"path": "headerless.mp3"}
        )
        assert (headerless["frames"], headerless["sample_rate"]) == (5 * 576, 8000)

    session(settings, flow)


def test_status_explains_missing_osc_feedback(settings: Settings) -> None:
    def preferences(enabled: str, feedback: str, port: int) -> str:
        return (
            "<hydrogen_preferences><audio_engine><osc_configuration>"
            f"<oscServerPort>{port}</oscServerPort><oscEnabled>{enabled}</oscEnabled>"
            f"<oscFeedbackEnabled>{feedback}</oscFeedbackEnabled>"
            "</osc_configuration></audio_engine></hydrogen_preferences>"
        )

    async def hint(client: Client[Any]) -> str:
        status = await call(client, "hydrogen_status")
        assert status["osc"]["last_feedback_received_at"] is None
        return str(status["osc"]["hint"])

    async def flow(client: Client[Any]) -> None:
        assert "No readable Hydrogen preferences" in await hint(client)
        settings.config.write_text(
            preferences("false", "true", 61247), encoding="utf-8"
        )
        assert "OSC support is off" in await hint(client)
        settings.config.write_text(preferences("true", "true", 9000), encoding="utf-8")
        assert "use OSC port 9000" in await hint(client)
        assert "HYDROGEN_OSC_PORT" in await hint(client)
        settings.config.write_text(
            preferences("true", "false", 61247), encoding="utf-8"
        )
        assert "OSC feedback is off" in await hint(client)
        settings.config.write_text(preferences("true", "true", 61247), encoding="utf-8")
        assert "restart it" in await hint(client)
        settings.config.write_text("<hydrogen_preferences><broken>", encoding="utf-8")
        status = await call(client, "hydrogen_status")
        assert status["osc_supported"] is None
        assert status["preferences_found"] is True
        assert "preferences_error" in status
        assert "saved_osc_enabled" not in status
        with pytest.raises(ToolError, match="Hydrogen application not found"):
            await call(client, "hydrogen_launch", wait_seconds=0)

    session(settings, flow)
    # A launch that cannot start leaves no preferences copy behind.
    assert not (settings.roots["projects"] / ".hydrogen-mcp").exists()


def test_sample_instruments_get_distinct_notes_and_kits_need_their_samples(
    settings: Settings,
) -> None:
    projects = settings.roots["projects"]
    projects.mkdir()
    (projects / "hit.wav").write_bytes(riff(1, 1, 8000, 16, bytes(16)))
    (settings.roots["user"] / "lost.h2song").write_text(
        "<song><name>Lost</name><instrumentList><instrument><id>0</id><name>Gone</name>"
        "<instrumentComponent><component_id>0</component_id><layer>"
        "<filename>./missing.wav</filename></layer></instrumentComponent></instrument>"
        "</instrumentList><patternList/><patternSequence/></song>",
        encoding="utf-8",
    )
    layer = {"layers": [{"sample": {"path": "hit.wav"}}]}

    async def flow(client: Client[Any]) -> None:
        await call(
            client,
            "hydrogen_edit_song",
            output="one.h2song",
            edit={
                "sample_instruments": [
                    {"id": 0, "name": "A", **layer},
                    {"id": 1, "name": "B", **layer},
                    {"id": 2, "name": "C", "midi_note": 36, **layer},
                ]
            },
        )
        await call(
            client,
            "hydrogen_edit_song",
            source={"path": "one.h2song"},
            output="two.h2song",
            edit={"sample_instruments": [{"id": 3, "name": "D", **layer}]},
        )
        song = await call(client, "hydrogen_read_song", source={"path": "two.h2song"})
        assert [
            (item["name"], item["midiOutNote"]) for item in song["instruments"]
        ] == [
            ("A", "36"),
            ("B", "37"),
            ("C", "36"),
            ("D", "38"),
        ]
        with pytest.raises(
            ToolError, match=r"Sample \./missing\.wav of instrument Gone"
        ):
            await call(
                client,
                "hydrogen_create_drumkit",
                source={"scope": "user", "path": "lost.h2song"},
                name="Lost Kit",
                destination="projects",
            )
        with pytest.raises(ToolError, match="Unknown instrument IDs"):
            await call(
                client,
                "hydrogen_create_drumkit",
                source={"path": "two.h2song"},
                name="Part Kit",
                destination="projects",
                instruments=[0, 9],
            )
        with pytest.raises(ToolError, match="Hydrogen CLI not found"):
            await call(
                client,
                "hydrogen_create_drumkit",
                source={"path": "two.h2song"},
                name="No CLI",
                destination="projects",
            )

    session(settings, flow)
    assert not list((projects / "drumkits").glob("*"))


def fake_application(folder: Path, name: str, *, knows_osc: bool) -> str:
    """A stand-in for Hydrogen that accepts or rejects --osc-port the way a real build does."""
    if os.name == "nt":
        path = folder / f"{name}.cmd"
        refuse = 'echo %* | findstr /C:"--osc-port" >nul && exit /b 1\r\n'
        path.write_text(
            "@echo off\r\n" + ("" if knows_osc else refuse) + "exit /b 0\r\n",
            encoding="ascii",
        )
    else:
        path = folder / name
        refuse = 'case "$*" in *--osc-port*) exit 1;; esac\n'
        path.write_text(
            "#!/bin/sh\n" + ("" if knows_osc else refuse) + "exit 0\n", encoding="ascii"
        )
        path.chmod(0o755)
    return str(path)


def test_osc_support_is_read_from_the_application(
    settings: Settings, tmp_path: Path
) -> None:
    with_osc = fake_application(tmp_path, "with-osc", knows_osc=True)
    without_osc = fake_application(tmp_path, "without-osc", knows_osc=False)
    assert osc_support(with_osc) is True
    assert osc_support(without_osc) is False
    assert osc_support(str(tmp_path / "missing-hydrogen")) is None
    built_without = Settings(
        settings.roots, settings.config, without_osc, settings.cli, settings.port
    )

    async def flow(client: Client[Any]) -> None:
        status = await call(client, "hydrogen_status")
        assert status["osc_supported"] is False
        assert "no OSC support" in status["osc"]["hint"]

    session(built_without, flow)


def test_drumkit_samples_in_folders_get_paths_hydrogen_reads(
    settings: Settings,
) -> None:
    nested = (
        KIT_XML.replace("Test Kit", "Nested Kit")
        .replace("<filename>low.wav", "<filename>./low.wav")
        .replace("<filename>high.wav", "<filename>sub/high.wav")
    )
    kit = add_kit(settings, "Nested Kit", nested).resolve()
    (kit / "sub").mkdir()
    (kit / "low.wav").write_bytes(riff(1, 1, 8000, 16, bytes(16)))
    (kit / "sub" / "high.wav").write_bytes(riff(1, 1, 8000, 16, bytes(32)))

    async def flow(client: Client[Any]) -> None:
        await call(
            client,
            "hydrogen_edit_song",
            output="nested.h2song",
            edit={
                "drumkit": {"scope": "user", "path": "drumkits/Nested Kit/drumkit.xml"}
            },
        )
        # Hydrogen reads a song layer with a folder in its name relative to the song.
        low = await call(
            client,
            "hydrogen_read_instrument",
            source={"path": "nested.h2song"},
            instrument=3,
        )
        high = await call(
            client,
            "hydrogen_read_instrument",
            source={"path": "nested.h2song"},
            instrument=5,
        )
        assert low["components"][0]["layers"][0]["filename"] == "low.wav"
        assert high["components"][0]["layers"][0]["filename"] == str(
            kit / "sub" / "high.wav"
        )
        assert low["drumkitPath"] == str(kit)

    session(settings, flow)
    song = read_xml(settings.roots["projects"] / "nested.h2song", "song")
    located: list[str] = []

    def locate(_instrument: object, filename: str) -> Path:
        located.append(filename)
        return kit / "sub" / "high.wav" if "sub" in filename else kit / "low.wav"

    manifest, samples = kit_from_song(song, {"name": "Flat"}, None, locate)
    assert located == ["low.wav", str(kit / "sub" / "high.wav")]
    assert samples == {"low.wav": kit / "low.wav", "high.wav": kit / "sub" / "high.wav"}
    assert [node.text for node in manifest.iter("filename")] == ["low.wav", "high.wav"]
    # A sample must never take the name of the manifest.
    _, reserved = kit_from_song(
        song, {"name": "Flat"}, [3], lambda _instrument, _name: kit / "drumkit.xml"
    )
    assert list(reserved) == ["drumkit-2.xml"]


def test_server_owned_files_stay_inside_the_projects_folder(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    document = read_xml_text(
        "<hydrogen_preferences><a>1</a></hydrogen_preferences>", tmp_path
    )
    replace_xml(root, root / ".hydrogen-mcp" / "hydrogen.conf", document)
    replace_xml(root, root / ".hydrogen-mcp" / "hydrogen.conf", document)
    assert (
        (root / ".hydrogen-mcp" / "hydrogen.conf")
        .read_bytes()
        .endswith(b"<hydrogen_preferences><a>1</a></hydrogen_preferences>")
    )
    try:
        (root / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("This account cannot create symbolic links.")
    with pytest.raises(ValueError, match="outside its configured root"):
        replace_xml(root, root / "linked" / "hydrogen.conf", document)
    assert list(outside.iterdir()) == []


def midi_track(*events: bytes) -> bytes:
    body = b"".join(events) + b"\x00\xff\x2f\x00"
    return b"MTrk" + struct.pack(">I", len(body)) + body


def test_midi_import_builds_bars_patterns_and_tempo(settings: Settings) -> None:
    (settings.roots["user"] / "kit.h2song").write_text(
        "<song><name>Kit</name><bpm>90</bpm><instrumentList>"
        "<instrument><id>7</id><name>Kick</name><midiOutNote>36</midiOutNote></instrument>"
        "<instrument><id>9</id><name>Snare</name><midiOutNote>38</midiOutNote></instrument>"
        "</instrumentList><patternList><pattern><name>Old</name><size>192</size><noteList/></pattern>"
        "</patternList><patternSequence><group><patternID>Old</patternID></group></patternSequence></song>",
        encoding="utf-8",
    )
    projects = settings.roots["projects"]
    projects.mkdir()
    # 96 ticks per quarter. Bar length is 384 MIDI ticks, or 192 Hydrogen ticks.
    conductor = midi_track(
        b"\x00\xff\x58\x04\x04\x02\x18\x08",
        b"\x00\xff\x51\x03\x07\xa1\x20",  # 120 BPM
        b"\x86\x00\xff\x51\x03\x06\x8a\x1b",  # 768 ticks later, bar 3: 140 BPM
    )
    drums = midi_track(
        b"\x00\x99\x24\x7f",  # bar 1 beat 1: kick at full velocity
        b"\x30\x90\x24\x7f",  # an eighth later on channel 1, removed by the channel filter
        b"\x30\x99\x26\x40",  # bar 1 beat 2: snare, velocity 64
        b"\x00\x28\x50",  # running status: note 40 has no instrument
        b"\x60\x26\x00",  # running status with velocity 0 is a note off
        b"\x81\x40\x24\x7f",  # bar 2 beat 1
        b"\x60\x26\x40",  # bar 2 beat 2: same bar content as bar 1
        b"\x85\x20\x24\x64",  # bar 4 beat 1, velocity 100. Bar 3 stays empty.
    )
    (projects / "groove.mid").write_bytes(
        b"MThd" + struct.pack(">IHHH", 6, 1, 2, 96) + conductor + drums
    )
    (projects / "smpte.mid").write_bytes(
        b"MThd" + struct.pack(">IHHH", 6, 1, 0, 0xE728)
    )
    (projects / "cut.mid").write_bytes(
        b"MThd"
        + struct.pack(">IHHH", 6, 0, 1, 96)
        + b"MTrk\x00\x00\x00\x09\x00\x99\x24"
    )
    template = {"scope": "user", "path": "kit.h2song"}

    async def flow(client: Client[Any]) -> None:
        report = await call(
            client,
            "hydrogen_import_midi",
            source={"path": "groove.mid"},
            output="groove.h2song",
            template=template,
            channel=10,
        )
        assert (report["bars"], report["patterns"], report["notes"]) == (4, 2, 5)
        assert (report["bpm"], report["time_signatures"]) == (120.0, ["4/4"])
        assert report["tempo_markers"] == 2
        assert report["unmapped_notes"] == {"40": 1}
        assert report["instruments_sharing_a_note"] == []
        song = await call(
            client,
            "hydrogen_read_song",
            source={"path": "groove.h2song"},
            pattern="MIDI 001",
        )
        assert song["arrangement"] == [["MIDI 001"], ["MIDI 001"], [], ["MIDI 002"]]
        assert [item["name"] for item in song["patterns"]] == ["MIDI 001", "MIDI 002"]
        assert [
            (note["position"], note["instrument"], note["velocity"])
            for note in song["selected_pattern"]["notes"]
        ] == [("0", "7", "1.0"), ("48", "9", "0.5039")]
        assert song["tempo_markers"] == [
            {"BAR": "0", "BPM": "120.0"},
            {"BAR": "2", "BPM": "140.0"},
        ]
        assert song["isTimelineActivated"] == "true"
        everything = await call(
            client,
            "hydrogen_import_midi",
            source={"path": "groove.mid"},
            output="all-channels.h2song",
            template=template,
        )
        assert everything["notes"] == 6
        with pytest.raises(ToolError, match="ticks per quarter"):
            await call(
                client,
                "hydrogen_import_midi",
                source={"path": "smpte.mid"},
                output="a.h2song",
                template=template,
            )
        with pytest.raises(ToolError, match="ends inside an event"):
            await call(
                client,
                "hydrogen_import_midi",
                source={"path": "cut.mid"},
                output="b.h2song",
                template=template,
            )
        with pytest.raises(ToolError, match="template song or a drumkit"):
            await call(
                client,
                "hydrogen_import_midi",
                source={"path": "groove.mid"},
                output="c.h2song",
            )

    session(settings, flow)
    assert sorted(path.name for path in projects.glob("*.h2song")) == [
        "all-channels.h2song",
        "groove.h2song",
    ]


def test_midi_import_reads_meters_keys_lengths_and_markers(settings: Settings) -> None:
    (settings.roots["user"] / "kit.h2song").write_text(
        "<song><name>Kit</name><bpm>90</bpm><instrumentList>"
        "<instrument><id>7</id><name>Kick</name><midiOutNote>36</midiOutNote></instrument>"
        "<instrument><id>9</id><name>Bass</name><midiOutNote>38</midiOutNote></instrument>"
        "<instrument><id>11</id><name>Kick 2</name><midiOutNote>36</midiOutNote></instrument>"
        "</instrumentList><patternList/><patternSequence/>"
        "<timeLineTag><newTAG><BAR>0</BAR><TAG>Old</TAG></newTAG></timeLineTag></song>",
        encoding="utf-8",
    )
    projects = settings.roots["projects"]
    projects.mkdir()
    # 96 ticks per quarter: a 3/4 bar lasts 288 MIDI ticks, or 144 Hydrogen ticks.
    track = midi_track(
        b"\x00\xff\x58\x04\x03\x02\x18\x08",  # 3/4
        b"\x00\xff\x51\x03\x07\xa1\x20",  # 120 BPM
        b"\x00\x99\x24\x64",  # bar 1: kick, velocity 100
        b"\x00\xf8",  # a timing clock byte keeps running status
        b"\x30\x21\x50",  # an eighth later: note 33, five semitones under the bass
        b"\x30\x89\x21\x00",  # released after 48 MIDI ticks
        b"\x00\xf2\x01\x02",  # song position pointer with two data bytes
        b"\x81\x40\x99\x24\x64",  # bar 2: kick
        b"\x00\xff\x06\x05Verse",  # marker at bar 2
        b"\x82\x20\xff\x58\x04\x04\x02\x18\x08",  # bar 3 onward: 4/4
        b"\x00\x99\x24\x64",  # bar 3 beat 1
        b"\x82\x20\x24\x64",  # bar 3 beat 4, running status
    )
    (projects / "song.mid").write_bytes(
        b"MThd" + struct.pack(">IHHH", 6, 0, 1, 96) + track
    )
    # The note ends on the first track and starts on the second: tracks play together.
    (projects / "odd.mid").write_bytes(
        b"MThd"
        + struct.pack(">IHHH", 6, 1, 2, 96)
        + midi_track(b"\x00\xff\x58\x04\x11\x02\x18\x08", b"\x60\x89\x24\x00")
        + midi_track(b"\x00\x99\x24\x64")
    )
    template = {"scope": "user", "path": "kit.h2song"}

    async def flow(client: Client[Any]) -> None:
        report = await call(
            client,
            "hydrogen_import_midi",
            source={"path": "song.mid"},
            output="song.h2song",
            template=template,
            pitched_instrument=9,
            note_lengths=True,
        )
        assert (report["bars"], report["patterns"], report["notes"]) == (3, 3, 5)
        assert report["time_signatures"] == ["3/4", "4/4"]
        assert (report["tags"], report["unmapped_notes"]) == (1, {})
        assert report["instruments_sharing_a_note"] == [11]
        song = await call(
            client,
            "hydrogen_read_song",
            source={"path": "song.h2song"},
            pattern="MIDI 001",
        )
        assert song["arrangement"] == [["MIDI 001"], ["MIDI 002"], ["MIDI 003"]]
        assert [(item["name"], item["size"]) for item in song["patterns"]] == [
            ("MIDI 001", "144"),
            ("MIDI 002", "144"),
            ("MIDI 003", "192"),
        ]
        assert song["tags"] == [{"BAR": "1", "TAG": "Verse"}]
        assert song["tempo_markers"] == []
        assert [
            (
                note["position"],
                note["instrument"],
                note["key"],
                note["velocity"],
                note["length"],
            )
            for note in song["selected_pattern"]["notes"]
        ] == [("0", "7", "C0", "0.7874", "-1"), ("24", "9", "G-1", "0.6299", "24")]
        last = await call(
            client,
            "hydrogen_read_song",
            source={"path": "song.h2song"},
            pattern="MIDI 003",
        )
        assert [note["position"] for note in last["selected_pattern"]["notes"]] == [
            "0",
            "144",
        ]
        drums = await call(
            client,
            "hydrogen_import_midi",
            source={"path": "song.mid"},
            output="drums.h2song",
            template=template,
        )
        assert drums["unmapped_notes"] == {"33": 1}
        assert (drums["patterns"], drums["notes"]) == (2, 4)
        odd = await call(
            client,
            "hydrogen_import_midi",
            source={"path": "odd.mid"},
            output="odd.h2song",
            template=template,
            note_lengths=True,
        )
        # 17/4 is longer than a Hydrogen pattern, so the bars stay 4/4.
        assert odd["time_signatures"] == ["4/4"]
        assert odd["ignored_time_signatures"] == 1
        split = await call(
            client,
            "hydrogen_read_song",
            source={"path": "odd.h2song"},
            pattern="MIDI 001",
        )
        assert [
            (note["position"], note["length"])
            for note in split["selected_pattern"]["notes"]
        ] == [("0", "48")]
        with pytest.raises(ToolError, match="Unknown instrument ID 5"):
            await call(
                client,
                "hydrogen_import_midi",
                source={"path": "song.mid"},
                output="bad.h2song",
                template=template,
                pitched_instrument=5,
            )

    session(settings, flow)


def test_midi_export_matches_hand_assembled_file(settings: Settings) -> None:
    def note(
        position: int, instrument: int, velocity: str = "1", extra: str = ""
    ) -> str:
        return (
            f"<note><position>{position}</position><velocity>{velocity}</velocity>"
            f"<instrument>{instrument}</instrument>{extra}</note>"
        )

    # The later kick is listed first: its start shares tick 12 with the end of the earlier one.
    (settings.roots["user"] / "export.h2song").write_text(
        "<song><name>Export</name><bpm>120</bpm><instrumentList>"
        "<instrument><id>7</id><name>Kick</name><midiOutNote>36</midiOutNote>"
        "<midiOutChannel>-1</midiOutChannel></instrument>"
        "<instrument><id>9</id><name>Bass</name><midiOutNote>40</midiOutNote>"
        "<midiOutChannel>2</midiOutChannel></instrument></instrumentList><patternList>"
        "<pattern><name>Waltz</name><size>144</size><denominator>4</denominator><noteList>"
        + note(12, 7)
        + note(0, 7)
        + note(72, 9, extra="<key>G-1</key><length>24</length>")
        + note(100, 7, velocity="0")
        + note(101, 99)
        + "</noteList></pattern><pattern><name>Four</name><size>192</size>"
        "<denominator>4</denominator><noteList>" + note(0, 7) + "</noteList></pattern>"
        "</patternList><patternSequence><group><patternID>Waltz</patternID></group>"
        "<group><patternID>Four</patternID></group></patternSequence>"
        "<timeLineTag><newTAG><BAR>1</BAR><TAG>Drop</TAG></newTAG></timeLineTag>"
        '<automationPaths><path adjust="velocity"><point x="0" y="1"/>'
        '<point x="1" y="0.5"/></path></automationPaths></song>',
        encoding="utf-8",
    )
    (settings.roots["user"] / "short.h2song").write_text(
        "<song><name>Short</name><bpm>120</bpm><instrumentList>"
        "<instrument><id>7</id><name>Kick</name><midiOutNote>36</midiOutNote></instrument>"
        "</instrumentList><patternList>"
        "<pattern><name>Nine</name><size>9</size><denominator>4</denominator><noteList>"
        + note(0, 7, extra="<key>C#0</key>")
        + "</noteList></pattern><pattern><name>Third</name><size>64</size>"
        "<denominator>4</denominator><noteList>" + note(0, 7) + "</noteList></pattern>"
        "</patternList><patternSequence><group><patternID>Nine</patternID></group>"
        "<group><patternID>Third</patternID></group></patternSequence></song>",
        encoding="utf-8",
    )
    # Velocity automation falls from 1 to 0.5 over the first column: 127, 122, 95, then 64.
    conductor = bytes.fromhex(
        "00ff5103"
        "07a120"  # 120 BPM
        "00ff5804"
        "03021808"  # 3/4
        "8110ff5804"
        "04021808"  # 144 ticks later: 4/4
        "00ff0604"
        "44726f70"  # marker "Drop" on the second column
        "8140ff2f00"
    )
    notes = bytes.fromhex(
        "0099247f"  # kick
        "0c892400"
        "0099247a"  # tick 12: first kick ends before the second starts
        "0c892400"
        "3092235f"  # bass on channel 3, G-1 is five semitones under note 40
        "18822300"  # 24 ticks long
        "30992440"  # second column
        "0c892400"
        "8134ff2f00"
    )
    expected = (
        b"MThd"
        + struct.pack(">IHHH", 6, 1, 2, 48)
        + b"MTrk"
        + struct.pack(">I", len(conductor))
        + conductor
        + b"MTrk"
        + struct.pack(">I", len(notes))
        + notes
    )

    async def flow(client: Client[Any]) -> None:
        report = await call(
            client,
            "hydrogen_export_midi",
            source={"scope": "user", "path": "export.h2song"},
            output="export.mid",
        )
        assert (report["note_events"], report["skipped_notes"]) == (8, 2)
        assert report["columns_without_time_signature"] == 0
        short = await call(
            client,
            "hydrogen_export_midi",
            source={"scope": "user", "path": "short.h2song"},
            output="short.mid",
        )
        assert (short["note_events"], short["skipped_notes"]) == (4, 0)
        assert short["columns_without_time_signature"] == 1
        assert report["bytes"] == len(expected)
        back = await call(
            client,
            "hydrogen_import_midi",
            source={"path": "export.mid"},
            output="back.h2song",
            template={"scope": "user", "path": "export.h2song"},
            pitched_instrument=9,
            note_lengths=True,
        )
        assert back["time_signatures"] == ["3/4", "4/4"]
        assert (back["bars"], back["tags"], back["unmapped_notes"]) == (2, 1, {})
        song = await call(
            client,
            "hydrogen_read_song",
            source={"path": "back.h2song"},
            pattern="MIDI 001",
        )
        assert song["tags"] == [{"BAR": "1", "TAG": "Drop"}]
        assert [
            (item["position"], item["instrument"], item["key"], item["length"])
            for item in song["selected_pattern"]["notes"]
        ] == [("0", "7", "C0", "12"), ("12", "7", "C0", "12"), ("72", "9", "G-1", "24")]

    session(settings, flow)
    assert (settings.roots["projects"] / "export.mid").read_bytes() == expected
    short = (settings.roots["projects"] / "short.mid").read_bytes()
    # Nine ticks are three 64th notes. Sixty-four ticks fit no MIDI time signature.
    assert b"\x00\xff\x58\x04\x03\x06\x18\x08" in short
    assert short.count(b"\xff\x58") == 1
    # Hydrogen plays a note with an unreadable key as C0, on the output note itself.
    assert b"\x00\x99\x24\x7f" in short


def test_output_without_hard_links_keeps_existing_files(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unsupported(_link: Path, _target: Path) -> None:
        raise OSError(1, "Incorrect function")

    monkeypatch.setattr(Path, "hardlink_to", unsupported)
    target = project_output(settings, "notes/one.h2song", SONG)
    write_bytes(target, b"first")
    assert target.read_bytes() == b"first"
    with pytest.raises(FileExistsError):
        write_bytes(target, b"second")
    assert target.read_bytes() == b"first"
    assert [path.name for path in target.parent.iterdir()] == ["one.h2song"]


def test_missing_library_folder_names_its_setting(settings: Settings) -> None:
    async def flow(client: Client[Any]) -> None:
        with pytest.raises(ToolError, match="HYDROGEN_SYSTEM_DATA"):
            await call(client, "hydrogen_list", kind="songs", scope="factory")
        status = await call(client, "hydrogen_status")
        assert status["missing_roots"] == ["projects", "factory"]
        assert status["server_version"] == metadata.version("hydrogen-mcp-server")

    session(settings, flow)


def run_cli(*arguments: str, **variables: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "hydrogen_mcp.server", *arguments],
        env={**os.environ, **variables},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_command_line_reports_version_and_missing_hydrogen(tmp_path: Path) -> None:
    released = metadata.version("hydrogen-mcp-server")
    shown = run_cli("--version")
    assert (shown.returncode, shown.stdout.strip()) == (
        0,
        f"hydrogen-mcp-server {released}",
    )
    checked = run_cli(
        "--check",
        HYDROGEN_APP=str(tmp_path / "absent-hydrogen"),
        HYDROGEN_CLI=str(tmp_path / "absent-h2cli"),
        HYDROGEN_PROJECT_DIR=str(tmp_path / "projects"),
    )
    assert checked.returncode == 1
    report = json.loads(checked.stdout)
    assert report["application_available"] is False
    assert report["cli_available"] is False
    assert report["roots"]["projects"] == str((tmp_path / "projects").resolve())
    invalid = run_cli("--check", HYDROGEN_OSC_PORT="loud")
    assert invalid.returncode != 0
    assert "HYDROGEN_OSC_PORT must be a number" in invalid.stderr


def test_desktop_module_imports_without_windows() -> None:
    # Linux and macOS import the module for its command models, and Python 3.13
    # evaluates annotations eagerly. Windows hides its own libraries for the same check.
    probe = (
        "import sys; sys.platform = 'linux' if sys.platform == 'win32' else sys.platform; "
        "import hydrogen_mcp.desktop as desktop; "
        "print(desktop.Pointer(action='click', x=1, y=2).action)"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (result.returncode, result.stdout.strip()) == (0, "click"), result.stderr


def test_published_documents_match_the_server(settings: Settings) -> None:
    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf-8")
    released = metadata.version("hydrogen-mcp-server")
    tools: set[str] = set()
    actions: list[str] = []

    async def flow(client: Client[Any]) -> None:
        tools.update(tool.name for tool in await client.list_tools())
        catalog = await call(client, "hydrogen_controls")
        actions.extend(entry["action"] for entry in catalog["result"])

    session(settings, flow)
    counts = re.search(
        r"\*\*(\d+) MCP tools\*\*.*?\*\*(\d+) OSC action names\*\*", readme
    )
    assert counts is not None
    assert (int(counts[1]), int(counts[2])) == (len(tools), len(actions))
    assert set(re.findall(r"`(hydrogen_[a-z_]+)`", readme)) == tools
    # Every agent starts the package by its PyPI name, and any pinned version is current.
    assert "uvx hydrogen-mcp-server\n" in readme
    assert set(re.findall(r"hydrogen-mcp-server@([0-9][0-9.]*)", readme)) <= {released}
    scripts = {entry.name for entry in metadata.entry_points(group="console_scripts")}
    assert {"hydrogen-mcp", "hydrogen-mcp-server"} <= scripts
    # PyPI shows the README outside the repository, where relative links lead nowhere.
    assert not re.findall(r"\]\((?!https://|#)[^)]*\)", readme)
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## {released} " in changelog
    assert "## Unreleased" not in changelog
