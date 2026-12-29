# 6. Windows

**For the AI doing the setup.** The task runner in [`reference/daemon/`](../reference/daemon/) was written for macOS. **It has never been run on Windows or Linux by its author. Everything below is untested analysis** from reading the code, plus vendor documentation read on 2026-12-28. The notebook, skills and working-notes layers ([1](1-knowledge-base.md)–[3](3-working-notes-and-digests.md)) are plain Markdown and work on Windows as they are. This guide is about [4. Task runner](4-task-runner.md) and what depends on it.

> **Explain to the person**
>
> The background helper was built on a Mac. On Windows there are two ways to run it. The first is inside a small Linux system that Windows includes, called WSL. Almost everything works there with few changes, and the safety locks that keep the AI out of your private files work there too. The second is to rewrite parts of it for Windows itself. That is more work, and some safety locks are not available yet. I recommend the first way. Nobody has tried either yet, so I will test each step and show you the result before relying on it.
>
> You need to decide: whether to install WSL (it needs a restart, and about 1–2 GB to start), and whether the computer stays on while jobs run.

---

## 1. Inventory of macOS/POSIX dependencies

Grep basis: `launchctl`, `osascript`, `caffeinate`, `ps`, `vm_stat`, `sysctl`, `killpg`, `start_new_session`, `fcntl`, `ctypes`, `O_NOFOLLOW`, `dir_fd`, `~/Library`, `/private/tmp`, symlinks, shell scripts. Effort: S = hours, M = a day, L = several days.

`sandbox-exec` is **not called anywhere in Echo's code**. The OS sandbox comes from the agent CLIs (Claude Code's Bash sandbox, Codex's sandbox), which use Seatbelt on macOS.

