# 7. Offline and local models

**For the AI doing the setup.** Some people want "nothing leaves my computer", or want to use a local model, for example on a library or school machine. This guide says which parts of Echo need the internet, which are already local, and what an offline setup could look like.

Be honest with the person about three facts:

1. **The Echo author has never run Echo with local models.** Everything below about local models is design reasoning from the code, not tested experience.
2. **Phone voice through ChatGPT is not offline.** Speech recognition, the model and the tool calls all go through OpenAI's servers, and the connector needs a public tunnel.
3. **Specific products change quickly.** Product names below are *examples to evaluate*, not recommendations. Research current options following [RESEARCH_GUIDE.md](../RESEARCH_GUIDE.md) before you suggest one. Check the license, hardware needs, whether it really runs without a network, and whether its claims are independently confirmed.

> **Explain to the person**
>
> Your notes can live entirely on your computer. They are ordinary text files. What usually needs the internet is the "brain": the AI model that reads and writes them. You can run a smaller AI model on your own computer instead. It will be private but slower, and less capable at long, careful jobs. Talking to it from your phone without the internet is possible only over your home Wi-Fi or a private network, and it needs extra pieces. The ChatGPT app cannot do that.
>
> Decisions that are yours:
> 1. **Does "offline" mean "no internet at all", or "my notes never go to a company"?** Those need different setups.
> 2. **Is a slower, less capable AI acceptable** for the jobs you want?
> 3. **Do you need phone or voice access, or is sitting at the computer fine?**

## What needs the internet and what is local

| Part of Echo | Where it runs | Needs the internet? |
| --- | --- | --- |
| Wiki ("vault"): Markdown pages, sources, index, change log | Files on disk | No |
| Skills (`skills/`) | Markdown files read by the agent | No (the files). The agent reading them may be online |
| Working notes, task queue, approvals, events | SQLite database in `<state-dir>` (`echo_daemon/db.py`) | No |
| The daemon itself | Python standard library, one process (`reference/daemon/`) | No for the daemon. Its features call online services (rows below) |
| MCP server | Thread inside the daemon on `127.0.0.1` (`mcp_server.py`) | No, until a tunnel exposes it |
| QMD search index (keyword + hybrid meaning search over the wiki) | Local command-line tool and local index | Searching is local as Echo uses it. Whether it downloads its embedding models on first use must be checked in its current docs (not verified here) |
| Notifications | macOS `osascript` | No (macOS-only) |
| Coding agents: Claude Code, Codex CLI | Local programs that call Anthropic / OpenAI model APIs | **Yes**, for every turn |
| Independent PR reviews, `ask_claude` consultations | Runs of the same cloud agents | **Yes** |
| `web_research` profile | The agent's web search | **Yes**, by design |
| Wiki mirror refresh, PR review and merge (`wiki_mirror.py`, `automerge.py`, `gh`) | Git and the GitHub CLI against GitHub | **Yes** (fetches `origin/main`, opens and merges PRs) |
| Quota and model checks (`quota.py`, model ids in `[agents.*]`) | Read provider sessions and limits | Tied to the cloud providers |
| Phone voice | ChatGPT app and OpenAI's servers | **Yes** |
| Tunnel (`bin/voice-tunnel`, cloudflared) | Cloudflare's network | **Yes** |

In short: the storage and the runner are local. The thinking, the reviews, GitHub, and the phone path are online.

## What an offline or local-model setup could look like

Build it in layers, as in [the build overview](README.md). Each layer works without the ones above it.

### Layer 1: notebook and skills with a local model

- **A local model runner.** It loads open-weight models and usually serves an OpenAI-compatible HTTP API on localhost. Examples to evaluate: Ollama, llama.cpp's server, LM Studio. Check the hardware first. Model size limits what a machine with little memory can run.
- **A client that can read and write the wiki folder.** Either a local chat app that supports MCP (so it can use a file-system or wiki tool server), or an agent CLI that can point at a local model endpoint. Examples to evaluate: open-source coding agents that accept a custom OpenAI-compatible base URL. Some of the big vendors' own CLIs may also allow this. Check each one's current docs, and check that it makes no network calls of its own, such as telemetry, update checks or sign-in.
- **The rules stay the same.** Give the local model the wiki's rules file and the skills as instructions. The skills are plain procedures, so they don't depend on a provider.
- **Search.** Start with the index page and plain-text search (`grep`, `findstr` on Windows), as [ARCHITECTURE.md](../ARCHITECTURE.md) recommends. Add a local search index later. Confirm it works with the network unplugged.
- **Test it** with [TEST_DRIVE.md](../TEST_DRIVE.md) on the fictional cards. Smaller models are more likely to drop exceptions, dates and "open" markers. Those tests catch exactly that.

### Layer 2: the task runner with a local agent

The daemon itself is local. To use it offline:

- Add a local-model agent (next section).
- Turn off what needs GitHub: `[automerge]`, the wiki mirror's `origin/main` tracking (point it at a local git repository, or drop the mirror and read the wiki folder directly), `github_read`.
- Drop the `web_research` profile.
- Independent review can still work if the reviewer is a *different* local model. Echo's policy prefers a reviewer from a different provider than the author. Treat a different model family as the closest local equivalent (inference).

### Layer 3: voice and phone without the public internet

ChatGPT cannot be used here, so this layer needs replacement parts:

