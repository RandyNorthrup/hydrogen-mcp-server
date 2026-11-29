# Security policy

## Supported versions

Security fixes go into the latest release on [PyPI](https://pypi.org/project/hydrogen-mcp-server/).

## Report a vulnerability

Report a vulnerability privately through [GitHub security advisories](https://github.com/RandyNorthrup/hydrogen-mcp-server/security/advisories/new). Do not open a public issue for it.

Include the server version from `hydrogen-mcp-server --version`, your operating system, the tool call or file that triggers the problem, and what an attacker gains. You get a first answer within seven days.

## Scope

The server runs on your machine over stdio and reads and writes inside three configured folders. Reports about reading or writing outside those folders, running a program other than the configured Hydrogen executables, or hanging the server with a crafted file are in scope. The desktop tools drive Hydrogen's own windows by design, and Hydrogen itself resolves sample paths inside songs and drumkits.
