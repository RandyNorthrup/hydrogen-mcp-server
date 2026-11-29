"""Opt-in integration with an installed Hydrogen 1.2.7 on Windows, Linux or macOS."""

import asyncio
import ctypes
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import wave
from array import array
from contextlib import suppress
from math import pi, sin
from pathlib import Path
from time import monotonic, sleep
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from hydrogen_mcp.files import Settings
from hydrogen_mcp.native import osc_support
from hydrogen_mcp.server import create_server

pytestmark = pytest.mark.skipif(
    os.getenv("HYDROGEN_NATIVE_TESTS") != "1",
    reason="Set HYDROGEN_NATIVE_TESTS=1 with Hydrogen 1.2.7 installed.",
)
INSTALLED = Settings.from_env()
needs_cli = pytest.mark.skipif(
    shutil.which(INSTALLED.cli) is None,
    reason="This Hydrogen installation has no h2cli. The official macOS app ships without it.",
)
HAS_OSC = osc_support(INSTALLED.app) is not False
needs_osc = pytest.mark.skipif(
    not HAS_OSC,
    reason="This Hydrogen build has no OSC support. The official macOS app is built without it.",
)
STARTUP_SECONDS = 60
DEMO = "demo_songs/GM_kit_demo1.h2song"
GM_KIT = {"scope": "factory", "path": "drumkits/GMRockKit/drumkit.xml"}
TR808 = {"scope": "factory", "path": "drumkits/TR808EmulationKit/drumkit.xml"}
CODEC_FAILURE = "h2cli exited|did not create audio|invalid or empty audio"
Content = dict[str, Any]


async def call(client: Client[Any], tool: str, **arguments: object) -> Content:
    content: Content | None = (
        await client.call_tool(tool, arguments)
    ).structured_content
    assert content is not None
    return content


def workspace(tmp_path: Path) -> Settings:
    """The installed Hydrogen libraries with a disposable projects folder."""
    projects = tmp_path / "projects"
    projects.mkdir()
    return Settings(
        {**INSTALLED.roots, "projects": projects},
        INSTALLED.config,
        INSTALLED.app,
        INSTALLED.cli,
        INSTALLED.port,
    )


def disposable_profile(tmp_path: Path, *, osc: bool = True) -> Settings:
    """Settings for a Hydrogen instance with its own preferences, data and OSC port."""
    factory = INSTALLED.roots["factory"]
    user_data = tmp_path / "user_data"
    user_data.mkdir()
    config = tmp_path / "hydrogen.conf"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    preferences = (
        (factory / "hydrogen.default.conf")
        .read_text(encoding="utf-8")
        .replace("<oscServerPort>9000", f"<oscServerPort>{port}")
        .replace("<restoreLastSong>true", "<restoreLastSong>false")
    )
    assert "<oscEnabled>false" in preferences
    if osc:
        preferences = preferences.replace("<oscEnabled>false", "<oscEnabled>true")
    config.write_text(preferences, encoding="utf-8")
    projects = tmp_path / "projects"
    projects.mkdir()
    return Settings(
        {"projects": projects, "user": user_data, "factory": factory},
        config,
        INSTALLED.app,
        INSTALLED.cli,
        port,
    )


def exited(pid: int, seconds: float) -> bool:
    """Wait for a launched process to end. One that is already gone counts as ended."""
    if sys.platform == "win32":
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return True
        try:
            return bool(kernel.WaitForSingleObject(handle, int(seconds * 1000)) == 0)
        finally:
            kernel.CloseHandle(handle)
    else:
        deadline = monotonic() + seconds
        while True:
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    return True
            except ChildProcessError:
                return True
            if monotonic() >= deadline:
                return False
            sleep(0.1)


def stop(pid: int) -> None:
    """End a launched Hydrogen together with the processes it started."""
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603
            ["taskkill", "/PID", str(pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            check=False,
        )
    else:
        # The launcher leads its own session. macOS refuses to signal a group
        # whose leader already ended.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
        exited(pid, 10)


def tone(path: Path, frequency: int, frames: int = 4410) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 44_100, 0, "NONE", "not compressed"))
        wav.writeframes(
            array(
                "h",
                [
                    round(12_000 * sin(2 * pi * frequency * index / 44_100))
                    for index in range(frames)
                ],
            ).tobytes()
        )


