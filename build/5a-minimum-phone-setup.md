# 5a. Minimum phone setup

**For the AI doing the setup.** Use this guide when the person's wish is "I want to talk to my computer's AI from my phone", and they do not need the rest of Echo yet. It builds the smallest working version: one endpoint file, one worker file, a tunnel and a phone connector. You don't have to port the Mac daemon. [5. Phone, voice and remote tasks](5-phone-voice-and-remote-tasks.md) explains the full reference design and its security reasoning. Read its "Authentication" and "Security checklist" sections before exposing anything.

Status: both files were tested on macOS on 2026-12-28 with `curl` and a fake agent command. **Neither has been run on Windows. No real agent CLI was run through the worker.** Treat every Windows step below as a plan to verify, and show the person each check passing.

> **Explain to the person**
>
> We will put two small programs on your computer. The first is a "front desk" that your phone's chat app can talk to. The second is a "worker" that picks up each request and asks your computer's AI to answer it, reading your notes folder but not changing anything. Then we open a private address so your phone can reach the front desk. The address contains a password. Anyone who has it can send jobs to your computer.
>
> Decisions that are yours: which folder the AI may read; whether the computer stays awake while you're away; a temporary address (changes every restart) or a permanent one (needs a domain name); and where the address is kept secret.

## Where to run it: WSL2 or native Windows

Keep the endpoint, the worker, the agent CLI and the tunnel client **in the same environment**.

- **If WSL2 is already set up** following [6. Windows](6-windows.md) (its recommendation for the full daemon), run everything inside WSL2 and use the Linux commands. This is also the path to grow into the full daemon later. Remember WSL2's idle shutdown (guide 6, "WSL2-specific cautions").
- **Otherwise, native Windows is acceptable for this minimum.** Its read-only default for Claude does not depend on the operating-system sandbox, because it gives the agent no shell at all. Guide 6 explains that Claude Code's Bash sandbox is not available on native Windows. The Codex default relies on Codex's own Windows sandbox, which guide 6 describes but nobody has tested with this worker.

Python 3.9 or newer, standard library only. Native Windows: the python.org installer or `winget install Python.Python.3.12`, then the `py` launcher (from guide 6).

## The endpoint: `mini_mcp.py`

Three tools: `briefing`, `start_task`, `task_status`. It uses the same JSON-RPC shapes as the reference server (`handle_rpc()` in `reference/daemon/echo_daemon/mcp_server.py`). It binds to `127.0.0.1:8770` and keeps its token and task table under `%LOCALAPPDATA%\echo-mini` (Windows) or `~/.local/state/echo-mini`. `ECHO_MINI_STATE` and `ECHO_MINI_PORT` override those.

Differences from the reference, on purpose:

