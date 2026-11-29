# Changelog

## 0.3.2 — 2026-11-29

- Claim an output name with owner-only permissions on file systems without hard links. CodeQL flagged the earlier mode.
- Add CodeQL, Dependabot, dependency review, workflow audits, and a security policy to the repository.

## 0.3.1 — 2026-11-29

- Publish to PyPI, so every agent starts the server with `uvx hydrogen-mcp-server`.
- Add the `hydrogen-mcp-server` command next to `hydrogen-mcp`.
- Use full links in the README so it reads correctly on PyPI.

## 0.3.0 — 2026-11-29

### Added

- Start a song from nothing: `hydrogen_edit_song` works without a template, and the `drumkit` edit gives a song the instruments of any installed kit.
- `hydrogen_import_midi` converts Standard MIDI Files into patterns and an arrangement, with time signatures, tempo changes, markers, a pitched instrument for melodic notes, and optional note lengths.
- `hydrogen_create_drumkit` builds a validated drumkit from the instruments of a song.
- `hydrogen_read_audio` reports the length and format of every audio format Hydrogen renders, and the peak level of PCM and float files in WAV, Wave64, AIFF, AU, and CAF.
- `add_notes` and `remove_patterns` song edits, the metronome volume, and stop-note and hi-hat group settings for instruments.
- `hydrogen_launch` waits until Hydrogen answers and its interface is ready, can start it with OSC enabled from a copy of the preferences, and declines to start a second instance on an OSC port that already answers.
- `hydrogen_status` explains missing OSC feedback and reports whether the Hydrogen build has OSC. The official macOS app is built without it.
- `hydrogen-mcp --version` and `--check`, and the server version in `hydrogen_status`.
- Wheels on GitHub releases for `uvx` installs, with setup commands for Claude Code, Codex, Gemini, Grok, VS Code, Claude Desktop, and Cursor.
- Default paths for macOS, `HYDROGEN_INSTALL_DIR` for an extracted Linux AppImage, and native test runs on Linux and macOS in CI.

### Changed

- MIDI export follows Hydrogen's own exporter more closely: it writes time signatures, timeline tags as markers, and velocity automation, and it reports skipped notes. MIDI import and export share one note mapping.
- `hydrogen_read_song` reports mute, timeline, swing, humanize, metronome, playback track, velocity automation, and the drumkit folder. `hydrogen_read_instrument` also reads drumkit manifests, and `hydrogen_read_playlist` returns script paths.
- New sample instruments get the first unused MIDI output note instead of sharing note 36.
- `hydrogen_edit_song` takes `source` as an optional argument. Calls that pass it by name work as before.

### Fixed

- `hydrogen_read_song` returned no pan for songs saved by Hydrogen 1.2, which stores pan as a left and right pair.
- The server failed to start on Linux and macOS with Python 3.13.
- A note that ended on the tick where the same pitch started again could be cut off in exported MIDI files.
- MIDI files with system messages or running status after a meta event were misread.
- Drumkit archives with `./` sample names were rejected, and archives with names that differ only by case were rejected on case-sensitive file systems.
- File names such as `aux.wav` were rejected on Linux and macOS.
- Output failed on drives without hard links, such as exFAT.
- A damaged preferences file made `hydrogen_status` fail.
- Windows desktop captures were upside down, so screenshot coordinates did not match pointer commands.

## 0.2.0 — 2026-11-28

- Map all 67 Hydrogen 1.2.7 OSC action names to their MCP routes.
- Add layered sample instruments, sample region and loop edits, playback-track and velocity automation edits, and preservation of relative assets across song copies.
- Add instrument stem rendering, drumkit archive export and native renderer format and quality options.
- Add Windows desktop capture and input for Hydrogen's menus and dialogs.

## 0.1.0 — 2026-11-28

- Added the Python FastMCP server, local stdio transport, OSC control catalog and mixer feedback.
- Added project, factory and personal library discovery, native file editing and verified live save.
- Added Hydrogen CLI audio rendering, Standard MIDI File export and drumkit validation, import and upgrade.
- Added stdio, file safety, OSC wire tests and an opt-in test against the real Windows Hydrogen app.
