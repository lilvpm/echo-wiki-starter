# 4. Task runner (the Echo daemon)

**For the AI doing the setup.** This guide describes Echo's task runner from the scrubbed snapshot in [`reference/daemon/`](../reference/daemon/). Use it to explain the runner, install it on a Mac, or build a smaller one. The snapshot's [`README.md`](../reference/daemon/README.md) is the full manual (about 135 KB). Quoted section names such as "Task budgets" are its headings; read only the ones you need.

The snapshot, plainly:

- Python standard library only. It needs **Python 3.11+** (`config.py` imports `tomllib`).
- It was written for and run on **one Mac**. It has never run on Linux or Windows; see [6. Windows](6-windows.md).
- About a third of it serves the author's Unity game ("Force" in the config): Unity staging copies, asset batches, shared game docs and game-specific approvals. Treat it as an example of a heavily gated workspace, and delete it for most people ([§10](#10-configechotoml-walkthrough)).
- CLI versions named below (Claude Code 2.1.327/2.1.329, codex-cli 0.171/0.177.4) are what the code was checked against in late 2026. Re-verify the flags against what you install.

> **Explain to the person**
>
> This is a small program that runs in the background on your computer. You give it jobs, for example "check my notes for broken links" or "draft a page about X". For each job it starts an AI assistant (Claude Code or Codex) in a folder you picked. The assistant gets only the permissions you chose and a time limit, and the program writes down what happened. The program doesn't think, and it never picks work for itself. Every job starts because you asked, or because of a rule you set up. The decisions it needs from you are listed at the end of this page.

---

## 1. What it is and isn't

The runner is a **queue plus a launcher**. A task is a SQLite row with four parts:

- an objective;
- an agent (`claude` or `codex`);
- a workspace, meaning a folder;
- a permission profile.

The daemon builds a prompt and a command line, then starts the agent CLI as a child process. It watches the log and the limits, and records the agent's report. It **never decides what to work on**. Work comes only from:

- the owner, at the CLI or by voice;
- an owner-configured rule (review of a finished PR, the note digest, continuation of a productive step);
- a dependency declared on another task.

`echoctl daemon` (`cli.main`) runs three parts in one process:

| Part | Code | Notes |
| --- | --- | --- |
| Task loop | `runner.Daemon.run_forever`, `tick` | Runs every `poll_seconds` (2): cancellations, reaping, authorized restart, start ready tasks, periodic review/doc/notification work. An exclusive `fcntl.flock` on `state_dir/echod.lock` keeps it to one daemon. |
| MCP endpoint | `mcp_server.py` | `http://127.0.0.1:8770/mcp`, bearer token in `state_dir/mcp_token`. See [5. Phone and voice](5-phone-voice-and-remote-tasks.md). |
| Wiki mirror | `wiki_mirror.py` | A detached worktree of `origin/main`, refreshed every 120 s and re-indexed with QMD, so agents read approved pages. Optional. |

**State** lives in `[daemon].state_dir` (shipped value: `~/Library/Application Support/Echo`). Override it with `ECHO_STATE_DIR`. Override the config with `ECHO_CONFIG` or `echoctl --config PATH`.

| Under `state_dir` | Contents |
| --- | --- |
| `echo.sqlite3` (WAL) | Tasks, events, notes, approvals, claims, merges, restarts, steering, quota (`db.py`) |
| `runs/task-N-attempt-M.prompt.md` / `.jsonl` | The exact prompt sent, and the agent's stdout+stderr. The `.jsonl` log is the source of truth for results. |
| `runs/*.guard.jsonl`, `*.main.json`, `*.notes.json` | Command-wrapper log, `main` before-state, notes chosen |
| `worktrees/task-ROOT/` | One git worktree per workstream |
| `codex-homes/<hash>/` | Daemon-owned `CODEX_HOME` per folder and policy |
| `guard/`, `wiki-main/`, `images/`, `doc-backups/` | Approval wrapper, wiki mirror, imported images, shared-doc backups |

The daemon log is `~/Library/Logs/Echo/echod.log`, set by the launchd template.

## 2. Task lifecycle

```text
queued -> running -> done | blocked | needs_decision | needs_approval | failed | timed_out | cancelled
running -> queued                  (infra failure or daemon restart, attempts left)
queued/running -> cancel_requested -> cancelled
queued -> waiting_quota -> queued  (provider quota exhausted; [execution].quota_admission)
```

How rows relate:

- A finished status never changes. A database trigger stops a `cancel_requested` or `cancelled` row from going back to `queued`, `waiting_quota` or `running`.
- A follow-up is a **new row**. Its `parent_id` points at the step it continues, and `resume_session` holds the provider session.
- A chain of steps is a *workstream*, and its first row is the *root*.
- The `hold` column is a **safety stop**. Steps queued behind it wait for `echoctl release N`.

**Waiting on the owner** (`db.attention`, used by `list --waiting`, the voice briefing and `close`):

- A hold or a pending approval always counts.
- A `needs_decision`, `needs_approval` or `blocked` step counts until a successful follow-up continues it, its approval is used or denied, or the owner closes the workstream.

| Situation | Result |
| --- | --- |
| Agent ends with an `echo-report` | That status. Never retried. |
| No report | `needs_decision`, with the final text |
| CLI crash, or exit without a result | Requeued up to `max_attempts` (2), resuming the session, with `[retry]` added to the objective. Held instead if an approved action may already have run (`runner.retry_or_close`). |
| Timeout | The process group gets TERM, then KILL after 10 s. Then a report recovery, or `timed_out`. |
| Daemon restarts mid-run | The live agent is re-adopted by pid and start identity (`procinfo.py`). A dead one is judged from its log. |
| `--after N` where N didn't end `done` | `blocked` |

### echoctl, one line each

`bin/echoctl` is a `/bin/sh` shim that runs `echo_daemon.cli:main` under `python3 -I`.