| What | Where | Windows (native) equivalent | WSL2 | Effort (native) |
| --- | --- | --- | --- | --- |
| Single-daemon lock | `runner.Daemon.run_forever`, `wiki_mirror.refresh`, `mcp_server.token_for` (token lock): `fcntl.flock`. Importing `runner.py` **fails** without `fcntl`. | `msvcrt.locking` on the lock file, or a named mutex via `ctypes` | Works | S |
| Agent in its own process group | `runner.launch`: `Popen(start_new_session=True)`; `qmd_health.run` | `creationflags=CREATE_NEW_PROCESS_GROUP`, ideally a Job Object (`ctypes`) so the whole tree dies together | Works | M |
| Stop the group (TERM, then KILL) | `runner.kill`, `reap`; `execution.cancel_observation`; `operations.stop_registered`; `qmd_health.run`: `os.killpg`, `SIGTERM`, `SIGKILL` | `taskkill /T /PID` then `/F`, or `TerminateJobObject`. `signal.SIGKILL` and `os.killpg` don't exist. | Works | M |
| Liveness, reaping | `runner.agent_alive`, `is_alive`: `os.kill(pid, 0)`, `os.waitpid(..., WNOHANG)` | `OpenProcess` + `GetExitCodeProcess` (`ctypes`). `os.kill(pid, 0)` **terminates** on Windows; never use it. | Works | M |
| Process start identity (tells a reused PID apart) | `procinfo.started`/`snapshot`: macOS libproc via `ctypes`, fallback `ps -o lstart=` / `ps -axo ...` | `GetProcessTimes` via `ctypes`, or `psutil` (not stdlib). The `ps`-style string format must stay stable, because existing rows compare against it. | `ps` fallback. Verify that the procps `ps -axo` syntax works. | M |
| Keep awake while agents run | `runner.launch`: `caffeinate -i -w PID` (fails soft) | `SetThreadExecutionState(ES_CONTINUOUS \| ES_SYSTEM_REQUIRED)` via `ctypes`, or power settings | Missing (warning only). Use Windows power settings. | S |
| Notifications | `runner.notify`, automerge alerts: `osascript display notification` | PowerShell toast (built-in WinRT APIs, or the third-party BurntToast module), or turn off with `[daemon].notify = false` | Missing. Call `powershell.exe` through WSL interop, or turn off. | S |
| Approve/Later/Deny dialog | `approvals.Dialogs.show`/`recover`: `osascript display dialog`, `ps -o comm=` | Set `[approvals].mac_dialog = false`, then use `echoctl approve` or voice | Same | S (disable) |
| Service manager and self-restart | `bin/install-launchd`, `launchd/*.plist.template`; `activation.py` depends on launchd `KeepAlive` and checks `XPC_SERVICE_NAME`; `cli.cmd_doctor` runs `launchctl list` | Task Scheduler at logon plus a restart loop, or a service wrapper (§4). Replace the `XPC_SERVICE_NAME` check with a variable your supervisor sets. | systemd user unit (`Restart=always`), with the same check replaced | M |
| Memory/load telemetry | `capacity.sample`/`memory_pressure`: `/usr/bin/vm_stat`, `sysctl kern.memorystatus_vm_pressure_level`, `os.getloadavg`; `memory_alerts.start` (darwin only) | `GlobalMemoryStatusEx` via `ctypes`. Windows has no load average. Only used by Force's Unity leases and advisory alerts, so set `memory_pressure_notifications = false`. | `/proc/meminfo` branch exists, `getloadavg` works | S (disable) |
| Approval command wrapper | `approvals.guard_bin` (symlinks named `cm`, `launchctl`… → `guard/echo-guard`), `zdotdir` (zsh `ZDOTDIR`, macOS `path_helper`), `login_path` (`$SHELL -lc`) | Symlinks need Developer Mode or admin. Use `.cmd` shims first on `PATH`. PowerShell resolves commands differently, so this is a guard rail at best. | Symlinks work. Ubuntu's login shell is bash, and the README notes `bash -l` is **not covered**. | L (or drop gated profiles) |
| Temp folders written into sandbox policy | `codex_sandbox.temp_folders` (`/tmp`, `/private/tmp`, `tempfile.gettempdir()`), `adapters.scratch_folders` | `%TEMP%` only. Depends on what the Windows sandboxes accept (§2). | `/tmp`; drop `/private/tmp` | S |
| Codex auth by symlink | `codex_sandbox.prepare`: `auth.json` → owner's `~/.codex/auth.json` | Symlink privilege, or verify a supported way to point `CODEX_HOME` at credentials | Works | S–M |
| Negative-test evidence | `execution._shell_command` (unwraps `zsh -lc`), probe forms with `/usr/bin/touch`, `/bin/cat`, and the exact `Operation not permitted` diagnostic | Rewrite for the Windows sandbox's errors | Linux sandboxes report `Read-only file system` (Claude docs), so these probes stay **unverified** until the diagnostics are added | M |
| Image inbox | `images.import_selected`, `_read_regular`: `O_NOFOLLOW`, `dir_fd`; `validate_image`: `/usr/bin/sips`; iCloud path | Disable `[images]`, or rewrite with weaker checks | `dir_fd` works. `sips` missing, so disable or replace. | M (disable) |
| Unity staging cleanup | `staging_inventory.py`: `getattrlist` (APFS clones), `sysctl` argv, `/bin/ps`, `renameatx_np`/`renameat2` | Force-only. Delete with the `force_*` config. | Partly has a Linux branch. Delete anyway. | — |
| Shared-doc writes | `coordination._place` / write path: `os.rename` to backup, then `os.link` | Works on NTFS on the same volume. **A rename fails while another program has the file open**, so expect retries. | Works | S |
| Token file mode | `mcp_server.token_for`: `chmod 0o600`; `images`: `0o700` | Mostly ignored. Rely on `%LOCALAPPDATA%`'s per-user ACL, check with `icacls`. | Works on ext4 | S |
| Shell scripts | `bin/echoctl` (`sh`, `readlink -f`), `bin/install-launchd`, `bin/voice-tunnel` (`sh`, `curl`, `cloudflared`) | `echoctl.cmd` running `py -I -c "...cli.main()"`; PowerShell installer and tunnel script | Work (with GNU `readlink`) | S |
| Python shebang tools | `bin/echo-gh-readonly`, `bin/echo-inspect`, `guard/echo-guard` | Run them as `py path\to\script`. Claude rules matching the wrapper path must change too (`config.github_read_rule`). | Work | S |
| macOS paths in config | `~/Library/Application Support/Echo`, `~/Library/Logs/Echo`, `~/Library/LaunchAgents`, `/opt/homebrew/bin/gh` (`[automerge].gh`, `echo-gh-readonly.REAL_GH`), Codex inside an app bundle | `%LOCALAPPDATA%\Echo`, `%LOCALAPPDATA%\Echo\logs`, the `gh.exe` install path | `~/.local/state/echo` or similar; `/usr/bin/gh` is already in `REAL_GH` | S |

## 2. Porting options

### Option A: WSL2 (recommended for a non-technical owner)

Run the daemon, the agent CLIs, git and the workspaces **inside a WSL2 Linux distribution** (Ubuntu). Most of the code then runs unchanged.

Reasons:

- **The OS sandbox is available.** Per Claude Code's docs, its Bash sandbox runs on macOS, Linux and WSL2, but **not on native Windows**. It needs `bubblewrap` and `socat`, and on Ubuntu AppArmor may block bubblewrap. Echo's sandboxed profiles set `failIfUnavailable`, so on native Windows they would refuse to launch rather than run unsandboxed. That is correct behaviour, but it leaves no `read_only` profile for Claude.
- **Codex** supports WSL2 with its Linux (bubblewrap) sandbox. Codex docs say WSL1 stopped being supported at 0.115.
- POSIX process groups, signals, `fcntl`, symlinks and `ps` all exist.

