# 5. Phone, voice and remote tasks

**For the AI doing the setup.** This guide explains how the Echo author talks to Echo from a phone: how the phone reaches the computer, how requests are authenticated, how a spoken sentence becomes an agent run, and how answers come back. It ends with a security checklist. A runnable minimum version (endpoint, worker, tunnel and a phone-only checklist) is in [5a. Minimum phone setup](5a-minimum-phone-setup.md).

Read [4. Task runner](4-task-runner.md) first. Voice is a thin front door to the task runner. Without a runner there is nothing for voice to start.

Everything here describes the reference code in [`reference/daemon/`](../reference/daemon/README.md) (sections "MCP endpoint" and "Voice does what the Mac does"). That code runs on macOS. **None of it has been run on Windows by the Echo author.**

> **Explain to the person**
>
> Your phone's chat app (here, ChatGPT) can be given a private web address that leads to a small program on your computer. When you speak, the chat app turns your words into text, decides which of that program's buttons to press, and presses them: "what's running?", "start a job", "answer the agent's question". Your computer does the real work with its own AI agents and reports back. The address contains a secret password. **Anyone who has the address can tell your computer's agents to do things with your access**, so treat it like a house key.
>
> Decisions that are yours:
> 1. **What may voice start?** Only questions and research, or also changes to your files?
> 2. **Temporary or permanent address?** A temporary one is easy and goes away when you close it, but changes each time. A permanent one needs a domain name you own and a bit more setup.
> 3. **Who keeps the address secret?** Where will it be written down, and who else could see your phone's chat settings?
> 4. **Which actions always need you at the computer?** For example publishing, spending money or deleting things.

## End-to-end architecture

```text
 Phone: ChatGPT app (voice or text)
   |  speech -> text, model picks a tool            (OpenAI's servers)
   v
 Custom MCP connector  --HTTPS POST JSON-RPC-->  https://<your-tunnel-hostname>/mcp/<token>
   |                                                   (public internet)
   v
 Tunnel client on the computer (e.g. cloudflared) forwards to http://127.0.0.1:8770
   v
 MCP server thread inside the daemon             reference/daemon/echo_daemon/mcp_server.py
   |  checks token, [mcp.voice] allow-list, rate guards
   v
 Task queue (SQLite in <state-dir>)              lookups read it; task tools insert rows
   v
 Daemon loop launches Claude Code / Codex        adapters.py, per workspace + profile + budget
   v
 Result, questions, approvals stored on the task
   ^
   |  later call: echo_briefing / echo_task / claude_answer
 Phone hears the answer
```

Key points:

- The MCP server is started by the daemon itself (`echo_daemon/cli.py`, `start_in_background`) and binds to `[mcp].bind = "127.0.0.1"`, `port = 8770` (`config/echo.toml`). Nothing on the network can reach it except through the tunnel.
- Voice never runs an agent directly. Every write tool only inserts into the task queue. The daemon's normal scheduler, permission profiles and budgets then apply exactly as for tasks typed at the computer.
- Speech recognition and the choice of tool happen inside ChatGPT, on OpenAI's servers. Echo receives only text tool calls.

## Communication: the MCP transport

`mcp_server.py` implements the minimum of MCP's Streamable HTTP transport using Python's `http.server` (`ThreadingHTTPServer`), no third-party packages:

| Request | Response |
| --- | --- |
| `POST /mcp` or `POST /mcp/<token>` with a JSON-RPC message or array | `200` with one JSON-RPC response (or an array for an array). Plain `application/json`, never an event stream |
| `POST` that contains only notifications (no `id`), e.g. `notifications/initialized` | `202`, empty body |
| `POST` with unparseable JSON | `400`, JSON-RPC error `-32700` |
| `GET /healthz` | `200 {"ok": true, "wiki_index": "<status>"}`, **no token needed** |
| Other `GET`, any `DELETE` | `405` if authorized (no server-to-client stream, no session termination), else `401` |
| Anything unauthorized | `401` |