- **Speech-to-text and text-to-speech on the computer.** Examples to evaluate: Whisper-family local transcribers (e.g. whisper.cpp, faster-whisper) and local voices (e.g. Piper). Then build a small loop: microphone → transcription → local model with the MCP tools → spoken reply. Keep the "may be mistranscribed" note on every voice objective (`VOICE_NOTE` in `context.py`). Local transcription makes mistakes too.
- **Phone access over home Wi-Fi.** Bind the MCP server (or a small web page served by the computer) to the computer's LAN address instead of `127.0.0.1` (`[mcp].bind`). On plain HTTP, anyone on that Wi-Fi network who can capture traffic can read the token. Use it only on a trusted home network, add HTTPS if you can, allow only the local subnet in the firewall, and never do this on public or library Wi-Fi.
- **A private overlay network** (VPN-style, only the person's own devices) instead of a public tunnel. This works only if the phone-side client runs on a device inside that network. Research current options and their privacy terms.
- **The phone-side client.** Something on the phone has to speak MCP or a simple HTTP API to the computer: a minimal web page, a shortcut that posts text, or an MCP-capable mobile app. A browser's built-in speech recognition may send audio to a cloud service. Check before you call it offline.

## Adding a local-model agent to the daemon

Providers are pluggable through `reference/daemon/echo_daemon/adapters.py`:

```python
ADAPTERS = {"claude": ClaudeAdapter, "codex": CodexAdapter}

def for_agent(cfg, name):
    agent = cfg.agent(name)                    # [agents.<name>] in echo.toml
    return ADAPTERS[agent["kind"]](cfg, agent)
```

An adapter is built from its `[agents.<name>]` table (`kind`, `command`, `models`, `efforts`, ...). The core contract the runner uses:

| Member | Purpose |
| --- | --- |
| `command` | Path to the CLI (also used for version checks, `cli_version`) |
| `build(task, ws, unlocked=())` | Returns the command line (argv) that runs one step: prompt, working folder, model, turn limit, permission flags for the task's profile |
| `read(log_path) -> RunOutcome` | Parses the run's output log into `session_id`, `final_text`, `error` and `stats` |

The agent's final message must end with an ```` ```echo-report ```` JSON block whose `status` is one of `done`, `blocked`, `needs_decision`, `needs_approval`, `failed` (`parse_report` in `context.py`). A local model that can't reliably produce that block will look like a failed run. Test this first. It is the most likely problem with small models (inference).

To add one, in outline:

1. Write a `LocalAdapter` class with `build` and `read`, and register it in `ADAPTERS` (e.g. `"local": LocalAdapter`).
2. Add `[agents.local]` with `kind = "local"`, `command`, `models`, `efforts`.
3. Let the profiles you want accept it. Profiles with an `agents` list restrict which agents may run them (`config.validate_task`).
4. For voice: the `agent` enums and the `MODELS` list in `mcp_server.py` are hard-coded to Claude and Codex. Extend them, and `[mcp.voice].agents`.

What is provider-specific today and needs attention (from reading the code, untested):

- `runner.py` has `isinstance(adapter, CodexAdapter)` branches (live steering, a per-task Codex home, model verification). Claude has its own extras (`require_sandbox`, `with_live_steering`). A new adapter gets none of these by default.
- **Budgets** (`budget.py`) count progress from provider events: Claude turns, Codex commands. A new adapter needs its own counting, or budgets fall back to wall-clock time only (inference).
- **Sandboxing is borrowed from the CLIs.** Read-only and self-development profiles depend on Claude Code's Bash sandbox settings and Codex's sandbox profiles (`adapters.sandbox_settings`, `codex_sandbox.py`). Claude's adapter fails closed if the CLI is too old to honor them. A local agent CLI without an equivalent sandbox must not be given those profiles, because its "read-only" would be a promise only. Either wrap it in an operating-system sandbox you have verified, or let it run only in a disposable copy of the files.
- Quota tracking (`quota.py`) and `scrub_env` (removing cloud API keys) are about cloud billing and don't apply.

## What is lost or harder offline

| You lose or it gets harder | Why |
| --- | --- |
| Phone voice through ChatGPT | It is a cloud service. A local voice loop is a separate project |
| Answer quality on long, multi-file jobs | Local models are usually smaller. Expect more missed exceptions and weaker reports. Keep tasks short and narrow |
| Speed | Local inference on ordinary hardware is slow. Long agent runs may take much longer |
| Reliable tool use and the report format | Smaller models follow tool schemas and the `echo-report` contract less reliably |
| Cross-provider review | Needs at least two different local models, and the reviewer is weaker |
| Web research and current-docs checks | No internet by definition. Say so, and use the Echo baseline as [SETUP_GUIDE.md](../SETUP_GUIDE.md) describes |
| GitHub PR flow and its audit trail | Replace with a local git repository and manual review, or none |
| Sandboxes that came with the vendors' CLIs | Must be rebuilt or replaced with a verified OS-level sandbox |

## A sensible first offline step

1. Set up only the notebook: wiki folder, rules file, the `vault-ingest` and `librarian` skills.
2. Connect one local model through a client that can read files. Run the test drive on the fictional cards with the network off. Show the person the cited answer.
3. Only if that works well enough, add the task runner with a local adapter, limited to read-only jobs in a copy of the files.
4. Treat voice and phone access as a separate, later decision.