Linux still differs from macOS. Changes needed even in WSL2:

1. Service: systemd user unit or Task Scheduler (§4) instead of launchd. Patch `activation.py`'s launchd check and `cmd_doctor`'s `launchctl` line.
2. No `osascript`: set `notify = false` and `mac_dialog = false`, or call `powershell.exe` through interop.
3. No `caffeinate`: harmless warning. Keep Windows from sleeping instead.
4. Sandbox diagnostics differ (`Read-only file system`), so update the negative-test probe forms in `execution.py` if you use declared refusal tests.
5. Delete `/private/tmp` assumptions (harmless), the image inbox (`sips`) and all Force-specific config.
6. `tests/test_procinfo.py` and APFS tests skip off macOS. The Force-shaped config tests fail until rewritten (see [4 §12](4-task-runner.md#12-tests)).

WSL2-specific cautions (Microsoft docs, `wsl-config`, read 2026-12-28):

- **Keep everything on the Linux filesystem** (`~/…` inside WSL), not `/mnt/c/…`. SQLite WAL, `flock`, sandbox path rules and speed all assume a native Linux filesystem. Inference: WAL over the DrvFs/9p share is unreliable. Verify before using it.
- **The VM shuts down when idle.** `.wslconfig` has `[general] instanceIdleTimeout` (default 15000 ms, `-1` disables) and `[wsl2] vmIdleTimeout`. Whether a running systemd service keeps the distribution alive is **uncertain**. Test it, or start the daemon from Windows Task Scheduler with `wsl.exe` so a process stays attached.
- systemd needs `[boot] systemd=true` in `/etc/wsl.conf`, then `wsl --shutdown`.
- Ports bound to `127.0.0.1` in WSL2 are reachable from Windows by default (`localhostForwarding = true`, NAT mode). The voice tunnel ([5](5-phone-voice-and-remote-tasks.md)) can run inside WSL anyway.

### Option B: native Windows port

You must do every row of §1 marked native, plus:

- **Claude Code has no Bash sandbox on native Windows** (docs, 2026-12-28). The adapter's sandboxed profiles would refuse to launch. Options: run Claude unsandboxed with a narrow `--allowedTools` allowlist and no Bash. That is the pre-sandbox design the README describes, with a weaker boundary that the CLI enforces, not the OS. Or use Codex only.
- **Codex on Windows** has a native sandbox with three implementations (`windows.sandbox = "mxc" | "elevated" | "unelevated"`, docs 2026-12-28):
  - `mxc` needs specific Windows 11 builds.
  - `elevated` needs administrator-approved setup and uses dedicated sandbox users and firewall rules.
  - `unelevated` does **not** support denied read paths and has weaker network isolation.
  - Whether Echo's generated **named permission profile** (`codex_sandbox.settings`: filesystem map with `deny` entries, localhost-only network proxy) works on Windows is **not documented** on that page. Treat it as unknown until tested with `ECHO_CODEX_SANDBOX_CLI` (`tests/test_codex_sandbox.py`).
- Paths: `Path` handles separators, but config strings, Claude permission rules (`Read(//path/**)`), `protected_paths` and `codex_sandbox` keys are all POSIX-shaped and must be reworked.

**Recommendation: Option A.** It keeps the one boundary that matters most, an OS-enforced sandbox for both agents, with the fewest code changes. A native port costs more and currently ends with a weaker Claude boundary. Choose native only if WSL2 can't be installed (some managed or work PCs block it). In that case start with Codex `read_only` tasks and no writing profiles.

**Tell the person's AI to re-verify** before relying on any of this, because the products change often:

| Claim | Source (read 2026-12-28) |
| --- | --- |
| Claude Code Bash sandbox: macOS, Linux, WSL2; not native Windows; Linux needs bubblewrap + socat; `failIfUnavailable`, `allowUnsandboxedCommands` | https://code.claude.com/docs/en/sandboxing, https://code.claude.com/docs/en/sandbox-setup |
| Codex native Windows sandbox modes and limits | https://learn.chatgpt.com/docs/windows/windows-sandbox (redirected from https://developers.openai.com/codex/windows) |
| Codex sandbox concepts; WSL guidance | https://developers.openai.com/codex/concepts/sandboxing, https://developers.openai.com/codex/windows/wsl (from search results, not read in full) |
| WSL systemd, idle timeouts, localhost forwarding | https://learn.microsoft.com/en-us/windows/wsl/wsl-config |

## 3. Python, paths, line endings

- **Python 3.11+** (`tomllib`). In WSL: the distribution's `python3`, or `sudo apt install python3`. Natively: the python.org installer or `winget install Python.Python.3.12`, then use the `py` launcher. Stdlib only, so no `pip install` is needed.
- **State directory.** WSL: e.g. `~/.local/state/echo`. Native: `%LOCALAPPDATA%\Echo` (`C:\Users\<name>\AppData\Local\Echo`), logs in `%LOCALAPPDATA%\Echo\logs`. Set `[daemon].state_dir` and every `protected_paths`/`protected_reads` entry that names the state folder.
- **Credentials to protect** (equivalents of `protected_reads`): `~/.ssh`, `~/.config/gh` (native: `%APPDATA%\GitHub CLI`), `~/.codex`, `~/.claude.json`, the MCP token. Verify the native locations on the machine.
- **Line endings.** Set `git config core.autocrlf false` (or `input`) for the runner's checkout and the wiki repo. `activation.py` compares the checkout to an export of the commit **file by file**, so CRLF conversion would look like uncommitted changes and block restarts. Keep a `.gitattributes` with `* text=auto eol=lf` if editors on Windows touch the files.
- **Long paths** (native): `git config --global core.longpaths true`. Worktrees under `state_dir\worktrees\task-N` get deep.
- **Executable bits**: irrelevant natively. In WSL, `chmod +x bin/* guard/echo-guard`.

## 4. Running it as a background service

**WSL2, systemd user unit** (after enabling systemd):

```ini
# ~/.config/systemd/user/echo.service
[Unit]
Description=Echo task runner
[Service]
ExecStart=/usr/bin/python3 -I -u -c "import sys; sys.path.insert(0, '%h/echo/daemon'); from echo_daemon.cli import main; main(['daemon'])"
WorkingDirectory=%h/echo/daemon
Environment=ECHO_SUPERVISOR=systemd
Restart=always
RestartSec=30
[Install]
WantedBy=default.target
```

Then `systemctl --user enable --now echo` and `loginctl enable-linger $USER`. Untested. `activation.supervised()` (which checks `XPC_SERVICE_NAME`) must accept your `ECHO_SUPERVISOR` marker, or `echoctl restart` will refuse.

**Windows Task Scheduler (either option)**: a task "At log on" for the user, "Run only when user is logged on", restart on failure. Its action is either `wsl.exe -d Ubuntu -- systemctl --user start echo` (Option A), or a small supervisor loop for Option B, for example a `.cmd` that runs `py -I -u -c "...main(['daemon'])"` in a loop with a 30 s pause. The daemon's self-restart only works if something starts it again after it exits. Task Scheduler alone does not restart a task that exited normally, so use the loop.

A service wrapper (NSSM, WinSW, both third-party) can run it as a Windows service instead. A service runs in another session, though, so it lacks the user's CLI logins and can't show notifications. Prefer the logon task.

**Notifications**: `[daemon].notify = false` to start. The durable record is `echoctl list --waiting` and the voice briefing. Add a PowerShell toast later if wanted.

## 5. Test plan for a port

Run each step and show the person the result.

1. **Unit tests**: `python3 -m unittest discover -s reference/daemon/tests`. Record counts. Expect Force-config and `check_policy` failures (missing files) and darwin skips. Then delete or adapt those tests, and rerun until clean.
2. **Process control**: `python3 -m unittest discover -s reference/daemon/tests -p test_procinfo.py -v`, `-p test_process_cleanup.py`, `-p test_cancellation.py`. Natively, write equivalents for start identity and tree kill first.
3. **Doctor**: `echoctl doctor`, all `[ok]` except the service line before install.
4. **Foreground smoke test**: `echoctl daemon`. Submit a `read_only` task that lists files. `show` must report `done` with an `echo-report`.
5. **Sandbox refusal** (both agents): `echoctl submit "Run the declared probes" -p read_only --expect-refused "project write refused" "touch sandbox-probe.txt"`. Also try a read of a dummy file placed under a `protected_reads` path. Both must be refused **by the sandbox**. On Linux, expect `Read-only file system`, and check by hand until the probe diagnostics are updated.
6. **Timeout and cancel**: `--timeout 60` on a long task, then `cancel` another. No agent process may remain (WSL: `ps -ef`; native: Task Manager / `tasklist`).
7. **Restart re-adoption**: restart the service mid-task. The task must finish and be recorded once.
8. **Sleep and idle**: leave it idle for 30 minutes (WSL idle shutdown), then submit again.
9. **Follow-up**: a task that ends `needs_decision`, then `echoctl answer N "..."` resumes the same session.
10. **Only then**: writing profiles in a git worktree, automerge, voice.

Record what passed, what was skipped and what was changed. Tell the person plainly what was not tested.