JSON-RPC methods handled in `handle_rpc()`: `initialize`, `ping`, `tools/list`, `tools/call`. Anything else returns error `-32601`. An unknown tool name returns `-32602`. A tool that raises returns a normal result with `isError: true` and the text `Error: ...`, so the assistant can read the reason aloud.

- **Protocol versions:** `PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]`. The server echoes the client's requested version if listed, otherwise answers with the newest.
- **No sessions:** no `Mcp-Session-Id` header is issued or checked. Every request stands alone.
- **`initialize` returns `instructions`:** a long paragraph (`INSTRUCTIONS` in `mcp_server.py`) that tells the assistant when to use which tool, how to route a request, and how to handle approvals. This is where the server teaches the phone assistant its rules. Tool descriptions repeat the important parts.
- **Annotations:** lookups carry `readOnlyHint: true`. ChatGPT's documentation (see below) treats tools without that hint as write actions and asks the user to confirm them by default. That confirmation is ChatGPT's, separate from Echo's own checks.
- **Output:** tool text is JSON, clipped to `MAX_CHARS = 12000`.
- **Unknown arguments** are ignored, except attachment-like ones and routing ones (`workspace`, `profile`, `agent`, ...) sent to a tool that doesn't take them. Those are refused, so a reply can't quietly run under different settings.
- **Logging** replaces the path token with `<token>` and never records argument values.

### How long calls wait, and how slow answers come back

Most tools return at once. `start_echo_task` returns a task number immediately; the work takes minutes or hours. The assistant checks back with `echo_task <n>` or `echo_briefing`.

`ask_claude` is the conversational exception. It queues a read-only agent run and then polls the database once a second for up to `consult_wait_seconds` (50) in `[mcp.voice]`. If the agent finished, the answer is returned. If not, the tool returns `{"conversation": N, "status": "still thinking", "next": "call claude_answer ..."}`. `claude_answer(conversation)` waits another 50 seconds the same way. Passing `conversation` to `ask_claude` continues the same agent session. The 50-second figure is presumably chosen to stay under the chat client's tool-call timeout (inference; the code does not say).

## The tool list

23 tools are defined in `TOOLS` in `mcp_server.py`.

**Read-only** (`readOnlyHint: true`):

| Tool | What it does |
| --- | --- |
| `echo_briefing` | Approvals waiting, recent notes, tasks waiting on the owner (with their questions and safety stops), running tasks, PRs, daemon status, recent results |
| `search_echo` | Keyword search over working notes, wiki, the game's status docs and memory notes |
| `read_echo_page` | Read one wiki page, status doc or memory note by id |
| `echo_tasks` | The 15 most recent tasks |
| `echo_task` | One task: status, result, budget used, live activity, steering |
| `claude_answer` | Wait for an `ask_claude` answer still in progress |
| `echo_approvals` | Approval requests: category, reversible or not, voice-approvable, needs confirmation |
| `echo_image` | Verify a stored image receipt |

**Writes** (all only write to Echo's own database or state folder):

| Tool | What it does |
| --- | --- |
| `start_echo_task` | Queue a new task (objective, workspace, profile, agent, model, effort, budget, optional outcomes and dependencies) |
| `reply_to_echo_task` | Answer an agent's question or continue the same objective in the same agent session; also clears a safety stop |
| `steer_echo_task` | Add a clarification to queued or running work (before launch, into a live session, or deferred) |
| `cancel_echo_task` | Cancel a task and the instructions queued behind it |
| `ask_claude` | Queue a read-only consultation and wait for a spoken-style answer |
| `remember_for_echo` | Save a working note |
| `approve_echo_action` | Approve or deny an agent's approval request (category read back) |
| `authorize_echo_merge` | Step 1 of authorizing a reviewed code PR's merge |
| `restart_echo` | Step 1 of restarting or updating the daemon |
| `confirm_echo_authorization` | Step 2 of the three sensitive decisions |

Also writes, specific to the author's workflow: `start_research_first` and `reserve_echo_research_children` (read-only research before an edit), `review_and_merge_pr` (start a PR's independent review), `hand_off_echo_claims` (move file claims between tasks), `import_echo_image` (copy a named image from an iCloud inbox folder; macOS-specific).

