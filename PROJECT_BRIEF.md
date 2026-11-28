# Hydrogen MCP project brief

## Product

Provide a local Model Context Protocol server for the Hydrogen 1.2.7 drum machine. A musician or producer can ask an MCP client to control an open Hydrogen session, compose and inspect sequencer files, work with the sound library, and render audio.

## Acceptance

- An MCP client can discover tools and call them over stdio.
- Live controls use the OSC endpoints implemented by the installed Hydrogen version. Feedback and on-disk verification are reported where available.
- The client can build a song from a template, edit patterns and notes, arrange patterns, create a playlist, and render a standard audio file using Hydrogen.
- The client can build layered sample instruments, export independent stems and interact with the Windows Hydrogen desktop for GUI-only features.
- Editing a song as a file produces a new project by default. Installed factory assets are read-only through the server.

## Decisions

| Decision | Status | Evidence or reason |
| --- | --- | --- |
| Python and FastMCP | Confirmed | Requested by the project owner. |
| Hydrogen means the drum machine | Assumed | Hydrogen 1.2.7 is installed and has a local user profile. |
| Local, single-user Windows installation and stdio | Assumed | Matches the existing setup and keeps control on the same machine. |
| File access uses project, user-library and factory-library roots | Assumed | Project output is configurable. Factory files are available as templates. |
| Public distribution | Confirmed | The source is distributed through the public GitHub repository under the MIT License. |
| Server hosting, signing, telemetry and shared accounts | N/A | An MCP client launches the server locally and supplies the user interface. |
| Linux and macOS | Open | Paths can be configured. Certification is pending verification on those platforms. |
| GUI-only automation | Implemented on Windows | The server targets Hydrogen windows by process ownership and exposes capture, pointer and keyboard input. |

The project owner controls the local MCP client and Hydrogen installation. Remote access requires a separate scope decision.