def test_native_launch_waits_for_osc_and_the_interface(tmp_path: Path) -> None:
    live_profile = tmp_path / "osc-on"
    silent_profile = tmp_path / "osc-off"
    live_profile.mkdir()
    silent_profile.mkdir()
    live = disposable_profile(live_profile)
    silent = disposable_profile(silent_profile, osc=False)
    untouched = silent.config.read_bytes()
    started: list[int] = []

    async def launch_then_quit(settings: Settings, **options: object) -> Content:
        async with Client(create_server(settings)) as client:
            result = await call(
                client,
                "hydrogen_launch",
                song={"scope": "factory", "path": DEMO},
                wait_seconds=STARTUP_SECONDS,
                **options,
            )
            started.append(result["launcher_pid"])
            status = await call(client, "hydrogen_status")
            result["observed"] = status["osc"]["observed"]
            # Hydrogen drops a QUIT that arrives before its interface is ready.
            await call(client, "hydrogen_live", action="QUIT")
            return result

    if not HAS_OSC:
        # A build without OSC still starts, loads its interface and says why it is silent.
        try:
            loaded = asyncio.run(launch_then_quit(live))
            assert loaded["interface_ready"] is True, sorted(loaded.items())
            assert loaded["osc_ready"] is False
            assert loaded["session_preferences"] is False
            assert "no OSC support" in loaded["osc_hint"]
            assert loaded["observed"] == {}
            assert not exited(started[0], 2)
        finally:
            for pid in started:
                stop(pid)
        return
    try:
        begun = monotonic()
        enabled = asyncio.run(launch_then_quit(live))
        assert enabled["osc_ready"] is True, sorted(enabled.items())
        assert enabled["interface_ready"] is True
        assert enabled["session_preferences"] is False
        assert enabled["preferences_file"] == str(live.config)
        assert "MASTER_VOLUME_ABSOLUTE" in enabled["observed"]
        assert 0 < enabled["waited_seconds"] <= monotonic() - begun
        assert exited(started[0], 20), "Hydrogen ignored the OSC QUIT action."
        # These preferences have OSC off: the launch enables it in a copy.
        session = asyncio.run(launch_then_quit(silent))
        assert session["osc_ready"] is True, sorted(session.items())
        assert session["interface_ready"] is True
        assert session["session_preferences"] is True
        assert Path(session["preferences_file"]).parent == (
            silent.roots["projects"] / ".hydrogen-mcp"
        )
        assert "MASTER_VOLUME_ABSOLUTE" in session["observed"]
        assert silent.config.read_bytes() == untouched
        assert exited(started[1], 20), "The session instance ignored OSC QUIT."
        # Without the copy, Hydrogen starts with OSC off and says why.
        disabled = asyncio.run(launch_then_quit(silent, enable_osc=False))
        assert disabled["osc_ready"] is False
        assert disabled["interface_ready"] is True
        assert disabled["session_preferences"] is False
        assert "OSC support is off" in disabled["osc_hint"]
        assert disabled["observed"] == {}
        assert not exited(started[2], 2)
    finally:
        for pid in started:
            stop(pid)