For a first build you need only the briefing, start, status, reply and cancel tools.

## Authentication

### The token

`token_for()` in `mcp_server.py` creates the token if the file is missing (or replaces it if unsafe; see the checklist), under an exclusive lock:

- 32 random bytes, URL-safe base64 (43 characters), from Python's `secrets` module.
- Stored at `<state-dir>/mcp_token`, owner read/write only (mode 600). On the author's Mac, `<state-dir>` is under `~/Library/Application Support/`.
- Read **once**, when the daemon starts (`make_handler`). The running server keeps it in memory.

### Two ways to present it

`_authorized()` accepts either:

1. `POST /mcp` with header `Authorization: Bearer <token>`, or
2. `POST /mcp/<token>`, the token as the last path segment.

The path form exists because some connector clients cannot send custom headers. ChatGPT's custom connector offers OAuth or "No authentication"; it has no field for a static bearer token (per the OpenAI pages listed below). Echo's connector is configured with no authentication, and the secret travels inside the URL. That is why the whole URL is the credential.

A token in the URL is seen by more parties than a header would be:

- **The tunnel provider.** Its edge terminates TLS, so it sees the full request path, token included, on every call. Whether it logs paths depends on the provider and plan. Check.
- **The chat provider.** It stores the connector URL with the person's account and calls it from its own servers.
- **Workspace admins** of a business or team chat account may be able to see connector settings.
- **Anything that shows the URL:** screenshots, clipboard history, notes, the saved `voice-connector-url.txt`.

