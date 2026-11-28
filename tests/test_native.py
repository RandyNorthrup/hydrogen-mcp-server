"""Opt-in integration with a locally installed Hydrogen 1.2.7."""

import asyncio
import os
import shutil
import socket
import subprocess
import wave
from array import array
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from hydrogen_mcp.files import Settings
from hydrogen_mcp.server import create_server

pytestmark = pytest.mark.skipif(
    os.getenv("HYDROGEN_NATIVE_TESTS") != "1" or os.name != "nt",
    reason="Set HYDROGEN_NATIVE_TESTS=1 on Windows with Hydrogen 1.2.7 installed.",
)


def test_native_compose_osc_save_audio_and_drumkits(tmp_path: Path) -> None:
    installed = Settings.from_env()
    factory = installed.roots["factory"]
    user_data = tmp_path / "user_data"
    user_data.mkdir()
    config = tmp_path / "hydrogen.conf"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    config.write_text(
        (factory / "hydrogen.default.conf")
        .read_text(encoding="utf-8")
        .replace("<oscEnabled>false", "<oscEnabled>true")
        .replace("<oscServerPort>9000", f"<oscServerPort>{port}")
        .replace("<restoreLastSong>true", "<restoreLastSong>false"),
        encoding="utf-8",
    )
    projects = tmp_path / "projects"
    projects.mkdir()
    settings = Settings(
        {"projects": projects, "user": user_data, "factory": factory},
        config,
        installed.app,
        installed.cli,
        port,
    )
    demo = "demo_songs/GM_kit_demo1.h2song"

    async def user_flow() -> None:
        async with Client(create_server(settings)) as client:
            template = {"scope": "factory", "path": demo}
            edit = {
                "name": "Native test groove",
                "reset_patterns": True,
                "patterns": [
                    {
                        "name": "Beat",
                        "notes": [
                            {"instrument": 0, "position": 0},
                            {"instrument": 0, "position": 96},
                        ],
                    }
                ],
                "arrangement": [["Beat"], ["Beat"]],
            }
            await client.call_tool(
                "hydrogen_edit_song",
                {"source": template, "output": "groove.h2song", "edit": edit},
            )
            for _ in range(20):
                status = (await client.call_tool("hydrogen_status")).structured_content
                if status and status["osc"]["last_feedback_received_at"]:
                    break
                await asyncio.sleep(0.15)
            else:
                pytest.fail("No OSC feedback from the Hydrogen test instance.")

            groove = {"path": "groove.h2song"}
            await client.call_tool("hydrogen_open_song", {"source": groove})
            await client.call_tool("hydrogen_live", {"action": "BPM", "values": [104]})
            await client.call_tool(
                "hydrogen_live", {"action": "MASTER_VOLUME_ABSOLUTE", "values": [0.625]}
            )
            status = (await client.call_tool("hydrogen_status")).structured_content
            assert status
            assert status["osc"]["observed"]["MASTER_VOLUME_ABSOLUTE"] == pytest.approx(
                0.625
            )
            saved = (
                await client.call_tool(
                    "hydrogen_save_as", {"output": "live-snapshot.h2song"}
                )
            ).structured_content
            assert saved
            assert saved["delivery"] == "verified_file"
            mix = (
                await client.call_tool(
                    "hydrogen_read_song",
                    {"source": {"path": "live-snapshot.h2song"}, "pattern": "Beat"},
                )
            ).structured_content
            assert mix
            assert mix["bpm"] == "104"
            assert mix["selected_pattern"]["note_count"] == 2
            await client.call_tool(
                "hydrogen_live", {"action": "MASTER_VOLUME_RELATIVE", "values": [0]}
            )
            await client.call_tool(
                "hydrogen_save_as", {"output": "volume-reset.h2song"}
            )
            volume_reset = (
                await client.call_tool(
                    "hydrogen_read_song", {"source": {"path": "volume-reset.h2song"}}
                )
            ).structured_content
            assert volume_reset
            assert volume_reset["volume"] == "0"
            await client.call_tool(
                "hydrogen_write_pattern",
                {
                    "output": "bridge.h2pattern",
                    "drumkit": "GMRockKit",
                    "pattern": {
                        "name": "Bridge",
                        "notes": [{"instrument": 0, "position": 0}],
                    },
                },
            )
            await client.call_tool(
                "hydrogen_open_pattern", {"source": {"path": "bridge.h2pattern"}}
            )
            await client.call_tool("hydrogen_save_as", {"output": "with-bridge.h2song"})
            imported = (
                await client.call_tool(
                    "hydrogen_read_song",
                    {"source": {"path": "with-bridge.h2song"}, "pattern": "Bridge"},
                )
            ).structured_content
            assert imported
            assert imported["selected_pattern"]["note_count"] == 1
            await client.call_tool(
                "hydrogen_render", {"source": groove, "output": "groove.wav"}
            )
            with wave.open(str(projects / "groove.wav")) as audio:
                assert audio.getframerate() == 44_100
                assert audio.getnframes() > 44_100
                assert any(audio.readframes(audio.getnframes()))
            checked = (
                await client.call_tool(
                    "hydrogen_validate_drumkit",
                    {
                        "source": {
                            "scope": "factory",
                            "path": "drumkits/GMRockKit/drumkit.xml",
                        }
                    },
                )
            ).structured_content
            assert checked
            assert checked["valid"] is True
            exported = (
                await client.call_tool(
                    "hydrogen_export_drumkit",
                    {
                        "source": {
                            "scope": "factory",
                            "path": "drumkits/GMRockKit/drumkit.xml",
                        },
                        "output": "kit.h2drumkit",
                    },
                )
            ).structured_content
            assert exported
            assert exported["bytes"] > 0
            await client.call_tool(
                "hydrogen_import_drumkit",
                {
                    "source": {"path": "kit.h2drumkit"},
                    "destination": "projects",
                    "folder": "Imported Kit",
                },
            )
            imported_kit = projects / "drumkits" / "Imported Kit"
            assert (imported_kit / "drumkit.xml").is_file()
            assert (imported_kit / "Kick.wav").is_file() or list(
                imported_kit.glob("*.wav")
            )
            await client.call_tool(
                "hydrogen_import_drumkit",
                {
                    "source": {
                        "scope": "factory",
                        "path": "drumkits/GMRockKit/drumkit.xml",
                    },
                    "destination": "projects",
                    "folder": "Upgraded Kit",
                    "upgrade": True,
                },
            )
            assert (projects / "drumkits" / "Upgraded Kit" / "drumkit.xml").is_file()

            windows = (
                await client.call_tool("hydrogen_desktop_windows")
            ).structured_content
            assert windows
            main = next(
                item
                for item in windows["result"]
                if item["pid"] == gui.pid and item["title"].startswith("Hydrogen")
            )
            window = main["window"]
            image = await client.call_tool("hydrogen_desktop_image", {"window": window})
            assert image.content[0].type == "image"
            assert image.content[0].mime_type == "image/png"
            with pytest.raises(ToolError, match="coordinates must be inside"):
                await client.call_tool(
                    "hydrogen_desktop_input",
                    {
                        "window": window,
                        "command": {"action": "click", "x": main["width"], "y": 1},
                    },
                )
            await client.call_tool(
                "hydrogen_desktop_input",
                {"window": window, "command": {"action": "keys", "keys": ["Alt", "P"]}},
            )
            for _ in range(20):
                windows = (
                    await client.call_tool("hydrogen_desktop_windows")
                ).structured_content
                if windows and any(
                    item["pid"] == gui.pid and "preferences" in item["title"].lower()
                    for item in windows["result"]
                ):
                    break
                await asyncio.sleep(0.1)
            else:
                pytest.fail(
                    "Hydrogen did not open Preferences from the desktop shortcut."
                )

    executable = shutil.which(settings.app)
    assert executable is not None
    command = [
        executable,
        "--child",
        "--nosplash",
        "--config",
        str(config),
        "--data",
        str(factory),
        "--user-data",
        str(user_data),
        "--osc-port",
        str(port),
        "--driver",
        "PortAudio",
        "--verbose",
        "Info",
        "--log-file",
        str(tmp_path / "app.log"),
        "--song",
        str(factory / demo),
    ]
    with subprocess.Popen(  # noqa: S603
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as gui:
        try:
            asyncio.run(user_flow())
        finally:
            if gui.poll() is None:
                gui.terminate()
            gui.wait(timeout=10)


def test_native_sample_copy_and_stem_isolation(tmp_path: Path) -> None:
    installed = Settings.from_env()
    projects = tmp_path / "projects"
    projects.mkdir()
    sample_rate = 44_100
    sample = projects / "test tone.wav"
    with wave.open(str(sample), "wb") as wav:
        wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wav.writeframes(array("h", [12_000, -12_000] * 2000).tobytes())
    settings = Settings(
        {**installed.roots, "projects": projects},
        installed.config,
        installed.app,
        installed.cli,
        installed.port,
    )

    async def user_flow() -> None:
        async with Client(create_server(settings)) as client:
            track_a = {
                "id": 86,
                "name": "First",
                "layers": [{"sample": {"path": sample.name}, "region": {"end": 2000}}],
            }
            track_b = {
                "id": 87,
                "name": "Second",
                "layers": [{"sample": {"path": sample.name}}],
            }
            await client.call_tool(
                "hydrogen_edit_song",
                {
                    "source": {
                        "scope": "factory",
                        "path": "demo_songs/GM_kit_demo1.h2song",
                    },
                    "output": "test.h2song",
                    "edit": {
                        "bpm": 120,
                        "reset_patterns": True,
                        "sample_instruments": [track_a, track_b],
                        "patterns": [
                            {
                                "name": "Two hits",
                                "notes": [
                                    {"instrument": 86, "position": 0},
                                    {"instrument": 87, "position": 96},
                                ],
                            },
                        ],
                        "arrangement": [["Two hits"]],
                    },
                },
            )
            source = {"path": "test.h2song"}
            await client.call_tool(
                "hydrogen_edit_song",
                {"source": source, "output": "sub/replicated.h2song", "edit": {}},
            )
            copy = {"path": "sub/replicated.h2song"}
            layer = (
                await client.call_tool(
                    "hydrogen_read_instrument", {"source": copy, "instrument": 86}
                )
            ).structured_content
            assert layer
            assert layer["components"][0]["layers"][0]["startframe"] == "0"
            await client.call_tool(
                "hydrogen_render",
                {
                    "source": copy,
                    "output": "copy.flac",
                    "compression": 0.4,
                    "interpolation": 3,
                },
            )
            assert (projects / "copy.flac").read_bytes()[:4] == b"fLaC"
            exported = (
                await client.call_tool(
                    "hydrogen_render_stems",
                    {
                        "source": copy,
                        "output_folder": "Stems",
                        "instruments": [86, 87],
                        "bit_depth": 16,
                    },
                )
            ).structured_content
            assert exported
            assert len(exported["stems"]) == 2
            for filename, early_is_audible in [
                ("086-First.wav", True),
                ("087-Second.wav", False),
            ]:
                with wave.open(str(projects / "Stems" / filename)) as wav:
                    assert wav.getnchannels() == 2
                    first = wav.readframes(sample_rate // 3)
                    wav.setpos(sample_rate - 128)
                    second = wav.readframes(sample_rate // 3)
                    assert any(first) is early_is_audible
                    assert any(second) is not early_is_audible

    asyncio.run(user_flow())


def test_windows_capture_rows_match_client_coordinates() -> None:
    import win32gui
    import win32ui

    from hydrogen_mcp.desktop import _top_down_bitmap

    display = win32gui.GetDC(0)
    bitmap = win32ui.CreateBitmap()
    try:
        origin = win32ui.CreateDCFromHandle(display)
        bitmap.CreateCompatibleBitmap(origin, 2, 2)
        memory = origin.CreateCompatibleDC()
        try:
            memory.SelectObject(bitmap)
            win32gui.SetPixel(memory.GetSafeHdc(), 0, 0, 0x0000FF)
            win32gui.SetPixel(memory.GetSafeHdc(), 0, 1, 0xFF0000)
        finally:
            memory.DeleteDC()
        image = _top_down_bitmap(display, bitmap.GetHandle(), 2, 2)
        assert image.getpixel((0, 0)) == (255, 0, 0)
        assert image.getpixel((0, 1)) == (0, 0, 255)
    finally:
        win32gui.DeleteObject(bitmap.GetHandle())
        win32gui.ReleaseDC(0, display)
