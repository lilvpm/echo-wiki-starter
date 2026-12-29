# Reference implementation: Echo's daemon

This folder is a snapshot of the real code behind Echo's task runner and phone endpoint, published so that your AI can read how each part actually works and adapt it. It is **reference material, not an installer.** Read the [build guides](../build/README.md) first; they say which parts matter for which goal and point into this code.

## What is here

| Path | What it is |
| --- | --- |
| `daemon/README.md` | The daemon's own manual (long and detailed; route by its headings) |
| `daemon/echo_daemon/` | The daemon: queue, provider adapters, permissions, review and merge, working notes, the MCP endpoint for phone/voice |
| `daemon/config/echo.toml` | The author's configuration, kept as a worked example |
| `daemon/bin/` | Command-line entry points (`echoctl`), the read-only GitHub wrapper, the quick-tunnel script, the macOS service installer |
| `daemon/guard/`, `daemon/launchd/` | Safety tripwire and the macOS service template |
| `daemon/tests/` | The test suite (Python `unittest`) |

Python standard library only. Snapshot of the author's main branch on December 28, 2026. It includes a hardening of the phone endpoint's sign-in made while preparing this kit: both forms of the connector token are compared in constant time, malformed credentials get a plain 401, and an unsafe token file (empty, short, exposed, linked or oversized) is replaced instead of trusted.

## Read this before adapting it

- **Written for one person's Mac.** It uses macOS tools (launchd, `osascript` notifications, `ps`, `vm_stat`) and relies on the sandboxes built into the Claude Code and Codex CLIs. It has never been run on Windows or Linux. See [Windows](../build/6-windows.md).
- **Contains one person's projects.** "Force" is the author's Unity game and "Force_HQ" is the author's private repository holding the wiki and this daemon. Workspaces, profiles and modules named after them (`force_*`, `unity_memory.py`, `staging_inventory.py`, `force_resources.py`) are examples of how a project with heavy builds was wired in. Delete or replace them for your own use.
- **Tests need the author's repository around them.** There the suite passes (1,026 tests, 3 skipped). In this snapshot 10 fail and 57 error, because some tests read files that were not published or the workspace folders named in the shipped config; see [4. Task runner](../build/4-task-runner.md#12-tests).
- **Some links lead nowhere.** The manual refers to `qualification/` evidence records and other internal history files that were not published.
- **Secrets are not in the code.** The phone connector's token is generated on first start and stored in the daemon's state folder, outside the repository. Never commit a token, a connector URL or a tunnel hostname to your own copy.
- **Security matters here.** This code starts AI agents with the owner's access. Anyone who can reach the endpoint with the token can start tasks. Read the [phone and voice guide](../build/5-phone-voice-and-remote-tasks.md) security section before exposing anything to the internet.
- **No warranty.** It works for its author; your setup will differ. Test on fictional material first, as the rest of this kit describes.