**OAuth is the stronger option** for people able to set it up. ChatGPT supports it for custom servers (static client credentials, Dynamic Client Registration or Client ID Metadata Documents, per the pages below). The token is then short-lived, revocable per client, and never part of the URL. It needs an authorization server, either self-built or from an identity provider, plus token validation in the endpoint. **The Echo author has not built OAuth.** Echo uses only the static token described here. A client that can send fixed request headers keeps the token out of the path but not away from the tunnel provider. The Claude apps list that option; see [5a](5a-minimum-phone-setup.md#connect-the-phone).

Both forms are compared in constant time on bytes:

```python
def _same_secret(given: str, expected: str) -> bool:
    return secrets.compare_digest(given.encode("utf-8", "surrogateescape"),
                                  expected.encode("utf-8", "surrogateescape"))
```

Encoding first matters. `compare_digest` raises on non-ASCII `str` arguments. That would have produced a handler error instead of a clean rejection. Now a non-ASCII path or header simply fails the comparison and gets `401`.

### Other protections

- **Localhost bind.** The server listens on `127.0.0.1` only. Changing `[mcp].bind` to `0.0.0.0` would expose it to the local network (see [7. Offline](7-offline-and-local-models.md) before doing that).
- **`/healthz` is public** (no token) so the tunnel script and monitors can check liveness. It reveals that the service is up and one word about the search index's health (`wiki_index`). It deliberately returns no paths, errors or versions. Through a tunnel, anyone who knows the hostname can learn that something answers there.
- **Agents cannot read the token.** `config.py` defines `REQUIRED_READ_DENIES = ("mcp_token", "voice-connector-url.txt")`. The daemon refuses to start a sandboxed profile (`sandbox_readonly` such as `read_only`, or the self-development profile `echo_dev`) unless both files are in that profile's `protected_reads`. `REQUIRED_WRITE_DENIES` also protects `mcp_token` from writes. Reason: an agent that read the token could call the MCP tools on localhost and start or approve work itself.
  - **Limit:** this rule is checked only for sandboxed profiles. The author's owner-parity profile (`force_dev`, `approvals = true`, Claude in `bypassPermissions`, Codex with full access) has no `protected_reads`. Agents there have the owner's own reach and could read the token. That is consistent with "same access as the owner", but if you build your own, decide deliberately whether full-access agents should see it.
- **Volume guards** (below) slow down a looping assistant but do not stop a deliberate attacker who holds the token.

### Rotating or revoking the token

From `token_for()`:

1. Delete `<state-dir>/mcp_token` **and** `<state-dir>/voice-connector-url.txt` (the tunnel script's copy).
2. **Restart the daemon.** Until it restarts, the old token keeps working, because it is held in memory. On start, a missing file is regenerated with a new random token.
3. Rebuild the connector URL with the new token and update the connector in ChatGPT.

Emptying the file also works: on the next start the reference replaces an empty, short (under 32 characters), malformed, symlinked or other-readable token with a new one and logs a warning. Deleting it is clearer.

To turn off the task tools without rotating, set `enabled = false` under `[mcp.voice]` and restart. Be precise about what that does: tools that call `_voice()` refuse (start, reply, steer, ask and its answer, approve, authorize, restart, confirm, review, image import, `start_research_first`, `reserve_echo_research_children`). The read-only lookups, `remember_for_echo`, `cancel_echo_task` and `hand_off_echo_claims` do not check that flag and keep working. To cut access completely, stop the tunnel or rotate the token.

### What the connector URL is worth

Treat it as a password. Whoever holds it can do everything in the tool list, including starting agents in every allowed `workspace:profile` pair with the owner's access, approving held actions, and (with the two-step flow, which only checks timing and the action's fingerprint, not identity) authorizing merges and restarts. `voice_auth.py` says this explicitly: "A stolen connector token can still do all of this... the token is the credential." It is effectively **remote task execution on the computer**.

## The tunnel

The phone cannot reach `127.0.0.1` on the computer. Something must accept HTTPS from the internet and forward it.

### Quick tunnel (temporary): `reference/daemon/bin/voice-tunnel`

A 28-line POSIX shell script (macOS paths; on Windows rewrite it in PowerShell or Python):

1. Checks `http://127.0.0.1:8770/healthz`; exits if the daemon isn't answering.
2. Runs `cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8770`, a Cloudflare "quick tunnel": no account, no DNS change, a new random `*.trycloudflare.com` address each run, gone when the process stops.
3. Reads the address from cloudflared's log, reads the token, and writes `https://<random>.trycloudflare.com/mcp/<token>` to `<state-dir>/voice-connector-url.txt` under `umask 077`.
4. Waits until Ctrl-C, then kills cloudflared.

Good for a first test. Drawbacks: the address changes on every restart, so the connector must be edited each time. The author found the quick tunnel died after some days.

### Named tunnel (permanent)

The author later replaced the quick tunnel with a permanent named tunnel. The outline of that kind of setup is below. Check the tunnel provider's current documentation for exact commands before running them.

1. A domain whose DNS is managed by the tunnel provider.
2. Authenticate the tunnel client once, create a named tunnel, and route a hostname such as `<your-tunnel-hostname>` to it.
3. Configure the tunnel's ingress to forward that hostname to `http://127.0.0.1:8770`, with a catch-all rule that returns 404 for anything else.
4. Run the tunnel client as a background service that starts at login or boot.
5. Connector URL: `https://<your-tunnel-hostname>/mcp/<token>`.

Starting or changing tunnels is itself gated in Echo: `cloudflared tunnel run/route/create/delete` and `cloudflared service` are in the `server` approval category in `config/echo.toml`, so agents can't open a new door without the owner.

### Alternatives to research (not used by Echo)

- **ChatGPT's own tunnel option.** The OpenAI pages read for this guide show a "Tunnel" choice ("Secure MCP Tunnel") next to the server URL field. The Echo author has not evaluated it.
- **Other tunnel or reverse-proxy services**, each with its own account and authentication model.
- **Private VPN-style overlay networks**, so only your own devices can reach the computer. These help only if the chat client runs on a device inside that network. ChatGPT connects from OpenAI's servers, so a private-only address will not work with it.

Follow [RESEARCH_GUIDE.md](../RESEARCH_GUIDE.md) and confirm any option with its current documentation before recommending it.

## ChatGPT setup (verify the current UI)

Sources read on **2026-12-28** (the interface changes often; re-check them before guiding the person):

- OpenAI developer docs, "ChatGPT Developer mode": <https://developers.openai.com/api/docs/guides/developer-mode.md>
- OpenAI developer docs, "Add custom MCP server": <https://developers.openai.com/api/docs/guides/custom-mcp-server.md>
- OpenAI Help Center, "Connecting custom MCP servers in ChatGPT": <https://help.openai.com/en/articles/12584461-connectors-in-chatgpt>

What those pages said on that date:

- Custom servers are added **on ChatGPT on the web**: *Plugins* → the plus button → *Add custom MCP server* → name and description → under *Connection*, a public HTTPS server URL (or *Tunnel*) → authentication → accept the risk warning ("I understand and want to continue") → *Create as a plugin*, then review the discovered tools. A help page also describes an older path under workspace settings → Apps. Third-party guides from earlier in 2026 describe a *Developer mode* toggle under Settings → Apps (or Connectors) → Advanced settings. Expect the labels to keep moving.
- Authentication choices: *OAuth*, *No authentication*, or a mixed mode. For Echo's design, choose **No authentication** and paste the URL that contains the token.
- Transports: SSE and streaming HTTP. Custom servers do not need `search`/`fetch` tools.
- Write tools (no `readOnlyHint`) ask for confirmation by default. The user may tell ChatGPT to remember that choice within one conversation.
- Availability depends on plan and workspace role, and the sources disagreed about which plans get write tools. The Help Center page said creating custom servers is web-only and not supported in the mobile app. **None of the pages said whether voice mode can call custom tools.**

What the Echo author has observed: once the connector existed on the account, ChatGPT voice on the phone could call Echo's tools, including write tools (verified November 2026). That is one account at one time. It is not a guarantee for other plans, regions or later app versions. Tell the person to test it on their own account, and say plainly if it doesn't work.

**Other phone apps.** The reference server's docstring says "Claude or ChatGPT apps". The author uses only ChatGPT. On 2026-12-28 the Claude Help Center listed custom remote MCP connectors, including a fixed request-header option, added on web or desktop, with mobile installation in beta. Its voice mode was not mentioned. Details, the source URL and caveats are in [5a](5a-minimum-phone-setup.md#connect-the-phone). Check whether the person's Claude app supports this before you suggest it. It is untested with Echo.

## Voice: from a sentence to a task

1. The person speaks. ChatGPT transcribes the speech, follows the server's `instructions`, and calls e.g. `start_echo_task` with an `objective` in its own words.
2. The server checks `[mcp.voice]`: `enabled`, the agent is in `agents`, and `"<workspace>:<profile>"` is in `allowed`. It validates model and effort against `[agents.*]` and the budget class against `[budgets]`.
3. **Volume guards** (`_check_caps`):
   - start/reply/steer: no daily cap by default (`max_per_day` adds one); a runaway guard refuses the request when 15 (`max_per_burst`) or more were made in the last 600 seconds (`burst_window_seconds`).
   - `ask_claude`: `consults_per_day = 40` in a rolling 24 hours; no burst guard.
   - The queueing tools share a lock (`ADMITTING_TOOLS`), so two parallel calls can't both slip under a limit.
   - There is no cap on how many voice tasks run at once. Conflicts are handled by the scheduler.
4. **The objective is marked.** `VOICE_NOTE` (in `context.py`) is prefixed: *"(Requested by voice through Echo; the transcription may be imperfect. If the request is ambiguous, stop with needs_decision and ask rather than guessing.)"* The agent sees it, and stops with a question instead of guessing.
5. The task is inserted with `source = "voice"` and the profile's default budget class or the one requested. Infrastructure failures retry per `default_max_attempts`, as from the command line. `ask_claude` gets one attempt.

### `ask_claude` depth and budgets

`ask_claude` always runs the `read_only` profile (sandboxed, no internet, no file edits) in the workspace mapped by `consult_workspaces` (`about`). `depth` picks a budget class through `consult_budgets = { quick = "quick", thorough = "narrow" }`:

| depth | class | first run | total turns | total minutes |
| --- | --- | --- | --- | --- |
| `quick` (default) | `quick` | 10 turns | 20 | 10 |
| `thorough` | `narrow` | 40 turns | 80 | 20 |

An agent that runs out of turns or time gets a "report recovery": a few turns with tools denied, so it answers from what it already found.

### Two-step confirmation for sensitive actions (`voice_auth.py`)

Three decisions are too consequential for a single tool call: approving a request in `voice_confirm_categories` (as shipped, `echo_security`), authorizing the merge of a reviewed PR that changes more than the wiki, and restarting or updating the daemon.

1. **Request.** `approve_echo_action`, `authorize_echo_merge` or `restart_echo` changes nothing. It returns `read_to_owner` (the exact action, built from Echo's own records, not from the assistant's words) and a one-time `confirmation`.
2. **Confirm.** The assistant reads the text aloud and asks. Only after a clear yes does it call `confirm_echo_authorization(confirmation, owner_words)`.

What the server enforces:

| Rule | Implementation |
| --- | --- |
| One-time | `secrets.token_urlsafe(9)`; only its SHA-256 is stored; the first confirm that names it spends it, whatever the outcome |
| Expiry | `confirm_seconds = 300` |
| Not instant | a confirm sooner than `confirm_min_seconds = 4` after the request is refused: nobody could have been asked |
| Bound to the action | a SHA-256 fingerprint of what was read out (the approval row; the PR's head commit, base, review task and checked base; the commits a restart would move between) is compared again at confirm time. Any change means "refused, ask again" |
| Limited retries | at most `confirm_requests = 5` per action in `confirm_window_seconds = 600`; a new request supersedes the old one |
| Visible record | `owner_words` is required; the decision and words become an Echo note ("Authorized by voice: ...") and a Mac notification |

There is no password and no fixed phrase. Whether the answer was a clear yes is the assistant's judgment. The tool text tells it that silence, an unclear answer or earlier general intent does not count.

### Approval categories

Agents with owner-level access (`approvals = true`) stop and ask before actions in `[approvals.categories]`: `vcs`, `server`, `publish`, `live_data`, `remote`, `destructive`, `spending`, `messages`, `echo_security`. `approvals.py` enforces this through prompt instructions, Claude deny rules, a PATH wrapper around listed programs, and a before/after check of watched paths. Its own docstring says this is a guard rail and a tripwire, not a hard wall. By voice, every category listed in `voice_categories` can be approved with the category read back. **As shipped, that is all nine, in a single call.** Only `echo_security` needs the two steps.

**If you copy this config, shorten `voice_categories`.** At minimum, remove `destructive`, `spending` and `publish`, which cannot be undone or are seen by others. Consider removing `messages`, `live_data` and `remote` too. A removed category can be approved only at the computer. Alternatively, move a category to `voice_confirm_categories` so it at least needs the two-step confirmation. The author ships all nine because their rule is that voice can do whatever they can do at the computer ("Voice does what the Mac does" in the daemon README). That suits one owner's setup. It is not a recommended default.

## Remote task execution: what a voice task can and cannot do

- **Can** start work only in the `workspace:profile` pairs listed in `[mcp.voice].allowed`. The author's list includes read-only research, web research, wiki edits through PRs, game development with owner-level access, and Echo self-development in a sandbox. The game project ("Force") appears in the code only as an example workspace. Your list will differ. Start with read-only pairs.
- **Cannot** widen its own permissions. The profile decides what the agent may do. Voice picks the size (`budget`), never the access. Replies and steering must also target allowed pairs and agents.
- **Note:** `cancel_echo_task` checks neither `enabled` nor the allow-list. A voice caller can cancel any task, including ones started at the computer.

How results and questions come back:

| Channel | Use |
| --- | --- |
| `echo_task <n>` | Status, result summary, budget used, what a running agent is doing |
| `echo_briefing` | Everything waiting on the owner (questions, safety stops, approvals, PRs) plus recent results |
| `reply_to_echo_task` | Answer the agent's question; runs in the same agent session after the current step |
| `steer_echo_task` | "Actually, also..." for queued or running work. The receipt says `pending`, `live`, `delivered`, `deferred`, `uncertain` or `rejected` |
| `cancel_echo_task` | Stop it and everything queued behind it |
| Mac notification | When a task ends (macOS `osascript`; replace on Windows) |

## Security checklist for your own build

- [ ] Server binds to `127.0.0.1` only. Only the tunnel exposes it.
- [ ] Token from a cryptographic generator, at least 32 bytes, in a file only the person's account can read. On Windows, `os.chmod(0o600)` does not set ACLs. Keep the file under the user's own profile (e.g. `%LOCALAPPDATA%`) and check with `icacls` (inference; not tested by the Echo author).
- [ ] Create the token file with owner-only permissions in one step. The reference creates `mcp_token` with mode 600 from the start (no temporary copies with other names) and does every check and repair under an exclusive lock file, so two starting processes agree on one token. A partial write from a crash is detected as too short and replaced.
- [ ] **Never trust an empty, short or exposed token file.** An empty token would let the header `Authorization: Bearer ` (with a trailing space) match it. The reference replaces such a file (and a symlink in its place) with a fresh token, and if the path is unusable (for example a folder) it leaves the phone endpoint off while the rest of the daemon keeps running. The minimum version below refuses to start instead. Both are acceptable.
- [ ] Constant-time comparison on bytes for both header and path forms.
- [ ] Never log the URL path or tool arguments. The tunnel client's log may contain the hostname. Keep it private too.
- [ ] Agents' sandboxes deny reading the token and the saved connector URL.
- [ ] Voice can start only an explicit allow-list of task types. Begin read-only.
- [ ] Every voice objective carries the "may be mistranscribed, ask if ambiguous" note.
- [ ] A burst guard against a looping assistant.
- [ ] Sensitive actions need a second step bound to the exact action, with expiry and a visible record. Irreversible actions (deleting, spending, publishing) stay computer-only: remove them from `voice_categories`. The shipped config does **not** do this (see "Approval categories").
- [ ] `/healthz` reveals nothing beyond "up".
- [ ] Bound the request body. Reject a negative `Content-Length` (a negative `rfile.read()` blocks the thread) and a very large one. The reference does neither; it reads whatever an authenticated caller declares.
- [ ] Optional hardening the reference does not do: check the `Origin` header (the MCP specification recommends it against DNS rebinding).
- [ ] Prefer OAuth, or at least a header, over a token in the URL if the client supports it.
- [ ] A written rotation procedure: delete the token, restart, update the connector.
- [ ] The person has said yes, in their own words, to exposing the computer before the tunnel is first started.

## Minimum version

[5a. Minimum phone setup](5a-minimum-phone-setup.md) has a runnable minimum that needs no part of the Mac daemon:

- a one-file endpoint with three tools, compatible with the reference's JSON-RPC shapes;
- a worker of about 50 lines that runs a read-only agent with a timeout;
- curl tests, Windows tunnel steps, and a phone-only checklist with a check and an undo for each step.