| Command | Does |
| --- | --- |
| `submit "objective" [--agent] [-w WS] [-p PROFILE] [--skill] [--after N] [--budget] [--timeout] [--max-turns] [--model] [--effort] [--outcome] [--expect-refused REQ CMD]` | Queue a task. Defaults are `claude`, `force_hq` and `read_only`; change the workspace default when you adapt it. |
| `list [--waiting]`, `show N [-e]` | Recent and active tasks; one task's result, budget, activity and events |
| `answer N "text"` (alias `followup`) | Reply to a stopped step. Resumes its session as a new step. |
| `steer N "text"` | Clarify queued or running work ([§6](#6-steering-cancellation-follow-ups-approvals)) |
| `cancel N` | Checkpoint, then TERM and KILL its process group |
| `approvals`, `approve N`, `deny N`, `release N`, `close N "why"` | Approval queue, clear a safety stop, retire a settled workstream |
| `note`, `notes`, `wiki "q"`, `wiki-refresh`, `context-stats` | Working notes, wiki search as agents see it, prompt-size report |
| `automerge PR [--owner-approved] [--author] [--extra-round]`, `merges` | Review-then-merge pipeline |
| `restart [--update] [--status]`, `doctor`, `daemon` | Restart or update, setup checks, run in the foreground |
| `claim(s)`, `unclaim`, `handoff`, `docs`, `research-first`, `resources`, `staging`, `import-image`, `image` | Coordination and image inbox, mostly for the Force workspace |

`bin/echo-inspect task ID` gives agents a fixed read-only summary of another task's report (`inspection.py`, SQLite `mode=ro`).

## 3. Provider adapters

`adapters.py` has one class per CLI. Each class has `build(task, ws)`, which returns the argv, and `read(log_path)`, which returns a `RunOutcome(session_id, final_text, error, stats)`.

- **Prompt on stdin.** There is no argv length limit.
- **Output to a log file, never a pipe.** A restarted daemon can then re-adopt a running agent.
- **Spawn:** `runner.launch` uses `Popen(..., stdout=log, stderr=STDOUT, cwd=workdir, env=env, start_new_session=True)`. With `keep_awake` it also runs `caffeinate -i -w PID`.
- **Environment:** `Config.child_env` removes `scrub_env` (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`), so runs bill the subscription login and not pay-per-token API keys.
- **Variables:**
  - Always: `ECHO_TASK_ID`.
  - By profile: a throwaway `ECHO_STATE_DIR`, `CODEX_HOME`, the guard variables.
  - Reviews: `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`.

### 3.1 Claude Code

```text
claude -p [--input-format stream-json --replay-user-messages]   # live steering only
  --output-format stream-json --verbose --permission-mode dontAsk|bypassPermissions
  [--strict-mcp-config]        # unless claude_mcp = "owner"
  [--setting-sources ""]       # sandboxed profiles: no settings files load
  [--max-turns N] [--model M] [--effort E] [--resume SESSION] [--add-dir DIR]...
  --allowedTools RULE... [--settings '{"sandbox": {...}, "env": {"PATH": ...}}'] --disallowedTools RULE...
```

- **Version gate:** `require_sandbox` refuses a CLI older than `[agents.claude].sandbox_min_version`. An old CLI might ignore the sandbox settings and run unsandboxed.
- **Parsing:** `read()` skips nested events (`parent_tool_use_id`). It takes `session_id`, the model from `system/init` (`model_used`), and from `result`: text, `num_turns`, `duration_ms`, `total_cost_usd`, `subtype` and `is_error`.
- **Steering:** clarifications are written to stdin as `{"type":"user","message":{"role":"user","content":...}}` lines (`steering.user_message`).

### 3.2 Codex

```text
# sandboxed profiles, CODEX_HOME = daemon-written home (codex_sandbox.prepare)
codex exec --json --skip-git-repo-check --ignore-rules --strict-config -C WORKDIR \
  -c model="M" -c model_reasoning_effort="E" [resume THREAD] -
# unsandboxed (force_dev) / legacy
codex exec --json --skip-git-repo-check -c sandbox_mode="MODE" \
  [-c features.multi_agent_v2=false -c agents.enabled=false] -c model="M" -c model_reasoning_effort="E" \
  --sandbox MODE -C WORKDIR [--add-dir DIR]... -          # resume: exec <-c flags> resume THREAD -
# reviews add: --ignore-user-config --ignore-rules -c memories.*=false -c web_search="disabled"
```

`read()` collects:

- `thread.started.thread_id` as the session;
- the last `item.completed` with type `agent_message` as the final text;
- `turn.completed.usage`;
- `turn.failed` and `error`.

It then reads the last `turn_context` in the rollout file (`~/.codex/sessions/*/*/*/rollout-*-THREAD.jsonl`, or its copy in a daemon home). That records the model, effort and sandbox that actually ran. If they differ from the request, the step becomes `needs_decision` (`runner.model_mismatch`). Separately, `require_model_cli` refuses a model newer than the installed CLI (`model_min_cli`).

**Live Codex** (`codex_live.py`, `[steering].live_codex`) applies to eligible `force_dev` launches only:

- It runs `python3 -I -S -u codex_live.py MODEL EFFORT RESUME codex app-server --stdio …`.
- It speaks JSON-RPC: `initialize`, then `thread/start` or `thread/resume`, then `turn/start`, with `turn/steer` for clarifications.
- It declines every approval or input request.
- It re-emits exec-style events, so the same parser applies. A stream with no `turn.completed` counts as an error.

### 3.3 Report contract

`context.REPORT_CONTRACT` tells every agent to end with one fenced block tagged `echo-report`:

```json
{"status": "done|blocked|needs_decision|failed", "summary": "...", "questions": [],
 "changed": ["paths or PR URLs"], "verification": "what was checked"}
```

- **Gated profiles** may also report `needs_approval` with `approval: {category, action, commands, paths, reversible, rollback}`.
- **Parsing:** `context.parse_report` takes the last such block and rejects unknown statuses.
- **Optional fields:** `pr_title`/`pr_body` (publishing), `outcomes`, `verdict`/`findings`/`commit` (reviews) and `skill_feedback`.
- **Checkpoints:** `echo-checkpoint` blocks are stored as agent-reported evidence, never as grants.

### 3.4 Budgets, retries, continuations

`budget.py`, `[budgets]`, README "Task budgets". A **budget class** says how much work. The **profile** says what may be touched. A turn is one model response.

| Class | First run | Total turns | Total min | Default for |
| --- | ---: | ---: | ---: | --- |
| `quick` | 10 | 20 | 10 | quick voice questions |
| `narrow` | 40 | 80 | 20 | `read_only` |
| `deep` | 80 | 160 | 45 | `web_research` |
| `synthesis` | 80 | 160 | 45 | `wiki_pr`, reviews |
| `implementation` | 100 | 200 | 60 | `echo_dev` |
| `build` | 200 | 400 | 120 | `force_dev` |

- **Ceilings:** 400 turns and 120 minutes. There is one ledger per task, and retries, extensions and recovery all charge it.
- **Extension:** if results were still new in at least 2 of the last 10 turns and there was no loop signal, the run resumes with up to half its first-run turns, at most twice.
- **Otherwise, report recovery:** a 3-turn resume with tools denied. The shipped `[execution].deterministic_recovery = true` replaces this with a saved-evidence report and no model run.
- **Automatic continuation** (`max_auto_continuations`, 2): a productive step stopped only by turns or time gets a new resumed step with a fresh budget. Never after a safety stop, a cancellation, an agent's own report, or a loop.
- **Loop signals:** the same call with the same result 3 times, 5 errors in a row, repeated denials, or 10 turns with no new result. With `loop_action = "observe"` they only refuse an extension.
- **Codex:** has no turn counter, and its tools can't be denied. Only time limits and `max_codex_commands_per_task` apply.
- **Cost** is recorded, not capped.

Turn counts control resources. **They are not a security boundary.**

## 4. Workspaces and permission profiles

**Workspace** (`[workspaces.NAME]`) is *where*:

| Key | Meaning |
| --- | --- |
| `path`, `lock` | The folder, and its exclusive writer lock. Read-only profiles set `exclusive = false`. |
| `git_worktree`, `base_ref` | Each workstream gets `state_dir/worktrees/task-ROOT`: `git fetch origin`, then `git worktree add --detach … origin/main`. Needs an `origin` remote. Removed without `--force`, and only when the task ends `done`. |
| `lock_per_workstream` | Independent workstreams in one repo run side by side |
| `allowed_profiles` | Checked by `Config.validate_task` |
| `skill_dirs`, `references`, `read_first` | Folders scanned for `*/SKILL.md`; paths with "when to use" |
| `extra_dirs` / `read_dirs`, `rules` | Extra writable or read-only folders; standing rules for the prompt |

**Profile** (`[profiles.NAME]`) is *what may be done*:

| Profile | Commands | Writes | Network | Publishing |
| --- | --- | --- | --- | --- |
| `read_only` | Any, OS-sandboxed | Temp folders and `sandbox_write` caches | None (localhost ports work) | None. Claude also gets the read-only GitHub wrapper. |
| `web_research` | As `read_only` | As `read_only` | Commands offline. Provider-side search: Claude `WebSearch` (`WebFetch` denied); Codex `web_search = "live"`. | None |
| `wiki_pr` | Any, sandboxed | Own worktree (not `.git`), temp | None | The daemon commits, pushes and opens the PR. Wiki paths only. |
| `echo_dev` | Any, sandboxed | Own worktree, temp | None | Daemon PR. The owner authorizes the merge. |
| `force_dev` (example) | Everything, as the owner's own session | Everything | Full | None. Risky categories need approval. |

### 4.1 What enforces each rule

Be precise with the person about which layer holds each rule.

| Mechanism | Code | Enforced by |
| --- | --- | --- |
| `--permission-mode dontAsk` + `--allowedTools` / `--disallowedTools` | `ClaudeAdapter.build` | **Claude Code**, the CLI process, not the model. Deny rules also apply in `bypassPermissions`. Rules match command *text*. |
| Claude Bash sandbox: `--settings` with `sandbox.enabled`, `failIfUnavailable: true`, `allowUnsandboxedCommands: false`, `filesystem.denyRead/denyWrite/allowWrite`, `network.allowLocalBinding`, plus `--setting-sources ""` | `adapters.sandbox_settings` | **OS sandbox applied by Claude Code** (Seatbelt on macOS). Echo never calls `sandbox-exec` itself. Covers Bash and its children. **Read/Edit/Write tools are not sandboxed**, so matching deny rules cover them (`claude_read_denies`, `claude_write_denies`, `edit_scope = "workdir"`). |
| Codex named permission profile. `config.toml` sets `default_permissions = "echo_dev"`, `approval_policy = "never"`, a filesystem map (`deny`/`read`/`write`), a network proxy allowing only localhost, the project `untrusted`, and plugins, hooks, apps and subagents off. Launched with `--ignore-rules --strict-config`. `auth.json` is a symlink that commands can't read. | `codex_sandbox.settings`, `prepare` | **Codex CLI's OS sandbox** |
| `protected_paths`, `protected_reads` (token, `~/.ssh`, `~/.config/gh`, `~/.codex`, `~/.claude.json`, Echo's DB and runs) | config | Both sandboxes, plus Claude deny rules |
| `bin/echo-gh-readonly`: GET-only `gh api`, `repo list/view`, `search repos`, `auth status`, a fixed `gh` path, a minimal env | the wrapper | **The wrapper**, checking the real argv after the shell has parsed it. It is the only command excluded from Claude's sandbox, and only when it is the whole command line. |
| Config contract, for example: commands without approvals require `sandbox_bash`; a read-only profile may contain nothing that writes | `Config.check`, `web_problems`, `launch_problems` | **The daemon**, at doctor, at admission and **at every launch** |
| Daemon publishing: agents never get git write or `gh`; git runs on the real `.git` with hooks and fsmonitor off and `GIT_*` stripped | `runner.publish`, `git_pinned` | The daemon |
| `main` tripwire: `main` moving other than by signed GitHub merges becomes a safety stop | `protect_main`, `runner.check_main` | The daemon, before and after each step. A tripwire, not a wall. |
| Approval categories (`force_dev` only): `echo-guard` symlinked first on PATH as `cm`, `launchctl`, `ssh`…, `ZDOTDIR` to survive zsh `path_helper`, Claude deny rules, and a before/after stat tripwire on watched paths | `approvals.py`, `guard/echo-guard` | **Guard rails plus a tripwire.** Not covered: `bash -l`, absolute paths. The README says an agent with a full shell could step around it. |
| Model, effort and sandbox actually used | `runner.model_mismatch` | The daemon, from the provider's records |
| "Never publish, merge, spend, delete…", the voice-mistranscription note, web content treated as untrusted | `context.build_prompt`, `web_section` | **The model only.** A request, not a control. |
| Claims (who edits which path) | `approvals.claim`, `coordination.py` | Cooperative. Conflicting claims are refused; unclaimed writes are not stopped. |

The README names one residual risk: in `web_research`, a search query, or a page address Codex opens, can carry text the agent has read.

## 5. Context given to an agent

`context.build_prompt` puts these in order:

1. Task number and objective, plus a voice note when the task came by voice.
2. The workspace's path and `rules`.
3. The profile description and limits. Gated profiles get the approval section here (`approvals.prompt_section`).
4. GitHub, web, tools and budget sections.
5. Requested outcomes.
6. `PRINCIPLES`, the owner's rules for every agent, and `EXECUTION_CONTRACT`.
7. References and the `--skill` path.
8. A **skill catalog**: name, one-line use and path (`knowledge.catalog_lines`). Agents open a skill only when needed.
9. Working notes chosen by relevance (`working_notes.py`; see [3. Working notes](3-working-notes-and-digests.md)).
10. Paths of the top QMD wiki hits. Pointers only; a failed search never blocks a launch.
11. The report contract.

Independent reviewers get no notes, memory or search hits.

## 6. Steering, cancellation, follow-ups, approvals

- **Follow-up** (`answer N`, voice `reply_to_echo_task`). `db.create_followup` queues a step that `depends_on` the latest step. It resumes the same session, workspace and profile, with a fresh budget. Approvals don't carry over.
- **Steering** (`steer N`, `steering.py`). A clarification goes to the newest step of the workstream:
  - a queued step: it joins the launch prompt;
  - a running Claude step: written to stdin, confirmed when Claude Code replays it;
  - a running live Codex step: sent with `turn/steer`;
  - anything else: a follow-up step.

  The states are `pending`, `delivered`, `deferred`, `uncertain` and `rejected`. Delivery doesn't prove the agent applied it.
- **Cancellation:** the loop saves a checkpoint, then sends `SIGTERM` to the process group, then `SIGKILL` after 10 s. It signals only while the recorded start identity still matches (`runner.kill`, `signal_owned`). Steps queued behind are cancelled too.
- **Approvals** (gated profiles only):
  - The agent stops with `needs_approval`. Echo records the request, notifies, and can show an Approve / Later / Deny dialog (`osascript`, `[approvals].mac_dialog`).
  - `approve N` (or the voice equivalent) resumes the session for **one** step with that category unlocked. The approval can't be reused.
  - A task can't approve itself: `ECHO_TASK_ID` is set, and Claude denies `echoctl approve`.
  - Shipped categories: `vcs`, `server`, `publish`, `live_data`, `remote`, `destructive`, `spending`, `messages`, `echo_security` (`[approvals.categories.*]`: `summary`, `programs`, `open`, `claude_deny`, `paths`, `watch`). They name Force paths. Write your own list, or don't use gated profiles.

## 7. Scheduling, coordination, claims (brief)

- **Admission** (`runner.start_ready`, `scheduling.py`) checks:
  - dependencies;
  - workspace locks;
  - holds;
  - quota waits;
  - `max_concurrent` (6) and `max_concurrent_writers` (4).

  The two caps count **autonomous work only** (reviews, fixes, children). Owner-directed steps wait only for real conflicts.
- **Order:** voice consultations first, then approved steps, then first in, first out. After three approved steps, one ordinary task gets a turn.
- **Claims** (`echoctl claim`) reserve paths for a workstream. Physical-path conflicts are refused. Stale claims are released from evidence, never by elapsed time.
- **Force-only extras:** shared docs, research-first, resource leases and Unity staging (README "Coordinating concurrent workstreams", "Force workstream"). Skip them unless several writers share one non-git folder.

## 8. Review tiers, cross-provider review, automerge

`automerge.py`, `reviewer_routing.py`, `[automerge]`, README "Review tiers and merge gates".

1. **Publish.** A `wiki_pr` or `echo_dev` task ends `done`. The daemon validates the paths, commits, pushes `docs/echo-wiki-task-N` or `feat/echo-dev-task-N`, and opens a PR from the agent's `pr_title`/`pr_body` (`runner.publish`, `gh pr create`).
2. **Tier.** `review_exempt_paths` skip model review. `boundary_paths` (config, permissions, runner, adapters, skills…) always get the strictest review. Everything else is standard.
3. **Review.** The **other provider** (`reviewer_for`) runs as a fresh `read_only` task with the `reviewer` skill.
   - It reads base and head **by SHA** and reports `verdict`, `findings`, `non_blocking` and `commit`.
   - A verdict for any other commit goes to the owner.
   - Same-provider fallback after verified quota exhaustion sits behind explicit switches, and never applies to `mandatory_cross_provider_paths`.
4. **Changes requested.** A fix step resumes the author's session. At most `max_rounds` (2) reviews.
5. **Merge.** On approval:
   - wait for `required_checks`;
   - recheck head, base and target;
   - `gh pr merge --squash --match-head-commit <reviewed SHA>`;
   - write a note and send a notification.

   The PR is re-read before and after merging. A mismatch becomes a pinned security note.
6. **Who may merge.** Only `eligible_paths` (`wiki/`) and new files under `eligible_new_paths` (`raw/`) merge without the owner. Anything else waits for `automerge N --owner-approved`, or the voice equivalent with a one-time confirmation (`voice_auth.py`).

The `web-check`/Vercel logic (`web_check.py`, `check_policy.py`) belongs to the author's dashboard. Set `required_checks` to your own CI, or to `[]`.

## 9. Restart and update (`activation.py`), notifications

The daemon reads its code and config only at start.

- **Restart.** `echoctl restart [--update]` writes a `restarts` row; tasks can't. The daemon then exits as it would on SIGTERM, and **launchd `KeepAlive` starts it again**. Nothing runs `launchctl`.
- **Supervision check.** A daemon that launchd didn't start refuses to restart (`activation.supervised()`: `XPC_SERVICE_NAME == com.example.echo.daemon`).
- **Update.** `--update` fast-forwards `main` to the exact commit the owner was told. Code that would newly run must be a clean, GitHub-merged `main`, and it must import and pass `Config.check` from a throwaway export.
- **Failures.** A failed start is not rolled back; `echod.log` says why. Agents keep running and are re-adopted.

**Notifications** (`runner.notify`) use `osascript -e 'display notification …'`. They fire when a task ends, at a safety stop and at merges. They are best-effort; the durable record is the database and the briefing. `[daemon].notify = false` turns them off. `memory_alerts.py` adds macOS-only advisory memory-pressure notes.

## 10. `config/echo.toml` walkthrough

| Section | For a new user |
| --- | --- |
| `[daemon]` | **Change** `state_dir` if not on macOS, and set `extra_path` to your CLIs. Lower `max_concurrent` to 1–2. **Keep** `poll_seconds`, `default_max_attempts = 2` and `scrub_env`. `memory_pressure_notifications` is macOS-only. Optional `repo` is the checkout that `restart --update` fast-forwards. |
| `[agents.claude]`, `[agents.codex]` | **Change** `command`; the shipped Codex path is inside a desktop app bundle. Review the dated `models`, `model_ids` and `default_*`. **Keep** the fail-closed gates `sandbox_min_version` and `model_min_cli`, set to versions you verified. Delete the agent you don't use, and fix `reviewer_for`. |
| `[profiles.read_only]` | **Keep.** Point `protected_reads` at your token and credential paths. |
| `[profiles.web_research]` | Optional. Search queries go to the provider. |
| `[profiles.wiki_pr]` | Keep if the wiki is a GitHub repo. **Change** `protected_paths`. |
| `[profiles.echo_dev]`, `[workspaces.echo_infra]` | For agents developing the runner itself. Delete at first. |
| `[profiles.force_dev]`, `[workspaces.force_dev]`, `[workspaces.force_readonly]`, `[approvals]` and its categories, `[releases]`, `[images]`, `[knowledge.memory_dirs]` | **Force-specific: delete**, or rewrite as your own gated workspace |
| `[workspaces.force_hq]` | **Rename** to your wiki workspace and set `path`, `rules`, `references` and `read_dirs`. Update every reference to it: `[knowledge.digest]`, `[automerge].workspace`, `[mcp.voice].allowed` and `consult_workspaces`, and the `cli.py` default. |
| `[wiki]`, `[context]` | **Change** repo, mirror and QMD paths, or remove them. Retrieval then reports itself unavailable and never blocks a launch. |
| `[knowledge.digest]` | `enabled = false` until notes and wiki PRs work |
| `[budgets]`, `[execution]`, `[coordination]`, `[steering]` | **Keep** as shipped. Budgets are pilot values; shorten them if cost matters. |
| `[automerge]` | `enabled = false` at first. Later, set `gh`, `workspace`, `eligible_paths`, `boundary_paths` (your layout) and `required_checks`, and delete `web_checks`/`retired_checks`. |
| `[mcp]`, `[mcp.voice]` | `[mcp.voice].enabled = false` until [5. Phone and voice](5-phone-voice-and-remote-tasks.md) |

**Force paths hard-coded in Python** that you must edit:

- `mcp_server.py`: `FORCE_DOCS_DIR` and the `force:` pages;
- the `automerge.REVIEW` prompt;
- `cli.py` defaults;
- `force_resources.py` and `staging_inventory.py`, which are Unity-only.

Run `echoctl doctor` (`Config.check`) after every edit.

## 11. Install on macOS from the reference copy

These steps are inferred from `bin/install-launchd`, the plist template and `cli.cmd_doctor`. They are untested outside the author's Mac.

1. **Install the tools.** Python 3.11+, git, `gh` (for PRs), and one agent CLI logged in with a subscription, not an API key.
2. **Copy the code.** Put `reference/daemon/` somewhere permanent, for example `~/echo/daemon`. The service runs from there.
3. **Edit `config/echo.toml`** as in [§10](#10-configechotoml-walkthrough), and create the workspace folders it names.
4. **Link the CLI.** `ln -s ~/echo/daemon/bin/echoctl ~/.local/bin/echoctl`, then `chmod +x bin/* guard/echo-guard`.
5. **Run `echoctl doctor`.** Fix every `[!!]` except the launchd line.
6. **Run it in the foreground.**
   - Start `echoctl daemon` in one terminal.
   - In another, submit `echoctl submit "List and summarize the files here" -w YOURWS -p read_only`.
   - Check the result with `echoctl list` and `echoctl show 1`.
7. **Install the service.** Run `bin/install-launchd`.
   - It fills `@PYTHON@`, `@DAEMON@` and `@LOGS@` into `launchd/com.example.echo.daemon.plist.template` and writes `~/Library/LaunchAgents/com.example.echo.daemon.plist`.
   - It then runs `launchctl bootstrap gui/$UID`.
   - The agent runs with `RunAtLoad`, `KeepAlive`, `ThrottleInterval 30` and `ProcessType Standard`. The README measured Background as about 10× slower for CPU work.
   - To undo: `bin/install-launchd --uninstall`.
   - To rename the label, change it in the template, `install-launchd`, `activation.LAUNCHD_LABEL` and `cmd_doctor` together.
8. **Check again.** Run `echoctl doctor`, then submit a long task and `cancel` it.

Stopping the daemon never kills running agents. The next start re-adopts them.

## 12. Tests

The suite uses fake CLIs (`tests/fake_agent.py`, `fake_codex_server.py`, `fake_gh.py`) and temp directories, and makes no model calls. Run it from this repo's root:

```sh
python3 -m unittest discover -s reference/daemon/tests                       # full suite, ~3 min (longer inside an agent sandbox)
python3 -m unittest discover -s reference/daemon/tests -p test_procinfo.py -v # one module
```

Results from this snapshot, 2026-12-28, macOS 14, Python 3.14, with `HOME` pointed at an empty temp folder as a guard against touching real state:

| Run | Result |
| --- | --- |
| Full suite | `Ran 1026 tests`, `FAILED (failures=10, errors=57, skipped=3)`. In the author's own repository layout the same code passes: `Ran 1026 tests`, `OK (skipped=3)`, about 3 minutes on the author's Mac. |
| `test_check_policy.py` alone | `errors=54` (subtests). It needs `web/deployment-inputs.json`, `.github/workflows/web-check.yml` and `.claude/skills/reviewer/SKILL.md` from the author's repo, which are **not in the snapshot**. |
| Re-run with empty stub folders for the shipped workspace paths | `test_daemon` 140 OK, `test_coordination` 36 OK, `test_agent_parity` 15 OK, `test_web_research` 13 OK, `test_procinfo` 9 OK. `test_note_context` 75 with 1 error (the same missing `SKILL.md`). `test_sandbox_parity` 27 with 1 failure, probably an artefact of the temp `HOME` sitting inside `/tmp` (inference). |

All the failures observed trace to files missing from the snapshot or to the test environment, not to daemon bugs. Also expect:

- **Config-shaped tests.** Modules that load the shipped config and assert Force profiles and paths (`test_sandbox_parity`, `test_web_research`, `test_force_resources`, `test_staging_inventory`) fail once you edit the config. Rewrite or delete them; that is not a bug in your build.
- **macOS-only tests** (`sys.platform == 'darwin'`: libproc, APFS) skip elsewhere.
- **Opt-in live tests:** `ECHO_CODEX_SANDBOX_CLI=<codex>` runs the real Codex sandbox; `ECHO_UNATTENDED=1` runs a 45-minute soak.

## 13. Minimum viable runner

Build or extract the smallest useful piece first and show it working. Then add the steps in order. Each step is useful on its own.

| Step | Add | From | Proof |
| --- | --- | --- | --- |
| 1 | Queue: SQLite `tasks` (objective, agent, workspace, profile, status, session_id, pid, log_path, result fields) and `events` | `db.py` subset | `submit`, `list` and `show` work without a daemon |
| 2 | One adapter (Claude **or** Codex): argv, prompt on stdin, log file, session and final text | `adapters.py` | A task reaches `done` |
| 3 | Report contract, `parse_report`, "no report" → `needs_decision` | `context.py` | A vague task ends with questions |
| 4 | `read_only` profile: CLI OS sandbox, `failIfUnavailable`, no settings files, credential denies, version gate | `sandbox_settings`, `codex_sandbox.py`, `Config.check` | Writing to the project and reading `~/.ssh` are both refused, and tests still run |
| 5 | Limits: timeout with process-group TERM→KILL, `--max-turns`, `cancel` | `runner.launch`, `kill`, `reap` | A 60 s timeout stops a long task |
| 6 | Daemon loop and a login service; re-adopt agents by pid and start time | `run_forever`, `procinfo.py`, the plist | Restarting mid-task still records the result once |
| 7 | Follow-ups that resume the session; `--after` | `db.create_followup` | A `needs_decision` task continues |
| 8 | Skill catalog and references in the prompt | `discover_skills`, `knowledge.catalog_lines` | The agent opens the right skill |
| 9 | Budget classes (one ledger, report recovery) | `budget.py` | `show` reports turns and minutes |
| 10 | A writing profile in a worktree, published by the daemon | `prepare_workdir`, `publish` | A PR exists; the agent had no git write access |
| 11 | Cross-provider review, merged by the owner | `automerge.py` subset | A verdict pinned to a SHA |
| Later | Notes, steering, MCP/voice, approvals, automerge without the owner | the rest | Each with its own test |

Start with one task at a time, `read_only` only, no automatic continuations, no automerge, no voice, and API keys scrubbed.

> **Explain to the person: decisions before turning it on**
>
> - **Folders.** Which folders the assistant may read, which it may change, and what it must never see (passwords, keys, private files). Anything it may change should be backed up or kept in git.
> - **Time and number.** How many minutes one job may run (20 for a question and 60 for writing is a common start), and how many jobs may run at once. One is fine.
> - **Who approves.** Start with you approving every change. Later you can let a second AI review notebook-only changes and merge them, and you hear about it afterwards.
> - **Always yours.** Spending money, messaging as you, deleting, and publishing anything public. The runner tells the assistant not to do these. Only the computer's sandbox actually stops it, and only for jobs that use the sandbox.
> - **Stopping.** `echoctl cancel N` stops one job. Uninstalling the background service stops everything.