@needs_osc
def test_native_live_osc_save_patterns_and_desktop(tmp_path: Path) -> None:
    settings = disposable_profile(tmp_path)
    started: list[int] = []

    async def user_flow() -> None:
        async with Client(create_server(settings)) as client:
            await call(
                client,
                "hydrogen_edit_song",
                source={"scope": "factory", "path": DEMO},
                output="groove.h2song",
                edit={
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
                },
            )
            launched = await call(
                client,
                "hydrogen_launch",
                song={"scope": "factory", "path": DEMO},
                wait_seconds=STARTUP_SECONDS,
            )
            started.append(launched["launcher_pid"])
            assert launched["osc_ready"] is True, sorted(launched.items())
            assert launched["interface_ready"] is True, sorted(launched.items())
            with pytest.raises(ToolError, match="already answers on OSC port"):
                await call(client, "hydrogen_launch", wait_seconds=0)

            groove = {"path": "groove.h2song"}
            await call(client, "hydrogen_open_song", source=groove)
            await call(client, "hydrogen_live", action="BPM", values=[104])
            await call(
                client, "hydrogen_live", action="MASTER_VOLUME_ABSOLUTE", values=[0.625]
            )
            status = await call(client, "hydrogen_status")
            assert "hint" not in status["osc"]
            assert status["osc"]["observed"]["MASTER_VOLUME_ABSOLUTE"] == pytest.approx(
                0.625
            )
            saved = await call(
                client, "hydrogen_save_as", output="live-snapshot.h2song"
            )
            assert saved["delivery"] == "verified_file"
            mix = await call(
                client,
                "hydrogen_read_song",
                source={"path": "live-snapshot.h2song"},
                pattern="Beat",
            )
            assert mix["name"] == "Native test groove"
            assert mix["bpm"] == "104"
            assert mix["selected_pattern"]["note_count"] == 2
            # Hydrogen saves pan as a left and right pair. The GM demo pans the stick left.
            assert [item["pan"] for item in mix["instruments"][:2]] == ["0", "-0.3"]
            await call(
                client, "hydrogen_live", action="MASTER_VOLUME_RELATIVE", values=[0]
            )
            await call(client, "hydrogen_save_as", output="volume-reset.h2song")
            volume_reset = await call(
                client, "hydrogen_read_song", source={"path": "volume-reset.h2song"}
            )
            assert volume_reset["volume"] == "0"
            await call(
                client,
                "hydrogen_write_pattern",
                output="bridge.h2pattern",
                drumkit="GMRockKit",
                pattern={"name": "Bridge", "notes": [{"instrument": 0, "position": 0}]},
            )
            await call(
                client, "hydrogen_open_pattern", source={"path": "bridge.h2pattern"}
            )
            await call(client, "hydrogen_save_as", output="with-bridge.h2song")
            imported = await call(
                client,
                "hydrogen_read_song",
                source={"path": "with-bridge.h2song"},
                pattern="Bridge",
            )
            assert imported["selected_pattern"]["note_count"] == 1
            if sys.platform != "win32":
                return
            windows = await call(client, "hydrogen_desktop_windows")
            main = next(
                item
                for item in windows["result"]
                if "Native test groove" in item["title"]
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
            for _ in range(40):
                windows = await call(client, "hydrogen_desktop_windows")
                if any(
                    item["pid"] == main["pid"]
                    and "preferences" in item["title"].lower()
                    for item in windows["result"]
                ):
                    break
                await asyncio.sleep(0.1)
            else:
                pytest.fail(
                    "Hydrogen did not open Preferences from the desktop shortcut."
                )

    try:
        asyncio.run(user_flow())
    finally:
        for pid in started:
            stop(pid)


@needs_cli
def test_native_render_and_drumkit_archives(tmp_path: Path) -> None:
    settings = workspace(tmp_path)
    projects = settings.roots["projects"]

    async def user_flow() -> None:
        async with Client(create_server(settings)) as client:
            demo = {"scope": "factory", "path": DEMO}
            await call(client, "hydrogen_render", source=demo, output="groove.wav")
            with wave.open(str(projects / "groove.wav")) as audio:
                assert audio.getframerate() == 44_100
                assert audio.getnframes() > 44_100
                assert any(audio.readframes(audio.getnframes()))
            checked = await call(client, "hydrogen_validate_drumkit", source=GM_KIT)
            assert checked["valid"] is True
            exported = await call(
                client, "hydrogen_export_drumkit", source=GM_KIT, output="kit.h2drumkit"
            )
            assert exported["bytes"] > 0
            await call(
                client,
                "hydrogen_import_drumkit",
                source={"path": "kit.h2drumkit"},
                destination="projects",
                folder="Imported Kit",
            )
            imported_kit = projects / "drumkits" / "Imported Kit"
            assert (imported_kit / "drumkit.xml").is_file()
            assert list(imported_kit.glob("*.wav"))
            await call(
                client,
                "hydrogen_import_drumkit",
                source=GM_KIT,
                destination="projects",
                folder="Upgraded Kit",
                upgrade=True,
            )
            assert (projects / "drumkits" / "Upgraded Kit" / "drumkit.xml").is_file()

    asyncio.run(user_flow())


@needs_cli
def test_native_blank_song_with_drumkit_and_midi_round_trip(tmp_path: Path) -> None:
    settings = workspace(tmp_path)
    projects = settings.roots["projects"]

    async def user_flow() -> None:
        async with Client(create_server(settings)) as client:
            hits = [{"instrument": 0, "position": tick} for tick in (0, 48, 96, 144)]
            made = await call(
                client,
                "hydrogen_edit_song",
                output="kit.h2song",
                edit={
                    "bpm": 120,
                    "drumkit": TR808,
                    "patterns": [{"name": "Four", "notes": hits}],
                    "arrangement": [["Four"], ["Four"]],
                },
            )
            assert made["instrument_count"] == 16
            song = {"path": "kit.h2song"}
            await call(
                client, "hydrogen_render", source=song, output="kit.wav", bit_depth=24
            )
            with wave.open(str(projects / "kit.wav")) as audio:
                frames = audio.getnframes()
                assert audio.getsampwidth() == 3
            # Two bars at 120 BPM last four seconds before the final note rings out.
            assert frames >= 4 * 44_100
            measured = await call(
                client, "hydrogen_read_audio", source={"path": "kit.wav"}
            )
            assert (measured["frames"], measured["bit_depth"]) == (frames, 24)
            assert (measured["channels"], measured["sample_rate"]) == (2, 44_100)
            assert measured["silent"] is False
            assert 0.05 < measured["peak"] <= 1
            await call(client, "hydrogen_export_midi", source=song, output="kit.mid")
            report = await call(
                client,
                "hydrogen_import_midi",
                source={"path": "kit.mid"},
                output="imported.h2song",
                drumkit=TR808,
            )
            assert (report["bars"], report["patterns"], report["notes"]) == (2, 1, 8)
            assert report["unmapped_notes"] == {}
            await call(
                client,
                "hydrogen_render",
                source={"path": "imported.h2song"},
                output="in.wav",
            )
            imported = await call(
                client, "hydrogen_read_audio", source={"path": "in.wav"}
            )
            assert imported["silent"] is False
            assert imported["frames"] == frames

    asyncio.run(user_flow())


@needs_cli
def test_native_every_render_format_reports_its_length(tmp_path: Path) -> None:
    settings = workspace(tmp_path)
    projects = settings.roots["projects"]
    tone(projects / "source.wav", 440, frames=2205)
    always = {
        "wav": ("wav", "pcm"),
        "w64": ("wave64", "pcm"),
        "aiff": ("aiff", "pcm"),
        "aif": ("aiff", "pcm"),
        "au": ("au", "pcm"),
        "caf": ("caf", "pcm"),
        "flac": ("flac", "flac"),
        "ogg": ("ogg", "vorbis"),
    }
    # Hydrogen needs a libsndfile with these codecs. The Windows build has them.
    by_build = {"mp3": ("mp3", "mp3"), "opus": ("ogg", "opus")}

    async def user_flow() -> None:
        async with Client(create_server(settings)) as client:
            await call(
                client,
                "hydrogen_edit_song",
                output="tone.h2song",
                edit={
                    "bpm": 240,
                    "sample_instruments": [
                        {
                            "id": 0,
                            "name": "Tone",
                            "layers": [{"sample": {"path": "source.wav"}}],
                        }
                    ],
                    "patterns": [
                        {
                            "name": "A",
                            "size": 48,
                            "notes": [{"instrument": 0, "position": 0}],
                        }
                    ],
                    "arrangement": [["A"]],
                },
            )
            song = {"path": "tone.h2song"}
            lengths: dict[int, int] = {}
            for rate in (44_100, 48_000):
                name = f"reference-{rate}.wav"
                await call(
                    client,
                    "hydrogen_render",
                    source=song,
                    output=name,
                    sample_rate=rate,
                )
                with wave.open(str(projects / name)) as audio:
                    lengths[rate] = audio.getnframes()
            reference = await call(
                client, "hydrogen_read_audio", source={"path": "reference-44100.wav"}
            )
            assert reference["silent"] is False
            for extension, (kind, encoding) in {**always, **by_build}.items():
                rate = 48_000 if extension == "opus" else 44_100
                name = f"tone.{extension}"
                failure: str | None = None
                try:
                    await call(
                        client,
                        "hydrogen_render",
                        source=song,
                        output=name,
                        sample_rate=rate,
                    )
                except ToolError as error:
                    failure = str(error)
                if failure is not None:
                    # Only a missing codec may fail, and never on the Windows build.
                    assert extension in by_build, (extension, failure)
                    assert sys.platform != "win32", (extension, failure)
                    assert re.search(CODEC_FAILURE, failure), failure
                    continue
                found = await call(client, "hydrogen_read_audio", source={"path": name})
                assert (found["format"], found["encoding"]) == (kind, encoding), name
                assert (found["channels"], found["sample_rate"]) == (2, rate), name
                assert found["frames"] == lengths[rate], name
                if encoding == "pcm":
                    assert found["peak"] == reference["peak"], name
            await call(
                client,
                "hydrogen_render",
                source=song,
                output="tone.voc",
                bit_depth=8,
            )
            voice = await call(
                client, "hydrogen_read_audio", source={"path": "tone.voc"}
            )
            assert (voice["format"], voice["bit_depth"]) == ("voc", 8)
            assert voice["frames"] == lengths[44_100]
            # VOC stores its rate as a divisor, so 44100 Hz comes back within 0.1 percent.
            assert voice["sample_rate"] == pytest.approx(44_100, rel=0.001)

    asyncio.run(user_flow())


@needs_cli
def test_native_drumkit_from_song_instruments(tmp_path: Path) -> None:
    settings = workspace(tmp_path)
    projects = settings.roots["projects"]
    tone(projects / "low.wav", 110)
    tone(projects / "high.wav", 880)

    async def user_flow() -> None:
        async with Client(create_server(settings)) as client:
            await call(
                client,
                "hydrogen_edit_song",
                output="samples.h2song",
                edit={
                    "sample_instruments": [
                        {
                            "id": 0,
                            "name": "Low",
                            "layers": [
                                {"sample": {"path": "low.wav"}, "region": {"end": 2000}}
                            ],
                        },
                        {
                            "id": 1,
                            "name": "High",
                            "pan": 0.5,
                            "layers": [
                                {"sample": {"path": "high.wav"}, "max_velocity": 0.5},
                                {"sample": {"path": "low.wav"}, "min_velocity": 0.5},
                            ],
                        },
                    ]
                },
            )
            made = await call(
                client,
                "hydrogen_create_drumkit",
                source={"path": "samples.h2song"},
                name="Tone Kit",
                destination="projects",
                author="Tester",
                license="CC0",
            )
            assert made["drumkit"] == {
                "scope": "projects",
                "path": "drumkits/Tone Kit/drumkit.xml",
            }
            assert (made["instruments"], made["samples"]) == (2, 2)
            folder = projects / "drumkits" / "Tone Kit"
            assert sorted(path.name for path in folder.iterdir()) == [
                "drumkit.xml",
                "high.wav",
                "low.wav",
            ]
            assert (folder / "low.wav").read_bytes() == (
                projects / "low.wav"
            ).read_bytes()
            checked = await call(
                client, "hydrogen_validate_drumkit", source=made["drumkit"]
            )
            assert checked["valid"] is True
            kit = await call(client, "hydrogen_read_drumkit", source=made["drumkit"])
            assert (kit["name"], kit["author"], kit["license"]) == (
                "Tone Kit",
                "Tester",
                "CC0",
            )
            assert [
                (item["id"], item["name"], item["midiOutNote"])
                for item in kit["instruments"]
            ] == [("0", "Low", "36"), ("1", "High", "37")]
            high = await call(
                client, "hydrogen_read_instrument", source=made["drumkit"], instrument=1
            )
            assert high["pan"] == "0.5"
            assert [layer["filename"] for layer in high["components"][0]["layers"]] == [
                "high.wav",
                "low.wav",
            ]
            await call(
                client,
                "hydrogen_edit_song",
                output="uses-kit.h2song",
                edit={
                    "drumkit": made["drumkit"],
                    "patterns": [
                        {
                            "name": "A",
                            "notes": [
                                {"instrument": 0, "position": 0},
                                {"instrument": 1, "position": 96},
                            ],
                        }
                    ],
                    "arrangement": [["A"]],
                },
            )
            await call(
                client,
                "hydrogen_render",
                source={"path": "uses-kit.h2song"},
                output="uses-kit.wav",
            )
            audio = await call(
                client, "hydrogen_read_audio", source={"path": "uses-kit.wav"}
            )
            assert audio["silent"] is False
            with pytest.raises(ToolError, match="already exists"):
                await call(
                    client,
                    "hydrogen_create_drumkit",
                    source={"path": "samples.h2song"},
                    name="Tone Kit",
                    destination="projects",
                )
            # The same kit with one sample behind ./ and the other in a folder.
            nested = projects / "drumkits" / "Nested Kit"
            shutil.copytree(folder, nested)
            (nested / "sub").mkdir()
            (nested / "high.wav").rename(nested / "sub" / "high.wav")
            manifest = nested / "drumkit.xml"
            manifest.write_text(
                manifest.read_text(encoding="utf-8")
                .replace("<filename>low.wav", "<filename>./low.wav")
                .replace("<filename>high.wav", "<filename>sub/high.wav"),
                encoding="utf-8",
            )
            # A soft note on the second instrument plays its first layer, high.wav.
            for instrument, velocity in ((0, 0.8), (1, 0.3)):
                name = f"nested-{instrument}"
                await call(
                    client,
                    "hydrogen_edit_song",
                    output=f"{name}.h2song",
                    edit={
                        "drumkit": {
                            "scope": "projects",
                            "path": "drumkits/Nested Kit/drumkit.xml",
                        },
                        "patterns": [
                            {
                                "name": "A",
                                "notes": [
                                    {
                                        "instrument": instrument,
                                        "position": 0,
                                        "velocity": velocity,
                                    }
                                ],
                            }
                        ],
                        "arrangement": [["A"]],
                    },
                )
                await call(
                    client,
                    "hydrogen_render",
                    source={"path": f"{name}.h2song"},
                    output=f"{name}.wav",
                )
                heard = await call(
                    client, "hydrogen_read_audio", source={"path": f"{name}.wav"}
                )
                assert heard["silent"] is False, name
            part = await call(
                client,
                "hydrogen_create_drumkit",
                source={"scope": "factory", "path": DEMO},
                name="Two Drums",
                destination="projects",
                instruments=[0, 2],
            )
            assert (part["instruments"], part["samples"]) == (2, 10)

    asyncio.run(user_flow())


@needs_cli
def test_native_sample_copy_and_stem_isolation(tmp_path: Path) -> None:
    settings = workspace(tmp_path)
    projects = settings.roots["projects"]
    sample_rate = 44_100
    sample = projects / "test tone.wav"
    with wave.open(str(sample), "wb") as wav:
        wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wav.writeframes(array("h", [12_000, -12_000] * 2000).tobytes())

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
            await call(
                client,
                "hydrogen_edit_song",
                source={"scope": "factory", "path": DEMO},
                output="test.h2song",
                edit={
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
            )
            await call(
                client,
                "hydrogen_edit_song",
                source={"path": "test.h2song"},
                output="sub/replicated.h2song",
                edit={},
            )
            copy = {"path": "sub/replicated.h2song"}
            layer = await call(
                client, "hydrogen_read_instrument", source=copy, instrument=86
            )
            assert layer["components"][0]["layers"][0]["startframe"] == "0"
            await call(
                client,
                "hydrogen_render",
                source=copy,
                output="copy.flac",
                compression=0.4,
                interpolation=3,
            )
            assert (projects / "copy.flac").read_bytes()[:4] == b"fLaC"
            exported = await call(
                client,
                "hydrogen_render_stems",
                source=copy,
                output_folder="Stems",
                instruments=[86, 87],
                bit_depth=16,
            )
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


@pytest.mark.skipif(os.name != "nt", reason="Desktop capture is a Windows feature.")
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
