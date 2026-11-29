# Delivery plan

[Project brief](PROJECT_BRIEF.md)

1. Map Hydrogen 1.2.7 OSC handlers and file formats against its release source. Confirm that the local binary can render audio.
2. Implement the stdio server with workspace, personal library and factory paths. Add live OSC, native song/pattern/playlist editing and CLI rendering.
3. Verify protocol discovery and validation, file persistence and bounds, live app feedback and save behavior, and native audio output. Use disposable project and profile data for live verification.

The canonical integration contracts are the [Hydrogen 1.2.7 release source](https://github.com/hydrogen-music/hydrogen/tree/1.2.7) and [FastMCP](https://gofastmcp.com/docs/getting-started/quickstart). The local runtime is Python 3.13. Direct dependencies are pinned in `pyproject.toml` and the resolved graph is locked in `uv.lock`.

## Acceptance evidence

| Capability | Verification |
| --- | --- |
| MCP transport | The FastMCP client discovers 31 tools over stdio and exercises compose, inspect, validation, pattern, playlist and MIDI workflows. A test compares the tool list, the OSC action count and the release version with the README and changelog. The protocol suite holds 21 tests and the native suite 8. |
| Live operation | The Hydrogen 1.2.7 integration test launches the app through `hydrogen_launch`, observes real mixer feedback, changes tempo and master volume, saves a native file, and opens a standalone pattern. |
| Audio and MIDI | The integration tests render every documented format and compare each file's length with a WAV render read by Python's `wave` module. The MIDI export test compares the whole file with bytes assembled by hand. |
| Drumkits | The integration tests validate a factory kit, install a test archive, upgrade a kit into a new folder, create a kit from song instruments, and render a song that uses it. |
| Local file safety | The tests cover DTD rejection, absolute and parent path rejection, protected output, archive path and duplicate rejection, oversized audio headers and preservation of the source song. |
| Quality and dependencies | CI runs Ruff, mypy, Bandit, Deptry, Vulture, pip-audit and the wheel build, then starts the built wheel in a clean environment. Gitleaks scans staged changes. actionlint and zizmor pass on the workflows. |

### Boundary red drill

In a disposable package copy, change `if note.position >= size:` to `if note.position > size:` in `project.py`. Put the copy first on `PYTHONPATH` and run `uv run --locked pytest -q tests/test_server.py -k stdio`. The expected result is `DID NOT RAISE` on a note exactly at the pattern length. Restore the original source bytes and rerun. On November 28, the original suite passed, the modified test command exited 1 at that assertion, and the restored test passed. The test loads the production package through a real MCP subprocess.

### Narrow scanner exceptions

Bandit XML import findings are scoped to the lines importing construction, serialization or exception types. The single parser uses `DefusedXMLParser` with DTDs disallowed, and the boundary test verifies rejection. The native subprocess findings are scoped to Hydrogen's configured executable and fixed CLI options. Callers do not pass shell code or arbitrary flags. Source and output paths are resolved by the project before launching those processes.

## Platform facts

Plugin features and external MIDI and JACK hardware depend on the installed Hydrogen build and connected devices. MP3 and Opus rendering depend on the audio library of the Hydrogen build. Windows desktop input requires a visible local Hydrogen window. The official macOS app is built without OSC and without `h2cli`: its bundle holds no `liblo`, and it exits with status 1 for `--osc-port`. Live control, rendering, stems and drumkit validation, creation and archives need a Hydrogen build that includes them. The server reads OSC support from the exit status of `hydrogen --osc-port 9000 --version`. AppImage builds of Hydrogen reroute drumkit paths under `/tmp` to the system data folder, so projects on Linux belong outside `/tmp`.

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
| COVER-1 | The 1.2.7 source at `712c25f` contains 59 distinct directly registered OSC names and eight indexed patterns. The MCP catalog matches the union exactly. The live test exercised timing, mixer feedback, master volume reset, song save and pattern import against Hydrogen. The comparison was repeated on November 29 against `OscServer.cpp` of the 1.2.7 tag with the same result. |
| COVER-2 | Native tests exercised drumkit export/import/upgrade, the copy of a song with related samples, a trimmed sample and separate audio stems with audible notes in only their expected time ranges. The factory demo rendered in the ten native formats documented in the README. |
| COVER-3 | The Windows test captured the selected Hydrogen window as PNG, rejected a pointer outside its client area and opened Hydrogen Preferences with Alt+P. |
| SONG-1 | `Pressure Lock` was composed via stdio with 128 bars, 29 patterns and 13 original sample instruments. The extracted project reproduced its premaster byte for byte with Hydrogen 1.2.7. The master is stereo PCM 24-bit/44.1 kHz, 225.892 seconds, -11.98 LUFS integrated and -1.08 dBTP. |

Stem red drill on November 28, 2026 set every instrument's mute and solo flags to false in a disposable copy of `project.py`. The native stem test failed because the first stem contained the second instrument's note. The original source hash matched after restoration and the test passed. Use `HYDROGEN_NATIVE_TESTS=1` and `uv run --locked pytest -q tests/test_native.py -k stem_isolation` for the repeated check.

## Release 0.3.0: completeness, platforms and packaging

The request was a full audit: every function a user needs, everything working, accurate repository information, an easy install for every agent, and a release. Each obligation below extends the module that already owns the behavior. `audio.py` is the one new module, because reading audio containers is separate from Hydrogen's file format, CLI jobs and OSC.

| ID | Obligation and verification |
| --- | --- |
| READ-1 | Read tools report what Hydrogen saved and what edits wrote: instrument pan from the left and right pair of Hydrogen 1.2, mix settings, playback track, velocity automation, drumkit folder and playlist script paths. Verify against a song saved by Hydrogen. |
| KIT-1 | Start a song without a template and give a song the instruments of any installed drumkit. Verify that Hydrogen renders audible audio from the result. |
| KIT-2 | Create a drumkit from song instruments. Verify that Hydrogen validates the kit and renders a song that uses it. |
| MIDI-1 | Import Standard MIDI Files and share one note mapping with the exporter. Follow Hydrogen's own exporter for pitch, channel, length and timing, and add time signatures, markers and velocity automation. Verify against hand-assembled files and a round trip. |
| AUDIO-1 | Report length and format for every format Hydrogen renders, and the peak level of PCM data. Verify each format against an independent WAV reading. |
| LAUNCH-1 | `hydrogen_launch` returns when Hydrogen answers and its interface accepts actions, on every platform, and can enable OSC without changing the user's preferences file. `hydrogen_status` names the reason for missing feedback. |
| PORT-1 | The server starts and passes its protocol tests on Windows, Linux and macOS with Python 3.13 and 3.14. The native suite passes against the official Hydrogen 1.2.7 packages on each platform. |
| FILES-1 | Output works on drives without hard links, archives keep valid sample names, and file names that are only reserved on Windows work elsewhere. Existing files are never replaced. |
| REL-1 | A tagged release carries a wheel that `uvx` starts with one command. The README gives a tested setup for each agent, and a test keeps its tool list, counts and version in step with the server. |

| ID | Verified result |
| --- | --- |
| READ-1 | A song saved by Hydrogen 1.2.7 stores the demo pans 0, -0.3 and 0.3 as the pairs (1, 1), (1, 0.7) and (0.7, 1). The offline test and the live test read those pans back. The live test reads `-0.3` from a file Hydrogen wrote seconds earlier. |
| KIT-1 | A blank song with the TR808 kit rendered 4.58 seconds at -8.23 dBFS peak. The README example with the GM kit ran over stdio and rendered 4.35 seconds at -8.96 dBFS. A user-library kit with FLAC samples rendered audible audio as well. |
| KIT-2 | Hydrogen rewrote and validated the manifest of a kit made from two sample instruments, the kit folder held byte-identical samples, and a song using the kit rendered audible audio. A kit from two instruments of the GM demo carried their ten samples. |
| MIDI-1 | The export test equals a 150-byte file assembled by hand, with 3/4 and 4/4 signatures, a marker, a pitched note on channel 3 and automated velocities 127, 122, 95 and 64. The import test reads meters, keys, note lengths, markers, running status and system messages from hand-written bytes. A Hydrogen render of a re-imported export has the same frame count as the original. |
| AUDIO-1 | Renders of one song in WAV, Wave64, AIFF, AU, CAF, FLAC, Ogg Vorbis, MP3 and VOC all report the 10440 frames that Python's `wave` module reads from the WAV. Opus reports the 11464 frames of a 48 kHz WAV render. The five PCM containers report the same peak. |
| LAUNCH-1 | Hydrogen's `main.cpp` saves the preferences as its last step before it marks the interface ready, so the launch watches that file. A QUIT sent the moment the launch returns ends the app in every run. With OSC off in the saved preferences, the launch answered through a preferences copy and left the original byte for byte. A second launch on a port that already answers is refused. The launch sets the OSC port through the preferences, because a build without OSC exits on the `--osc-port` option. |
| PORT-1 | CI run 46311400339 passed all eight jobs: the protocol tests on Windows, Ubuntu and macOS with Python 3.13 and 3.14, and both native jobs. The Linux job extracts the official 1.2.7 AppImage and passes the native suite: launch, live OSC, save, render in every format, kits, MIDI and stems. The macOS job installs the official 1.2.7 app, which reports no OSC and no `h2cli`. There the launch test passes: the app starts through `hydrogen_launch`, its interface loads, and the result names the missing OSC support. The Windows native suite passes locally with 8 tests. |
| FILES-1 | With hard links disabled, a write succeeds, a second write to the same name fails, and the first file keeps its bytes. An archive with `./kick.wav` sample names unpacks. Names that differ by case are refused only where the file system merges them. |
| REL-1 | The built wheel starts in a clean environment in CI. Claude Code, Codex and Grok CLI wrote the expected configuration from the README commands, and Grok CLI started the wheel through `uvx` and completed the MCP handshake. Release workflow run 46316703997 published v0.3.0 with the wheel, the source archive and their checksums. From an empty uv cache, the README command installed the released wheel, and a stdio session through it listed 31 tools and rendered the README example to 4.35 seconds of audio. Grok CLI discovered 31 tools through the released wheel. |

### Red drills for 0.3.0

Each drill copied `src/` to a scratch folder, changed one line there, put the copy first on `PYTHONPATH` and ran the named test. Each one passed on the real source, failed with the listed diagnostic on the changed copy, and passed again afterwards. The source digest was the same before and after. Rows marked Hydrogen ran against the installed Hydrogen 1.2.7 on Windows.

| Drill | Change | Failure seen |
| --- | --- | --- |
| READ-1 pan branch | `left >= right` became `left <= right` | `'-0.428571' != '-0.3'` |
| KIT-1 namespaces | Copied kit elements kept their XML namespace | `'ns0'` found in the song |
| MIDI-1 note off | Velocity 0 counted as a note | `(4, 3, 6) == (4, 2, 5)` |
| MIDI-2 event order | Events sorted by tick only | Byte 72 of the export was `0x99`, expected `0x89` |
| MIDI-3 meter change | Meter lookup shifted by one tick | `['4/4', '3/4'] == ['3/4', '4/4']` |
| AUDIO-1 truncated data | Declared data size trusted | `2000` frames, expected `2` |
| AUDIO-2 MP3 delay | Encoder delay kept | `1800` frames, expected `1224` |
| AUDIO-3 byte order | Big-endian samples read as little-endian | AIFF peak `0.991516`, expected `0.195282` |
| PORT-1 annotations | `from __future__ import annotations` removed | `NameError: name 'Image' is not defined` |
| FILES-1 rename fallback | `rename` became `replace` | `DID NOT RAISE FileExistsError` |
| FILES-2 archive collision | Exclusive create became overwrite | `DID NOT RAISE ValueError` |
| OSC-1 hint | Port comparison disabled | Hint lacked `use OSC port 9000` |
| KIT-3 samples in folders | Kit sample names copied unchanged | Song layer read `sub/high.wav`, expected the full path. Natively, the note on that sample rendered silence |
| MIDI-4 tracks play together | Note events left in file order | A note that ends on another track kept length `-1`, expected `48` |
| AUDIO-4 MP3 checksum | Checksum bytes not skipped | The file with a checksum reported `576` frames, expected `1224` |
| KIT-1 namespaces (Hydrogen) | Copied kit elements kept their XML namespace | Hydrogen rendered 88264 frames, expected at least 176400 |
| KIT-2 sample copy (Hydrogen) | Copied samples cut to 64 bytes | Kit sample differed from its source |
| LAUNCH-1 readiness (Hydrogen) | Launch returned without waiting for the preferences save | `Hydrogen ignored the OSC QUIT action` |
| LAUNCH-2 session preferences (Hydrogen) | Preferences copy left OSC off | `osc_ready` was false |
| STEM-1 isolation (Hydrogen) | Mute and solo flags cleared | The second stem was audible where it must be silent |

### Independent review

Grok CLI reviewed the tree read-only and reported 34 findings. Confirmed findings were fixed in this release: the shared MIDI note mapping, pitched notes and lengths on import, event order, strict parsing of system messages, skipped-note reporting, duplicate pattern names, markers, `./` sample names in kits, case handling in archives, Windows device names on other platforms, the copy fallback, capped audio header reads, the missing formats in `hydrogen_read_audio`, playlist script paths, the drumkit folder in song reads, preferences parse errors and `pip-audit` in CI.

A second read-only review covered the finished diff and reported 12 findings. All were confirmed and fixed before the release: kit samples behind `./` or in folders, a sample that could take the manifest's name, containment of the session preferences folder, an unreadable note key that stopped an export, time signatures for 64th-note lengths and columns that have none, time signatures no pattern can hold, note offs on another track, MP3 files with a checksum or without a length header, and wording in the README, changelog and tool descriptions.

Findings of the first review that the Hydrogen source contradicts were not changed. Hydrogen's own exporter uses channel 10 and 12-tick notes, exports grid positions without swing, treats only `./` playback paths as song-relative, and counts virtual patterns in a column's length. A truncated song file cannot parse, so `hydrogen_save_as` cannot accept a partial write. Hydrogen 1.2.7 writes version `1.2.7`. Pattern size and octave limits match the Hydrogen editor. A UDP send to a closed port did not raise in eleven attempts on Windows. Desktop input reaching Hydrogen's dialogs, and Hydrogen resolving sample paths inside songs, are the designed behavior. Hydrogen 1.2.7 has no OSC query for tempo or transport state.

## Public repository

The public source is licensed under MIT. The `Checks` workflow runs the quality gates on Windows, the protocol tests on three platforms and the native suite on Linux and macOS. Pushing a `v` tag that matches the package version runs the `Release` workflow, which tests, builds the wheel and source archive, attaches them with checksums to the GitHub release, and publishes the same files to PyPI. PyPI trusts the `release.yml` workflow in the `pypi` environment of this repository, so no upload token exists. The native Windows suite runs on the owner's machine because it needs an interactive desktop.

The `main` branch accepts changes through pull requests whose checks pass, and refuses force pushes and deletion. Release tags cannot be moved or deleted. CodeQL runs its security and quality queries on the Python code and the workflows. Dependabot raises alerts, security fixes and weekly updates for the locked dependencies and the pinned actions. Secret scanning blocks pushes that contain a credential, pull requests get a dependency review, and `SECURITY.md` routes reports to private advisories. actionlint and zizmor check the workflows in CI.

[Banner and social preview](docs/assets/hydrogen-banner.jpg) use original artwork generated with ImageGen. The prompt called for a wide editorial product photograph of an unbranded charcoal step sequencer with mint and amber pads on a dark evergreen surface, with “Hydrogen MCP Server” and “DRUM MACHINE AUTOMATION” on the left. The exported JPEG is 1280 × 640.