- **Token.** It refuses to start if the token file is empty or shorter than 32 characters. The reference repairs such a file instead. Unlike the reference, it does not lock the file or check its permissions, links or size. On Windows, mode 600 does not set ACLs, so check the folder with `icacls` (guide 5's checklist).
- **Body size.** It rejects a `Content-Length` below 0 or above 1,000,000 with `400`. A negative length passed to `rfile.read()` would block the connection thread. The reference server has neither bound: after authentication it reads whatever length the caller declares.
- **No access log.** The URL contains the token.

```python
"""Minimum Echo-style MCP endpoint: briefing, start_task, task_status.
Python 3.9+ standard library only. Binds to localhost; reach it from a phone through a tunnel."""
import json, os, secrets, sqlite3, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE = Path(os.environ.get("ECHO_MINI_STATE")
             or Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state") / "echo-mini")
HOST, PORT = "127.0.0.1", int(os.environ.get("ECHO_MINI_PORT", "8770"))
VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
BURST, WINDOW = 15, 600          # refuse more than 15 new tasks in 10 minutes (a looping assistant)
VOICE_NOTE = ("(Requested by voice; the transcription may be imperfect. If the request is "
              "ambiguous, stop and ask rather than guessing.)\n\n")
RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
TOOLS = [
    {"name": "briefing", "description": "Running, waiting and recent tasks. Call first.",
     "inputSchema": {"type": "object", "properties": {}}, "annotations": {"title": "Briefing", **RO}},
    {"name": "start_task", "description": "Queue a task for the agent on the owner's computer. "
     "Returns a task number at once; check later with task_status.",
     "inputSchema": {"type": "object", "properties": {"objective": {"type": "string"}},
                     "required": ["objective"]},
     "annotations": {"title": "Start task", "readOnlyHint": False, "destructiveHint": False,
                     "idempotentHint": False, "openWorldHint": False}},
    {"name": "task_status", "description": "Status and result of one task by number.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
     "annotations": {"title": "Task status", **RO}},
]

def load_token() -> str:
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / "mcp_token"
    if not path.exists():                      # created owner-only in one step (no chmod window)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))
    token = path.read_text().strip()
    if len(token) < 32:                        # an empty or truncated file must never mean "no password"
        raise SystemExit(f"{path} is empty or too short: delete it and start again")
    return token

def db():
    conn = sqlite3.connect(STATE / "tasks.sqlite3")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY, objective TEXT, "
                 "status TEXT DEFAULT 'queued', result TEXT, source TEXT, created_at REAL)")
    return conn

def briefing() -> str:
    with db() as c:
        rows = c.execute("SELECT id, status, substr(objective, 1, 160) AS objective, "
                         "substr(result, 1, 300) AS result FROM tasks ORDER BY id DESC LIMIT 10")
        return json.dumps([dict(r) for r in rows], indent=1)

def start_task(objective: str) -> str:
    if not objective.strip():
        raise ValueError("objective is empty")
    with db() as c:
        recent = c.execute("SELECT COUNT(*) FROM tasks WHERE source='voice' AND created_at > ?",
                           (time.time() - WINDOW,)).fetchone()[0]
        if recent >= BURST:
            raise ValueError("too many tasks in a few minutes; this looks like a loop")
        tid = c.execute("INSERT INTO tasks (objective, source, created_at) VALUES (?, 'voice', ?)",
                        (VOICE_NOTE + objective.strip(), time.time())).lastrowid
    return json.dumps({"queued": tid, "note": f"Runs in the background; check with task_status {tid}."})

def task_status(id: int) -> str:
    with db() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?", (int(id),)).fetchone()
    if not row:
        raise ValueError(f"no task #{id}")
    return json.dumps(dict(row), indent=1)

FUNCS = {"briefing": briefing, "start_task": start_task, "task_status": task_status}

def handle(msg: dict):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:                            # a notification, e.g. notifications/initialized
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        v = params.get("protocolVersion")
        return ok({"protocolVersion": v if v in VERSIONS else VERSIONS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "echo-mini", "version": "0.1"},
                   "instructions": "The owner's task runner. Start with briefing."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        fn = FUNCS.get(params.get("name"))
        if fn is None:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
        try:
            text, err = fn(**(params.get("arguments") or {})), False
        except Exception as e:                 # tool errors go back to the assistant as text
            text, err = f"Error: {e}", True
        return ok({"content": [{"type": "text", "text": text}], "isError": err})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}

def same(a: str, b: str) -> bool:              # constant time, as bytes (non-ASCII is just a mismatch)
    return secrets.compare_digest(a.encode("utf-8", "surrogateescape"), b.encode("utf-8", "surrogateescape"))

def make_handler(token: str):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):          # never write the URL (it may hold the token) to a log
            pass

        def authorized(self) -> bool:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path.startswith("/mcp/"):
                return same(path[len("/mcp/"):], token)
            return path == "/mcp" and same(self.headers.get("Authorization", ""), "Bearer " + token)

        def send(self, code, body=None):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/healthz":
                return self.send(200, {"ok": True})
            self.send(405 if self.authorized() else 401)   # no server-to-client stream

        def do_POST(self):
            if not self.authorized():
                return self.send(401, {"error": "unauthorized"})
            try:
                n = int(self.headers.get("Content-Length", 0))
                if n < 0 or n > 1_000_000:         # a negative read() waits for the connection to close
                    raise ValueError("bad length")
                payload = json.loads(self.rfile.read(n) or b"null")
            except ValueError:
                return self.send(400, {"jsonrpc": "2.0", "id": None,
                                       "error": {"code": -32700, "message": "parse error"}})
            msgs = payload if isinstance(payload, list) else [payload]
            replies = [r for r in (handle(m) for m in msgs if isinstance(m, dict)) if r]
            if not replies:
                return self.send(202)
            self.send(200, replies if isinstance(payload, list) else replies[0])
    return H

if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), make_handler(load_token()))
    print(f"MCP endpoint on http://{HOST}:{PORT}/mcp (token in {STATE / 'mcp_token'})")
    server.serve_forever()
```

## The worker: `mini_worker.py`

It polls the same SQLite table. It claims one queued row at a time (`queued` → `running`), runs one agent CLI with the objective on standard input in the notes folder, enforces a timeout, and writes `done` or `failed` plus the last 4,000 characters of output back. At start, rows left `running` by a crash are marked `failed`. Choose the agent with the first argument: `claude` (default), `codex`, or `fake` for testing. `ECHO_MINI_WORKDIR` sets the folder (default `~/EchoNotes`, which must exist). `ECHO_MINI_TIMEOUT` sets seconds per task (default 900).

```python
"""Minimum worker for mini_mcp.py: runs queued tasks one at a time with a read-only agent.
Python 3.9+ standard library only. Start it next to the endpoint; stop it with Ctrl-C."""
import os, shutil, sqlite3, subprocess, sys, time
from pathlib import Path

STATE = Path(os.environ.get("ECHO_MINI_STATE")
             or Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state") / "echo-mini")
WORKDIR = Path(os.environ.get("ECHO_MINI_WORKDIR") or Path.home() / "EchoNotes")  # the folder agents may read
TIMEOUT = int(os.environ.get("ECHO_MINI_TIMEOUT", "900"))                        # seconds per task
AGENTS = {   # read-only defaults; see the table in 5a before changing them
    "claude": ["claude", "-p", "--permission-mode", "dontAsk", "--strict-mcp-config", "--max-turns", "20",
               "--allowedTools", "Read", "Glob", "Grep",
               "--disallowedTools", "Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch"],
    "codex": ["codex", "exec", "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(WORKDIR), "-"],
    "fake": [sys.executable, "-I", "-c", "import sys; print('hello from the worker: ' + sys.stdin.read()[-60:])"],
}
PREAMBLE = ("You are answering a request the owner sent from their phone. Work read-only in this folder. "
            "Answer in a few plain sentences that can be read aloud.\n\n")

def main(agent: str) -> None:
    cmd = list(AGENTS[agent])
    exe = shutil.which(cmd[0])
    if not exe:
        raise SystemExit(f"{cmd[0]} not found on PATH")
    cmd[0] = exe
    if not WORKDIR.is_dir():
        raise SystemExit(f"{WORKDIR} does not exist: create it or set ECHO_MINI_WORKDIR")
    STATE.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STATE / "tasks.sqlite3", isolation_level=None)
    conn.execute("CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY, objective TEXT, "
                 "status TEXT DEFAULT 'queued', result TEXT, source TEXT, created_at REAL)")
    conn.execute("UPDATE tasks SET status='failed', result='interrupted' WHERE status='running'")
    print(f"worker: {agent} in {WORKDIR}, {TIMEOUT}s per task", flush=True)
    while True:
        row = conn.execute("SELECT id, objective FROM tasks WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if not row or not conn.execute("UPDATE tasks SET status='running' WHERE id=? AND status='queued'",
                                       (row[0],)).rowcount:
            time.sleep(2)
            continue
        try:
            out = subprocess.run(cmd, input=PREAMBLE + row[1], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", cwd=WORKDIR, timeout=TIMEOUT)
            status = "done" if out.returncode == 0 else "failed"
            result = (out.stdout.strip() or out.stderr.strip() or f"exit code {out.returncode}")[-4000:]
        except subprocess.TimeoutExpired:
            status, result = "failed", f"timed out after {TIMEOUT} seconds"
        except OSError as e:
            status, result = "failed", f"could not start the agent: {e}"
        conn.execute("UPDATE tasks SET status=?, result=? WHERE id=?", (status, result, row[0]))
        print(f"task {row[0]}: {status}", flush=True)

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "claude")
```

### The read-only defaults, per agent and platform

The flags come from the adapters in `reference/daemon/echo_daemon/adapters.py` (`ClaudeAdapter.build`, `CodexAdapter.build`), minus the parts that need the full daemon. In both, the prompt goes in on standard input, as the reference runner does. I have **not** run these exact command lines.

| Agent | Command the worker runs | What limits it | Platforms | Unverified |
| --- | --- | --- | --- | --- |
| Claude Code | `claude -p --permission-mode dontAsk --strict-mcp-config --max-turns 20 --allowedTools Read Glob Grep --disallowedTools Bash Edit Write NotebookEdit WebFetch WebSearch` | `dontAsk` denies every tool not allowed (the reference config says this was checked live with Claude Code 2.1.327). No shell, no edits, no web. `--strict-mcp-config` loads no MCP servers, so the agent can't reach this endpoint as a tool | macOS, Linux, WSL2, native Windows (the CLI enforces it, not the OS) | `Read` is not limited to the notes folder, so the agent can read any file the user can, including the token. A path-scoped deny rule (e.g. `Read(//<state-dir>/**)`, syntax from guide 6) is possible but untested, especially with Windows paths |
| Codex CLI | `codex exec --skip-git-repo-check --sandbox read-only -C <notes folder> -` | Codex's read-only sandbox: no writes, and by default no network (Codex docs; check) | macOS, Linux, WSL2. Native Windows uses Codex's Windows sandbox (guide 6), untested here | Whether plain (non-`--json`) output is only the final answer. Check `codex exec --help` for an option that writes the last message to a file. The adapter's comment says Codex's sandbox **can read everywhere**, so the token is readable too |
| Fake | `python -c "print('hello from the worker: ' + ...)"` | Nothing to limit | All | None (this is what was tested) |

Both real agents can therefore read the token file. Because they have no network and no write access, the realistic risk is the token appearing in an answer. That answer goes back to the chat provider and appears on the phone. If that matters to the person, keep the state folder somewhere the agent is denied (verify the rule works), or move to the full daemon, whose sandboxed profiles deny it (`REQUIRED_READ_DENIES`, guide 5).

Windows notes (unverified): `shutil.which("claude")` follows `PATHEXT`, so it may find a `.cmd` shim from an npm install. Python runs that through `cmd.exe`. The arguments are fixed and the objective goes in on standard input, which avoids passing spoken text on a batch-file command line. On timeout, `subprocess.run` kills the direct child only. If the CLI started its own children, check Task Manager after a timeout test.

## Test before any phone is involved

Start both, each in its own terminal: `py -I mini_mcp.py` (WSL/macOS: `python3 -I mini_mcp.py`) and `py -I mini_worker.py fake`.

On Windows use `curl.exe`, not PowerShell's `curl` alias, and put each JSON body in a file: `curl.exe -s -X POST http://127.0.0.1:8770/mcp -H "Authorization: Bearer <token>" -H "Content-Type: application/json" --data-binary "@init.json"`. The token is in `mcp_token` in the state folder. Expected results, as observed on macOS:

| Check | Expected |
| --- | --- |
| `GET /healthz` | `200 {"ok": true}` |
| `POST /mcp` without a token, with a wrong path token, or with a non-ASCII token | `401` each |
| `initialize` with the Bearer header | the result below |
| `notifications/initialized` | `202` |
| `tools/list` via `/mcp/<token>` | `briefing`, `start_task`, `task_status` |
| `start_task` "hello from my phone", wait 3 s, `task_status` 1 | `status: done`, result starts `hello from the worker:` (fake agent) |
| `task_status` 99 | `isError: true`, `Error: no task #99` |
| `Content-Length: -5` or over 1,000,000 | `400` parse error |
| `GET /mcp/<token>` | `405` |
| Empty `mcp_token`, then start the endpoint | refuses to start |
| Worker with a missing notes folder | refuses to start |
| Fake agent that sleeps longer than the timeout | `failed`, `timed out after N seconds` |

Then switch the worker to the real agent: `py -I mini_worker.py claude` (or `codex`). Queue one harmless question about a fictional test file in the notes folder, then check that the answer comes back and that no file changed.

The JSON-RPC shapes:

```jsonc
// initialize
→ {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}
← {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{"listChanged":false}},"serverInfo":{"name":"echo-mini","version":"0.1"},"instructions":"..."}}
// initialized notification → HTTP 202, empty body
→ {"jsonrpc":"2.0","method":"notifications/initialized"}
// tools/list
→ {"jsonrpc":"2.0","id":2,"method":"tools/list"}
← {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"briefing","description":"...","inputSchema":{...},"annotations":{...}}, ...]}}
// tools/call
→ {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"start_task","arguments":{"objective":"hello from my phone"}}}
← {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"{\"queued\": 1, ...}"}],"isError":false}}
// a failing tool is still a result, with isError true
← {"jsonrpc":"2.0","id":5,"result":{"content":[{"type":"text","text":"Error: no task #99"}],"isError":true}}
```

## The tunnel on Windows

Sources, read 2026-12-28. Re-check them, because commands and limits change.

- Cloudflare, Quick Tunnels: <https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/>
- Cloudflare, downloads: <https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/>
- Cloudflare, run as a service on Windows: <https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/install-and-setup/tunnel-guide/local/as-a-service/windows>

Steps:

1. **Install.** `winget install --id Cloudflare.cloudflared`. That package id appeared in search results attributed to Cloudflare's docs and on a winget catalog site. I did not read it on Cloudflare's page itself, so confirm it with `winget search cloudflared`. The downloads page offers `.exe` and `.msi` builds from GitHub releases and says Windows installs **do not update automatically**. In WSL2, use the Linux package instead.
2. **Quick tunnel** (temporary, no account): `cloudflared tunnel --url http://127.0.0.1:8770`. The `https://<random>.trycloudflare.com` address is printed in that terminal. The connector URL is that address plus `/mcp/<token>`. Cloudflare's page says quick tunnels are for testing: no uptime guarantee, 200 requests in flight at most, no Server-Sent Events (this endpoint doesn't use them), and a new hostname every time.
3. **Keep it running.** A quick tunnel's address changes on every start, so restarting it automatically also means editing the phone connector each time. For something that survives reboots, use a permanent named tunnel (below). Then the endpoint and worker can start at logon with Task Scheduler: a task "At log on", "Run only when user is logged on", whose action is a `.cmd` that runs `py -I mini_mcp.py` (and a second task for the worker). Wrap each in a restart loop, as guide 6 §4 explains.
4. **Stop the computer from sleeping** while it should answer: Settings → System → Power (& battery) → sleep "Never" when plugged in, or `powercfg /change standby-timeout-ac 0` (standard Windows command; verify on the person's edition). Closing a laptop lid may still sleep it, depending on the lid setting under the power options. Agree this with the person, because it costs electricity and battery wear.
5. **Permanent named tunnel** (optional). The outline is in guide 5, "Named tunnel". It needs a domain. You create a tunnel with the provider, route `<your-tunnel-hostname>` to `http://127.0.0.1:8770`, and add a catch-all 404. Cloudflare's Windows guide installs it as a service with `cloudflared.exe service install` from an administrator prompt. Follow the provider's current docs for the exact steps.

Undo: stop the tunnel process or service (`cloudflared service uninstall` for the service, per the same docs; verify), then `winget uninstall Cloudflare.cloudflared`.

## Connect the phone

- **ChatGPT:** follow guide 5, "ChatGPT setup". The connector is added on the web, with **No authentication** and the URL that contains the token. Availability depends on the plan.
- **Claude apps:** the reference server's docstring mentions Claude apps too. The Claude Help Center page "Use connectors to extend Claude's capabilities" (<https://support.claude.com/en/articles/11176164>, read 2026-12-28, shown as "Updated this week") said:
  - custom remote MCP connectors are added on Claude web or Desktop, with installing on mobile "currently in beta";
  - services connected on web or desktop are available in the iOS and Android apps (whether that includes custom connectors is my inference);
  - plans listed include Free (limited to one custom connector);
  - authentication options include OAuth, "No sign in", and fixed **request headers** such as a bearer token.

  The header option would let the token travel as `Authorization: Bearer` instead of in the URL path. The page did not mention voice mode. The Echo author uses ChatGPT, not this path, so it is **untested**. Check the current page and test it on the person's account.

## Phone-only path: checklist

Do these in order. Don't start a step until the previous check has passed and the person has seen it.

| # | Step | Check | Undo |
| --- | --- | --- | --- |
| 1 | Get the person's yes to exposing the computer, plus their four decisions (box above) | Their answers written in your setup notes (no secrets in them) | — |
| 2 | Create the notes folder with one fictional test file | Folder exists | Delete the folder |
| 3 | Save `mini_mcp.py` and start it | `GET /healthz` returns `200`; `mcp_token` exists in the state folder and only the person's account can read it (`icacls`) | Stop it, delete the state folder |
| 4 | Run the curl tests above with the `fake` worker | Every row matches | Stop the worker |
| 5 | Switch the worker to `claude` or `codex` | A question about the test file is answered; no file in the folder changed | Back to `fake`, or stop it |
| 6 | Start the quick tunnel | `tools/list` through `https://<random>.trycloudflare.com/mcp/<token>` lists the 3 tools; `/healthz` through the tunnel returns `200` | Ctrl-C the tunnel; the address dies |
| 7 | Add the connector on the chat app's website | The app lists `briefing`, `start_task`, `task_status` | Delete the connector in the app's settings |
| 8 | Text test on the phone: "Use my task runner: start a task saying hello from my phone", then "what's its status?" | A task number comes back, then `done` with the agent's answer | Rotate the token (delete `mcp_token`, restart the endpoint) |
| 9 | Voice test: the same request spoken | Same result. Note whether the app asked to confirm the write tool | Turn off the connector |
| 10 | Make it last (optional): named tunnel, Task Scheduler, sleep settings | Survives a reboot: repeat check 8 | Uninstall the service and tasks; restore the power settings |

If voice can't call the tools on the person's account, say so plainly. Text in the same app may still work.

## Next steps

Add `reply` and `cancel`. Write an `instructions` paragraph with the person's routing rules (the reference's `INSTRUCTIONS` is an example). Add an allow-list of task types before any task that can write. Add a two-step confirmation (guide 5, `voice_auth.py`) before anything that would hurt if a misheard sentence triggered it. When the person wants more, move to the full daemon ([4. Task runner](4-task-runner.md), [6. Windows](6-windows.md)).
