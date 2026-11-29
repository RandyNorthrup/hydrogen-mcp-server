# Hydrogen MCP project brief

## Product

Provide a local Model Context Protocol server for the Hydrogen 1.2.7 drum machine. A musician or producer can ask an MCP client to control an open Hydrogen session, compose and inspect sequencer files, work with the sound library, convert MIDI files, and render and check audio.

## Acceptance

- An MCP client can discover tools and call them over stdio.
- Live controls use the OSC endpoints implemented by the installed Hydrogen version. Feedback and on-disk verification are reported where available.
- The client can open Hydrogen and learn when it answers and when its interface is ready. A missing OSC setup is named in the tool result.
- The client can build a song from a template or from nothing with any installed drumkit, edit patterns and notes, arrange patterns, create a playlist, and render a standard audio file using Hydrogen.
- The client can build layered sample instruments, turn song instruments into a drumkit, export independent stems and interact with the Windows Hydrogen desktop for GUI-only features.
- The client can convert a Standard MIDI File into a song and a song into a Standard MIDI File, with one note mapping for both directions.
- The client can read the length, format and level of the audio files Hydrogen renders.
- Editing a song as a file produces a new project by default. Installed factory assets are read-only through the server.
- One command installs and starts the server from a released wheel in any MCP client.

## Decisions

| Decision | Status | Evidence or reason |
| --- | --- | --- |
| Python and FastMCP | Confirmed | Requested by the project owner. |
| Hydrogen means the drum machine | Assumed | Hydrogen 1.2.7 is installed and has a local user profile. |
| Local, single-user installation and stdio | Assumed | Matches the existing setup and keeps control on the same machine. |
| File access uses project, user-library and factory-library roots | Assumed | Project output is configurable. Factory files are available as templates. |
| Public distribution | Confirmed | The source is on GitHub under the MIT License. Tagged releases publish to PyPI through trusted publishing, so `uvx hydrogen-mcp-server` installs and starts the server. The GitHub release carries the same files. |
| Server hosting, signing, telemetry and shared accounts | N/A | An MCP client launches the server locally and supplies the user interface. |
| Windows, Linux and macOS | Confirmed | CI runs the native suite against the official Hydrogen 1.2.7 packages on Linux and macOS. The Windows suite runs on the owner's machine. The official macOS app is built without OSC and without `h2cli`, so live control and the tools that render or validate need a Hydrogen build that includes them. |
| GUI-only automation | Implemented on Windows | The server targets Hydrogen windows by process ownership and exposes capture, pointer and keyboard input. |
| OSC setup for launched instances | Confirmed | `hydrogen_launch` starts Hydrogen from a copy of the preferences with OSC enabled when the saved ones have it off. The copy lives in the projects root, so the server writes nothing outside its declared roots. |
| MIDI export semantics | Confirmed | The exporter follows Hydrogen's own MIDI writer for pitch, channel, note length and timing, and adds time signatures, markers and virtual patterns. |

The project owner controls the local MCP client and Hydrogen installation. Remote access requires a separate scope decision.
