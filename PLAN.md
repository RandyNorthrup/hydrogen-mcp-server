# Delivery plan

[Project brief](PROJECT_BRIEF.md)

1. Map Hydrogen 1.2.7 OSC handlers and file formats against its release source. Confirm that the local binary can render audio.
2. Implement the stdio server with workspace, personal library and factory paths. Add live OSC, native song/pattern/playlist editing and CLI rendering.
3. Verify protocol discovery and validation, file persistence and bounds, live app feedback and save behavior, and native audio output. Use disposable project and profile data for live verification.

The canonical integration contracts are the [Hydrogen 1.2.7 release source](https://github.com/hydrogen-music/hydrogen/tree/1.2.7) and [FastMCP](https://gofastmcp.com/docs/getting-started/quickstart). The local runtime is Python 3.13. Direct dependencies are pinned in `pyproject.toml` and the resolved graph is locked in `uv.lock`.

## Acceptance evidence

| Capability | Verification |
| --- | --- |
| MCP transport | The FastMCP client discovered 22 tools over stdio and exercised compose, inspect, validation, pattern and playlist workflows. |
| Live operation | The Windows Hydrogen 1.2.7 integration test observed real mixer feedback, changed tempo and master volume, saved a native file, and opened a standalone pattern. |
| Audio and MIDI | The integration test verified a 44.1 kHz WAV with nonzero sample data. The stdio test checked the type 1 MIDI header and a known note event in the exported file. |
| Drumkits | The integration test validated a factory kit, installed a test archive in disposable project data and upgraded a kit into a new folder. |
| Local file safety | The tests cover DTD rejection, absolute and parent path rejection, protected output, archive path rejection and preservation of the source song. |
| Quality and dependencies | Ruff, mypy, Bandit, Deptry, Vulture, Gitleaks, Semgrep, pip-audit, OSV-Scanner and the wheel build were run locally. |

### Boundary red drill

In a disposable package copy, change `if note.position >= size:` to `if note.position > size:` in `project.py`. Put the copy first on `PYTHONPATH` and run `uv run --locked pytest -q tests/test_server.py -k stdio`. The expected result is `DID NOT RAISE` on a note exactly at the pattern length. Restore the original source bytes and rerun. On November 28, the original suite passed, the modified test command exited 1 at that assertion, and the restored test passed. The test loads the production package through a real MCP subprocess.

### Narrow scanner exceptions

Bandit XML import findings are scoped to the lines importing construction, serialization or exception types. The single parser uses `DefusedXMLParser` with DTDs disallowed, and the boundary test verifies rejection. The native subprocess findings are scoped to Hydrogen's configured executable and fixed CLI options. Callers do not pass shell code or arbitrary flags. Source and output paths are resolved by the project before launching those processes.

## Open verification

Windows 1.2.7 is the tested target. Linux and macOS packages and alternate Hydrogen releases need native integration runs. The automated live tests use a separate profile. The regular local profile returned OSC mixer feedback on port 9000 after its listener was recreated in Preferences. Plugin features and external MIDI/JACK hardware depend on the installed build and connected devices. Windows desktop input requires a visible local Hydrogen window.

## Coverage expansion and reference track

| ID | Obligation and verification |
| --- | --- |
| COVER-1 | Compare the OSC catalog and dedicated tools against the 1.2.7 source. Each upstream endpoint must map to an MCP route. Document the OS, session and build limits. |
| COVER-2 | Extend the native project tools for editable layered samples, portable paths, region edits and exports. Verify that Hydrogen opens or renders the generated files and that stems isolate their named instruments. |
| COVER-3 | Provide Windows desktop observation and controls for functions missing from OSC. Verify native window ownership, capture and input against a disposable app instance. |
| SONG-1 | Use the finished MCP server through stdio to assemble and render a full-length original techno arrangement. Verify the editable project reopens, audio contains the expected arrangement, and the master is free of digital clipping. |

The installed build and the official 1.2.7 source establish the coverage target. Programmatic song and render changes extend `project.py`, `native.py` and `server.py`. Windows window ownership and input use a dedicated module because OSC has no methods for desktop dialogs. The song is a user deliverable in `projects/`.

| ID | Verified result |
| --- | --- |
| COVER-1 | The 1.2.7 source at `712c25f` contains 59 distinct directly registered OSC names and eight indexed patterns. The MCP catalog matches the union exactly. The live test exercised timing, mixer feedback, master volume reset, song save and pattern import against Hydrogen. |
| COVER-2 | Native tests exercised drumkit export/import/upgrade, the copy of a song with related samples, a trimmed sample and separate audio stems with audible notes in only their expected time ranges. The factory demo rendered in the ten native formats documented in the README. |
| COVER-3 | The Windows test captured the selected Hydrogen window as PNG, rejected a pointer outside its client area and opened Hydrogen Preferences with Alt+P. |
| SONG-1 | `Pressure Lock` was composed via stdio with 128 bars, 29 patterns and 13 original sample instruments. The extracted project reproduced its premaster byte for byte with Hydrogen 1.2.7. The master is stereo PCM 24-bit/44.1 kHz, 225.892 seconds, -11.98 LUFS integrated and -1.08 dBTP. |

Stem red drill on November 28, 2026 set every instrument's mute and solo flags to false in a disposable copy of `project.py`. The native stem test failed because the first stem contained the second instrument's note. The original source hash matched after restoration and the test passed. Use `HYDROGEN_NATIVE_TESTS=1` and `uv run --locked pytest -q tests/test_native.py -k stem_isolation` for the repeated check.

## Public repository

The public source is licensed under MIT. The GitHub Actions verification workflow runs the Windows code and protocol checks. Native Hydrogen verification uses a separate local test profile because it needs the installed app and an interactive desktop.

[Banner and social preview](docs/assets/hydrogen-banner.jpg) use original artwork generated with ImageGen. The prompt called for a wide editorial product photograph of an unbranded charcoal step sequencer with mint and amber pads on a dark evergreen surface, with “Hydrogen MCP Server” and “DRUM MACHINE AUTOMATION” on the left. The exported JPEG is 1280 × 640.
