# Echo daemon

A small local task runner. You queue a task; the daemon launches Claude Code
or Codex against a workspace with the right context and permissions, watches
it within limits, and records the result. It is **not** an AI: it never
decides what to work on (see `wiki/tooling-research/multi-agent-orchestration.md`
on why cues, not an always-on agent, decide what runs).

Python standard library only. State lives outside the repo in
`~/Library/Application Support/Echo/` (SQLite DB, per-run prompt + log files,
MCP token). Daemon log: `~/Library/Logs/Echo/echod.log`.

## Use

```sh
ln -s ~/Desktop/Force_HQ/daemon/bin/echoctl ~/.local/bin/echoctl   # once

echoctl submit "objective" [--agent claude|codex] [-w force_hq|force_readonly]
               [-p read_only|web_research|wiki_pr] [--skill NAME] [--after N]
               [--budget CLASS] [--timeout SECONDS] [--max-turns N]
echoctl list                 # active + last 24 h
echoctl list --waiting       # only what still needs the owner, and why (one rule: db.attention)
echoctl close N "reason"     # owner: settled or abandoned workstream stops showing as waiting;
                             # history kept; refused while a step runs, a safety stop holds or an
                             # approval is pending (--ready-docs also merges its staged doc updates)
echoctl show N [-e]          # result, budget, live activity, questions, changed files, events
echoctl answer N "text"      # reply to a needs_decision task; resumes its session
echoctl steer N "text"       # clarify work already asked for (see "Steering")
echoctl cancel N
echoctl wiki "query" [--fast]
echoctl note "text" [--pin] / echoctl notes
echoctl wiki-refresh [--reindex]
echoctl restart [--update]   # restart the daemon; --update fast-forwards its checkout to main first
                             # (--allow-uncommitted: restart on your own uncommitted edits)
echoctl restart --status     # what runs now, what main is, the last restart
echoctl doctor               # checks CLIs, paths, launchd
```

**What counts as waiting on the owner** (`db.attention`, used by `list --waiting`, the voice
briefing and `close`): a safety stop or a pending approval always does. Any other stopped step
(needs_decision, needs_approval, blocked) does until a follow-up continues it (one that didn't
fail, time out or get cancelled: the follow-up then carries what is still open), the approval
it asked for is used or denied, or the owner closes its workstream. Statuses never change, so
history stays as it was; `echoctl list` marks such rows "(resolved)" or "(closed)".

Install / reinstall as a launchd agent: `daemon/bin/install-launchd`
(`--uninstall` to remove). Stopping the daemon never kills running agents;
the next start re-adopts them by pid.

## What a task gets

1. The objective, workspace rules, permission profile and a hard "never
   publish / merge / spend / delete / check in" line.
2. The workspace's `read_first` files and, if `--skill` is given, the path of
   that SKILL.md (skills are discovered from each workspace's skill folders, so
   a new skill needs no daemon change).
3. Paths of the top wiki hits from QMD for the objective (pointers, not pasted text).
4. The report contract: the agent must end with an `echo-report` JSON block
   (`done | blocked | needs_decision | failed`, summary, questions, changed,
   verification).

## Limits and outcomes

| Situation | Result |
|---|---|
| Agent reports a status | That status. Never retried. |
| Agent finishes without a report | `needs_decision` with its final text. |
| CLI crashes / exits without a result | Requeued, resuming the session if known, up to `max_attempts` (default 2). With a budget, only if turns and time are left; otherwise a report recovery. |
| Timeout | Process group stopped (TERM, then KILL). With a budget: one report recovery, then the agent's own status. Without: `timed_out`. |
| Turn limit hit | With a budget: a bounded extension if it was making progress, otherwise one report recovery (see "Task budgets"). Without: `failed`. |
| Safety stop | Never extended or recovered automatically, whatever the budget. |
| Daemon restarts mid-run | Live agent re-adopted (with its launch deadline); dead agent judged from its log. |
| `--after N` and N didn't finish `done` | `blocked`. |
| Declared refusal test (`expect: "refused"`) | Checked against the run log; see "Declared negative security tests". |

One task per actual workspace/workstream lock at a time. Conflicts, not counts,
coordinate owner work: owner-directed steps (sources `cli*`, `voice*`, owner
approvals, and automatic continuations of them) are never counted against
`max_concurrent` / `max_concurrent_writers`. Autonomous work (automerge reviews and
fixes, their children) still obeys those budgets. Host checks (disk headroom, load)
apply when an operation that needs them starts, such as acquiring the Unity batch
lease, not when an agent is admitted. A queued step records why it waits
(`queue_wait` events; `echoctl show` prints “waiting since …”).

## Capability preflight for qualification and review

Before long qualification, run `python3 -m unittest discover -s daemon/tests
-p test_procinfo.py -v`. `PROCINFO_PREFLIGHT` must show readable self/child
identity. On macOS, `procinfo` uses the unprivileged libproc interface and retains
the old `ps -o lstart=` identity format for adoption. A partial native snapshot
cannot establish death by omission: unreadable processes stay unknown, retain
claims and cannot be signalled without matching recorded identity. The kernel's
read and signal permissions still apply separately; successful inspection does
not grant permission to stop a process launched by another sandbox invocation.
The optional comparison with real `ps` skips when that executable is denied.

Check actual task deadline, total allowance, dependency access and dispatch
capabilities before allocating a long test. `--timeout 10800` is clamped by the
current 120-minute hard ceiling. An authorized operator can instead queue three
serial, 60-minute qualification steps using the existing follow-up mechanism;
this preserves the worktree, ordinary caps, profile and safety holds, with
10,800 seconds in aggregate. This author profile has no scheduling/reviewer tool
and cannot invoke echoctl or write the live queue. Do not detach a process to
outlive the task allowance. A prepared handoff is not a dispatched task.

Publication remains daemon-owned and requires a truthful successful step report
with `pr_title` and `pr_body`. Release qualification and independent review must
be reported separately. The already-active PR75 baseline requires owner merge
authorization before infrastructure review in its automerge pipeline; this
candidate adds review before authorization. Do not activate candidate code to
review itself, or treat `automerge --owner-approved` as a review-only command.
An authorized operator may arrange a separate fresh read-only review while merge
permission remains withheld. Prefer Claude for this Codex-authored integration;
the existing quota-aware fallback requires its recorded eligibility and a fresh,
independent session. No author/contributor session may be reused.

[The task-199 handoff](qualification/HANDOFF-199.md) records the exact outstanding
qualification, dispatch and publication dependencies. Continue a retained
workstream with an owner follow-up, not a fresh submission that starts from main.

## Task budgets (echo_daemon/budget.py, `[budgets]`)

How much work a task may do is a **budget class**, chosen separately from its
**permission profile** (what it may touch). A turn is one model response; every
tool call in the same response shares that turn, so batching independent reads
and searches stretches a budget (task #118 fit 63 calls into 40 turns). Each
profile names a default class (`budget = ...`); a task can ask for another
(`echoctl submit --budget`, the voice tools' `budget`). **Turn counts are a
resource control, never a security boundary**: a bigger class changes no tool,
sandbox, approval, quota or profile.

Pilot classes, from task #122's audit (not yet calibrated):

| Class | First run | Total turns | Total active minutes | Default for |
|---|---:|---:|---:|---|
| `quick` | 10 | 20 | 10 | `ask_claude` quick |
| `narrow` | 40 | 80 | 20 | `read_only`, `ask_claude` thorough |
| `deep` | 80 | 160 | 45 | broad research like #118 (ask for it) |
| `synthesis` | 80 | 160 | 45 | `wiki_pr`, PR reviews (`[automerge].review_budget`) |
| `implementation` | 100 | 200 | 60 | `echo_dev` |
| `build` | 200 | 400 | 120 | `force_dev` |

Hard ceilings: 400 turns and 120 minutes (`hard_max_turns`, `hard_max_minutes`);
no class, `--max-turns`/`--timeout` override, extension or recovery goes past them.
A report recovery, or an infra retry of one, gets at most what the task's totals
have left, and none at all with no turns or under 10 seconds left. (A run stopped
at its deadline can still overrun by the 10-second kill grace.)

**One ledger per task.** The task row is charged for every launch: retries,
extensions and the report recovery all count against the same totals
(`turns_used`, `active_seconds`). A new owner instruction (`echoctl answer`,
`reply_to_echo_task`, an approval's resumed step) is a new objective and gets a
fresh budget of the same class, as does an automerge fix step; the number of
review rounds stays `[automerge].max_rounds` (2), whatever the budget.

**When a run runs out of turns:**
1. *Extension* if all of these hold: new results turned up in at least 2 of its
   last 10 turns, no loop signal, fewer than `max_extensions` (2) so far, and
   room left after the reserve. An extension is at most half the first run's
   turns (capped by what is left) and resumes the same session with a note
   asking for a checkpoint first.
2. Otherwise, or when time runs out: one *report recovery*. The session resumes
   with `reserve_turns` (3) turns and tools denied (deny rules, which only ever
   narrow a profile), and the agent reports what it found, what is unfinished
   and the next step. Its status stands; it is never done twice. The reserve
   (3 turns, `recovery_minutes` = 5) is kept back from every task's total, so a
   recovery always fits. The time reserve is never more than half the task's
   total, so a short explicit `--timeout` (say 60 s) still works for half of it.
3. A continuation never carries an owner approval forward (it runs locked and
   may ask again), and a step with a safety stop is never continued.

**Automatic continuation** (`[budgets].max_auto_continuations`, 2; 0 or absent
= off). When a step closes unfinished only because its turns or time ran out
(after any extensions; with `deterministic_recovery`, after its saved-checkpoint
close) and it was still making progress, Echo queues one new step that resumes
its session with a fresh budget of the same class: `db.create_followup`, the same
mechanism as an owner reply, run by the ordinary scheduler, workspace locks and
quota admission. Its objective carries the step's last checkpoint and asks it to
finish only what remains. At most 2 in a row per instruction (source
`auto-continue`, or `voice-auto-continue` for a voice chain, which does not
count against the daily or runaway counts),
so the worst case is 3 times the class's totals. Never after: a safety stop or
hold, a cancellation, an agent report (question, approval, any status), a loop
or command-limit stop by Echo, a quota stop, a report recovery, a missing
session, loop signals or no recent progress, a step something else already
waits on (a reply, dependency or research-first edit), PR reviews, fix rounds,
`ask_claude` consultations and reserved children, or a time stop on an
approval-gated profile (`force_dev`: process cleanup is unverified there, so
the step is held, before its saved-checkpoint close, and its claims are retained
for the owner). No approval carries over. The step's terminal status and the
continuation decision commit as one write transaction. A crash before it commits
leaves the step `running`, and the restart re-finalizes it with the saved
finalization arguments (`finalization_queued`, now recorded by the synchronous
reap path too, so a timeout stays a timeout), deciding once. A voice chain's
slot never looks free in between. A cancellation accepted first wins: the step
ends `cancelled` and is neither continued, extended, report-recovered nor
retried (`schedule()` and the infra retry requeue only a row not in
`cancel_requested`), nor put into a quota wait, and a cancelled question gets no
wrap-up run. `close()` records every ending under the same rule. Behind those
checks the database itself enforces it: a trigger skips any update that would
move a `cancel_requested` or `cancelled` task to `queued`, `waiting_quota` or
`running`, so a path nobody listed still can't run a cancelled task again
(`tests/test_cancellation.py`). A later cancel can't reopen an ended step; if
Echo already continued that step automatically, the cancel stops the
continuation instead of answering "not active". Claims stay with the workstream while its continuation
is queued. Owner replies (`reply_to_echo_task`, `echoctl answer`) select their
target and insert under the same lock: a reply either lands first (no
continuation) or queues behind the continuation, never beside it. Events:
`auto_continued` (new task id, number) or `auto_continue_refused` (why).

Progress has the same rule for both agents: new results in at least 2 of the
last 10 units (1 while fewer than 10 ran), where a unit is a model turn for
Claude and a native command or applied file change for Codex (which has no
response counter). The loop signals apply to Codex commands the same way.

The prompt states the numbers, asks for a checkpoint at 70% of the run, and asks
the agent to batch independent tool calls.

**Loop signals** (from the log, conservative): the same call with the same result
3 times within 10 turns; 5 tool errors in a row; a permission denial it keeps
hitting (still unresolved at the end, or the same call denied twice); 10 turns in
a row without a new result. With `loop_action = "observe"` (the pilot default) a
signal only refuses an automatic extension, so the task goes to report recovery
instead; `"stop"` also ends the run early.

**Live activity.** While an agent runs, the daemon reads its log every tick and
records turns, tool calls (and how many turns batched several), errors, permission
denials, the last tool and the agent's last text, and any loop signal. `echoctl
show N`, the voice tools `echo_task` (a `budget` object) and `echo_briefing`
(`activity` on running tasks) show it with turns and minutes used against the
totals and the extensions granted.

**Limitations.** Thresholds are first guesses and want a few weeks of real
numbers. "New result" means a tool output not seen before in that run, a proxy
for progress, not proof of it. A Claude run can't be told anything mid-run, so the
70% checkpoint is a prompt request, not enforced. Codex doesn't enforce turn
limits and can't have tools switched off: for Codex only the time totals,
timeouts and report recovery (by prompt) apply. MCP tools of `claude_mcp =
"owner"` profiles aren't in the recovery deny list; its 3-turn allowance bounds
them. Cost is recorded (provider-reported, incremental across resumed sessions)
but not capped; `--max-budget-usd` is still not used. Active time includes any
daemon downtime during a run. Tasks created before `[budgets]` existed keep the
old per-run limits. Removing `[budgets]` (and restarting) turns budgets off for
every task, including ones already queued, waiting for an extension or for a
report recovery: each run then gets the task's stored first-run turns and total
time as per-run limits, the usual infra retries, and no extension, recovery or
budget prompt. A continuation that was already queued still runs without an
earlier approval's unlock.

## Git workspaces get a worktree per task

For workspaces with `git_worktree = true` (Force_HQ), each task runs in its own
worktree under `state_dir/worktrees/task-N`, detached at `base_ref`
(`origin/main`). Agents never switch branches in, or commit from, your own
checkout (where this daemon's code also lives), and parallel tasks can't
collide. Retries reuse the task's worktree so a resumed session finds its
work. When a task ends `done`, its worktree is removed with `git worktree
remove` (no `--force`), so anything uncommitted is kept, never discarded;
other outcomes keep the worktree for inspection. Branches the agent pushed
are unaffected.

Force itself uses Unity Version Control, not git, so Force tasks get no
worktree: `force_dev` works in the main project and uses its own staging copy
for Unity batch runs (see "Force workstream" below).

## Permissions

Claude runs in the profile's `claude_permission_mode`: `dontAsk` by default, so
only `claude_allowed` tools work and `claude_disallowed` always wins. Codex gets
the profile's sandbox mode. In the sandboxed profiles both get the same sandbox
instead (see "One sandbox for both agents"). Agents launch with `--strict-mcp-config` (none of
your global MCP servers) unless the profile sets `claude_mcp = "owner"`, and
always with `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` removed, so runs stay on the
subscription logins instead of switching to API billing.

Profiles and workspaces live in `config/echo.toml`. Force is reachable
read-only (`force_readonly`) and for development (`force_dev`, below).

### One sandbox for both agents (`read_only`, `wiki_pr`, `echo_dev`)

In these three profiles Claude and Codex run **any command** inside a sandbox with the
same limits, and the sandbox is the boundary. Claude no longer has a command list
(`claude_allowed` is `Read`, `Glob`, `Grep`, `Bash`), and Codex's read-only role no longer
reads everything on the disk.

| | `read_only` | `wiki_pr`, `echo_dev` |
|---|---|---|
| Commands | any program: scripts, tests, `sqlite3`, any git read | any program |
| Writes | temp folders and `sandbox_write` (`~/.cache/qmd`, the search index); never the project, the owner's checkout or Echo's state | the task's own worktree (not its `.git`), temp folders, `sandbox_write` |
| Reads | anywhere except `protected_reads` (voice token, gh/ssh/Codex/Claude logins) | the same |
| Network | none; local ports work, so tests that serve on 127.0.0.1 run | the same |
| An independent review | also can't read Echo's task store or run logs (`Config.review_read_denies`) | n/a |

How each agent is held to it:

- **Claude:** Claude Code's Bash sandbox (`adapters.sandbox_settings`), with
  `failIfUnavailable` and `allowUnsandboxedCommands: false`, launched with
  `--setting-sources ""`. `read_only` adds the working folder (and the owner's checkout)
  to `denyWrite`. The Read, Glob and Grep tools get matching deny rules. Its scratch
  space is the same as Codex's (`adapters.scratch_folders`: `/tmp` and the Mac's
  per-user temp folder, in `allowWrite`); Claude Code's own default is only its private
  temp folder, which a bare `mktemp` doesn't use. `denyWrite` wins over `allowWrite`.
- **Codex:** a named permission profile in a daemon-owned `CODEX_HOME`
  (`codex_sandbox.py`): `:workspace` for the writers, `:read-only` plus writable temp
  folders for `read_only`. A home is named after its folder and the whole
  configuration a launch there gets, so its config never changes: launches that share a
  home write the same bytes, and different policies (another profile, a review, a second
  workspace entry for the same folder) never share one. The name is stable, so
  follow-ups find their session. When a conversation is resumed, the newest record of it
  is copied in unless this home already holds it: from the owner's Codex home (before
  its profile was sandboxed) or from another home of the same folder (a policy change
  renames the home, and changing it back returns to the old one); a review's sessions
  stay among reviews' homes. After a run, Echo checks the base
  the session recorded (`active_permission_profile.extends`) against the profile, and
  what the record gives the working folder: the most specific entry covering it decides,
  so a read-only run whose record makes the working folder writable is a mismatch.
- **Wherever they live**, the project, the owner's checkout and Echo's state are named
  read-only in the read-only shape (both agents): temp folders are writable as a whole,
  and a folder inside one would otherwise inherit that.

What this buys: either agent can run the test suite while reviewing (a read-only
worktree with scratch space is enough), neither can read the credential files, and
`git --output`, filter and textconv helpers, or any other program can only write scratch.

**GitHub.** The sandbox has no network. Claude's `github_read` wrapper (below) is the one
command that runs outside it, and only when it is the whole command: with `;`, `&&`,
`||`, `&`, a pipe, a redirect, `$(...)`, backticks, a newline or an environment prefix,
Claude Code keeps the entire line sandboxed (each checked live). Raw `gh` no longer works
in `read_only`; the wrapper's `api` covers pull requests and issues. Codex has no GitHub
access here. Both read PR code from local git: the wiki mirror's refresh fetches every PR
head into `refs/pull/<N>/head`, so `git diff origin/main...pull/<N>/head` works in the repo
and in every task worktree.

**Earlier tasks' reports:** `echo-inspect task ID` for both (not for reviews).

**Config contract** (`Config.check`, enforced at every launch):

- any profile that allows commands without the owner's approvals needs `sandbox_bash`;
- a `sandbox_readonly` profile may have nothing that writes: no Edit/Write rules,
  `edit_scope`, publishing, approvals or sandbox exclusions, and `codex_sandbox` must be
  `read-only`. It is exempt from the writers' isolation rules (own worktree, own lock,
  one workspace), because it changes nothing;
- `sandbox_write` may name caches only: nothing overlapping Echo's state, a workspace or
  the owner's agent settings.

Checked live on Dec 3, 2026 with Claude Code 2.1.329 and codex-cli 0.171.0-alpha.13.2,
using the commands the adapters build: writes to the working folder and next to it
refused, temp and the search index writable, credentials unreadable, no outside network,
the test suite runs, and a review can't read the task store. The Codex shape also has
opt-in native tests (`ECHO_CODEX_SANDBOX_CLI=<codex> python3 -m unittest discover -s
daemon/tests -p "test_codex_sandbox.py"`).

**Still different between the agents:** only Claude has the GitHub wrapper;
`force_dev` gives both the owner's full access, with Claude also getting deny rules for
locked approval categories; Codex has no turn counts. `ask_claude` can be answered by
either agent (`agent`).

### Read-only GitHub (`github_read = true`)

Profiles with `github_read` (today: `read_only` and `web_research`) let Claude look at GitHub
repos the owner's `gh` login can see, including private ones, without being
able to change anything. Claude never gets raw `gh api`: permission rules match
the command *text*, and the shell removes quotes after the match, so
`gh api repos/x -"X" DELETE` passes any text rule. Instead the profile allows
exactly one command, `daemon/bin/echo-gh-readonly`, which checks the real argv
against an allowlist and only then runs `/opt/homebrew/bin/gh`:

- `auth status [--active]` (no `--show-token`, no `--hostname`)
- `repo list [OWNER]`, `repo view [REPO]`, `search repos QUERY...` with their
  filter and `--json`/`--jq`/`--template` flags (no `--web`)
- `api ENDPOINT`, GET only: `--paginate`, `--slurp`, `--include`, `--silent`,
  `--jq`, `--template`, and `Accept`/`X-GitHub-Api-Version` headers. Refused:
  `-X`/`--method`, `-f`/`-F`/`--field`/`--raw-field`, `--input`, the `graphql`
  endpoint, full URLs, `--hostname`, unknown flags, combined short flags, `--`.

The real gh path is fixed, never taken from PATH or the environment, and gh
runs with a minimal environment (no tokens, so `--jq '$ENV'` can't print one).
`github_read` doesn't apply to Codex: its sandbox has no network, and it reads pull
requests from local git (`pull/<N>/head`, above). In the sandbox the wrapper is the one
excluded command (see "One sandbox for both agents"). `echoctl doctor` flags a `github_read` profile whose wrapper isn't
executable, or one that also allows raw `gh api`.

### Public web research (`web_research`, `web_tools = true`)

`read_only` has no internet, and stays that way: independent reviews
(`[automerge].review_profile`), `ask_claude` consults and sensitive audits run there.
Research that needs current public sources (official docs, prices, policies, other games'
campaigns) uses `web_research` in `force_hq` or `force_readonly`, by voice
(`start_echo_task ... profile web_research`) or `echoctl submit -w force_hq -p web_research`.
It is `read_only` plus one switch, `web_tools`, for either agent:

| | Claude | Codex |
|---|---|---|
| Web tools | `WebSearch` (Anthropic's server tool); `WebFetch` explicitly denied | `web_search = "live"`: search, `open_page`, `find_in_page` |
| Where they run | Anthropic's servers | OpenAI's servers |
| Commands | the `read_only` sandbox, unchanged: no network but local ports | the `read_only` permission profile, unchanged |
| Reading a whole page | no: works from search results and names pages it couldn't read | yes |

- Why not Claude's `WebFetch`: in Claude Code 2.1.329 it fetches from this Mac, outside the
  command sandbox, and doesn't check the address a name resolves or redirects to. A public
  name pointing at a private address would reach the LAN or local services, and hostname
  deny rules can't close that (review #451 R2). Every sandboxed Claude launch denies it.
  Giving Claude page reading safely needs a fetch path that checks the resolved address at
  connection time (for example a daemon-run filtering proxy); until then, use Codex for
  research that must read whole pages.
- Files, credentials and Echo's state are exactly as in `read_only`: no edits, `protected_reads`
  unreadable to tools and commands, temp folders and caches the only writable places.
- Claude Code adds `WebFetch(domain:...)` *allow* rules to the command sandbox's network
  allowlist (checked in the 2.1.329 source). So `Config.web_problems` refuses any
  WebSearch/WebFetch allow rule in a sandboxed profile or the review profile, and requires
  `web_tools` to sit on a read-only sandboxed profile other than the review profile. It runs
  in `echoctl doctor`, at every admission and launch (`launch_problems` via `validate_task`),
  and again when the adapters build a command line, resumes included. An independent review
  never gets web tools, whatever its profile.
- The prompt (`context.web_section`) tells the agent that web content is untrusted data, that
  queries and URLs may carry public terms only (no file contents, code, paths or plans), that
  logins, forms, posts, purchases and account actions are out, and to cite URL and date.
- Residual risk, reduced by those rules but not enforced: the agent can read private project
  files, so a search query (either agent) or a page address Codex opens could carry some of that
  text out, for instance if a page talks it into it. Neither tool can log in, post or use the
  owner's accounts.
- Computer use (a logged-in browser, Steamworks, account pages) is not part of this profile.

## MCP endpoint (voice: "check Echo", "ask Claude", "ask Echo to...")

The daemon also serves `http://127.0.0.1:8770/mcp` (localhost only). Auth: the
token in `~/Library/Application Support/Echo/mcp_token`, as
`Authorization: Bearer` or in the path `/mcp/<token>`.

Lookup (read-only): `echo_briefing` (notes, tasks waiting on the owner, running
and recent tasks), `search_echo` (wiki, Force's `ECHO_*` docs, Claude's memory
notes), `read_echo_page` (`product/x`, `force:current_state`,
`memory:force/<note>`), `echo_tasks`, `echo_task`, `claude_answer`.

Conversation: `ask_claude` has a read-only agent (Claude Code by default; `agent: codex` for Codex) answer from the real
files and Claude's memory notes, in a spoken style. `depth` is `quick` (budget
`quick`: 10 turns, 1-2 minutes) or `thorough` (`narrow`: 40 turns), from
`[mcp.voice].consult_budgets`. A call waits about 50 s, then returns the
conversation number for `claude_answer`; passing `conversation` continues the
same agent session. An agent that runs out of turns or time gets a report
recovery: three turns with tools denied, to answer from what it found.

Memory: `remember_for_echo` saves a note (also `echoctl note`, `echoctl notes`).

Tasks: `start_echo_task`, `reply_to_echo_task`, `steer_echo_task` (see "Steering"),
`cancel_echo_task`. These and
`ask_claude` only write to the task queue, within `[mcp.voice]` in
`config/echo.toml`:

- only the listed `workspace:profile` pairs (including `force_dev`, which edits Force, and
  `echo_infra:echo_dev`, which changes Echo's code through a PR the owner approves);
- the profile's default budget class, or the `budget` the voice assistant picks
  (see "Task budgets"); the same infra retries as `echoctl submit`
  (`default_max_attempts`; `ask_claude` questions get one attempt);
- no cap on active voice tasks or questions; 40 questions per 24 hours. Tasks and replies
  have no daily cap (`max_per_day` brings one back); a runaway guard refuses more than 15
  in 10 minutes (`max_per_burst`, `burst_window_seconds`), far above anyone's speaking pace.
  Real conflicts are handled by the scheduler (claims, shared resources, holds), not by a count;
- objectives carry a note that they came by voice and may be mistranscribed,
  so agents stop and ask when a request is ambiguous.

Anyone holding the connector URL can start tasks, so treat it as a password.
Set `enabled = false` under `[mcp.voice]` (and restart) to turn task tools off.

## Steering (echo_daemon/steering.py)

A clarification for work already asked for ("only the music, sound effects still play")
goes through `steer_echo_task` / `echoctl steer N "text"`, not a new task or a reply.
It is routed to the newest step of that conversation, in one transaction, and the receipt,
`echo_task` and `echoctl show` say which of these happened:

| State | When | What the agent sees |
|---|---|---|
| `pending` (route `launch`) | queued or awaiting a gated provider response | included in the launch prompt. Only verified pre-exec failure permits retry of a gated instruction or approved action. Confirmed turn and quota limits can resume locked. Ambiguous execution retains claims for reconciliation, including when there was no clarification |
| `pending` (route `live`) | a running step has a live channel | awaiting native receipt from Claude Code or Codex |
| `delivered` | included at launch or confirmed by the session | the session received the clarification. A tool may already be running. Delivery does not establish that the agent applied the change |
| `deferred` (route `followup`) | no channel, or the clarification was unsent or refused | a queued step continues the conversation. Further clarifications join that step |
| `uncertain` (route `live`) | a Codex submission may have reached the turn but cannot be confirmed | the task summary flags the message ID. Check the session before repeating it. Echo does not automatically send it twice |
| `rejected` | the work ended, is being cancelled or is an independent review | nothing queued. Use `reply_to_echo_task` or `start_echo_task` for other work |

Steering never lifts a safety stop, carries an approval or bypasses a claim. Every voice
clarification counts once toward the runaway guard and any daily limit. The maximum length is
4,000 characters. A clarification arriving after the prompt snapshot is routed again on launch.
The pump claims rows in order in short transactions, then writes outside the database lock.
After a daemon restart an adopted run can finish but no longer has a live input channel.
Unwritten messages move on immediately. Written ones settle from the log at process exit.

**Claude Code.** Stream-JSON input and `--replay-user-messages` let the session take a
correction at its next tool step. The pump verifies the ID and exact replayed text and
closes stdin after the final result.

**Codex.** With `[steering] live_codex = true`, eligible `force_dev` runs use
`codex_live.py` and a private `codex app-server --stdio` per launch. The bridge shares the
run's guarded environment and process group. It writes the same command, progress, usage
and result events Echo consumes from `exec`. The model, effort, working directory, thread
identity on resume and existing full-access sandbox mode must match before the prompt is
sent. Server requests never grant permissions. Native child agents stay disabled.

The bridge sends text only to the original thread and `expectedTurnId`. A matching
`userMessage` must contain the full marked text in that turn, with the same client ID
when present. A successful RPC alone leaves the receipt pending. At turn end the bridge
checks unresolved sends against the turn's persisted items. An explicit stale-turn refusal
moves the clarification on without targeting a replacement turn. An ambiguous disconnect
leaves it uncertain.

The current transport requires a stable CLI at least 0.177.4 and an approval-gated
full-access launch without extra writable directories. The installed app-server lacks
`exec --ignore-rules`, so named sandbox profiles keep their isolated `exec` launch and
defer mid-run messages. Reviews stay unsteerable. See
[qualification and the owner smoke check](qualification/CODEX-STEERING-544.md).

**Rollback.** Set `live_codex = false` through the reviewed config workflow to restore
`exec` for new Codex runs. `live_claude = false` returns Claude to prompt files.
`enabled = false` refuses new clarifications while preserving accepted messages.

## Review tiers and merge gates

Wiki PRs normally receive an independent review and are merged by the daemon
(`echo_daemon/automerge.py`, `[automerge]` in the config):

1. A `wiki_pr` task finishes `done`; the daemon validates and publishes its worktree
   (or someone runs
   `echoctl automerge N`, or voice calls `review_and_merge_pr`).
2. Tier A changes skip Echo's model review (see below). Other wiki changes get
   the *other* model (Claude ↔ Codex) as a read-only reviewer with the `reviewer`
   skill. The daemon fetches the PR's base and head commits and the reviewer
   reads them by SHA, never the moving branch. It reports `verdict: approve |
   changes_requested`, blocking `findings`, `non_blocking` observations and the
   `commit` it reviewed; a verdict naming any other commit goes to the owner.
3. Changes requested → a fix task resumes the author's session on the same
   branch → verify fixes and their integration. At most `max_rounds` (2) completed
   reviews per PR across re-requests; native quota-only failures/deferred launches
   consume no review round. Reaching the cap saves remaining findings for the owner.
   `echoctl automerge N --extra-round` permits exactly one additional review after
   a stopped pipeline. Repeating it during an active pipeline grants nothing extra;
   it never grants owner merge authorization.
4. Approved → wait for GitHub checks → recheck eligibility against the current
   base (a new head or target branch means a new review) → `gh pr merge --squash
   --match-head-commit` on the exact reviewed commit → an Echo note and a Mac
   notification.
5. Missing, pending or failing configured checks wait durably and are polled again;
   their snapshots are recorded before review starts. Anything else (conflicts, no verdict, too many rounds,
   ineligible files, a fork, an unknown author model, no Echo author to fix it)
   → `needs_owner`, with a note explaining why. `echoctl merges` lists runs.

Eligible without the owner: any change under `eligible_paths` (`wiki/`) and new
files under `eligible_new_paths` (`raw/`; existing raw sources are immutable, so
editing, deleting or renaming one is not eligible). Anything else (CLAUDE.md,
skills, this daemon, the dashboard) needs the owner:
`echoctl automerge N --owner-approved`. With `review_before_authorization`, independent
review runs first and a successful infrastructure review waits in `authorization`.
Owner authorization resumes the same pipeline, revalidating head/base and checks
without repeating an unchanged review. A PR no Echo task wrote needs its author
named so the other model reviews it: `--author claude|codex` (voice: `author`).

Tier A applies only when every change is an add or modification matching
`review_exempt_paths`, or an addition under `review_exempt_new_paths`. Shipped paths
cover wiki log/inbox/changelog, daemon Markdown/tests and new raw sources. Deletions,
type changes and mixed ordinary files require review; both sides of renames are
checked. Interpretive game pages always require cross-provider review. Boundary paths
(config, permissions, approvals, publishing, runner, skills and workflows) override
exemptions and always require boundary-tier review. Cross-provider routing is preferred;
the explicit quota fallback below permits a fresh same-provider reviewer. Without
that deployed opt-in, boundary changes wait out the preferred provider's quota.
Other changes are standard tier. Exempt infrastructure still requires owner approval.

The first pass reports every blocking finding. Later passes verify fixes, admitting
new blockers only if introduced by the fix or representing data-loss/security defects.
Pre-existing defects the change does not worsen are non-blocking, except security
defects in the boundary tier. Non-blocking observations become one durable Echo note
per review, never automatic fix work or GitHub issues. Prompt scope guides reviewers;
the daemon does not silently downgrade a reported blocker.

A re-request reuses a valid independent approval of the exact head/base/target after
checking reviewer provenance and current routing eligibility. It neither resets the
round cap nor carries owner authorization from an old pipeline. Missing/failed checks
still block. `web-check` is always required. It requires Vercel success for deployment
inputs and passes immediately for known unrelated changes. The daemon also evaluates
Vercel directly for the current pinned diff. Automatic GitHub AI review is retired
with the owner-controlled switch in [the rollout guide](qualification/CHECK-ROLLOUT-274.md);
until cutover, the legacy workflow remains enabled for the currently deployed daemon.
Use the existing pipeline rather than dispatching an ad-hoc duplicate review.

## Echo self-development (`echo_infra` + `echo_dev`)

Claude and Codex can change Echo's own code without the owner's access. Voice
may start either with `workspace="echo_infra", profile="echo_dev"`. The shared
`echo_infra` workspace sets `lock_per_workstream`: each workstream (root task)
has its own lock, so independent infrastructure tasks run side by side in their
own worktrees and conflict only through claims and review, while steps of one
workstream stay serialized. Echo refuses the setting unless the workspace uses
Git worktrees and the profile has sandboxed Bash and daemon-only publishing. Each agent retains its configured model and effort defaults.

The original Claude-only restriction (November 18) was based on Codex being
unable to commit from a protected Git worktree. Publishing now belongs to the
daemon, so neither agent needs Git write access. The remaining compatibility
work is enforced protected reads and local test networking, not broader Git
permissions.

Each task works in its own worktree (as `force_hq`) and:

- **Allowlist.** Claude runs in `dontAsk`: read, grep, `git status/log/diff/show`,
  `python3 -m unittest` and `py_compile`. No MCP servers, and no git commits,
  pushes or `gh`.
- **Edits only in its worktree.** Edit/Write work only inside the worktree
  (`edit_scope = "workdir"`), never in its `.git` file or the repo's `.git`.
- **Protected paths.** `protected_paths` can't be written: the owner's checkout;
  Echo's database, runs, guard, wiki mirror and token; Claude/Codex settings;
  LaunchAgents. `protected_reads` can't be read at all: the voice token, the
  tunnel URL and log, `~/.claude.json`, `~/.codex`, `~/.config/gh`, `~/.netrc`
  and `~/.ssh`.
- **Sandboxed Bash** (`sandbox_bash`, every command). Any command may run; the
  sandbox is the boundary (a command list would contain nothing anyway: running
  the tests runs code the agent wrote). Sandboxed commands:
  - write only the worktree and temp folders, never the `.git` file or the
    repo's `.git` (`denyWrite`);
  - have no network except local ports (the tests serve on 127.0.0.1);
  - can't read `protected_reads`.

  Claude refuses to start without the sandbox, and the model can't ask to leave
  it. No settings files load (`--setting-sources ""`): settings lists merge, so
  a sandbox exclusion or allow rule in the owner's `~/.claude/settings.json`, or
  one the agent writes into its worktree for its next step, would widen the
  policy. Only Echo's `--settings` apply, and the profile supplies the owner's
  default model and effort (`opus[1m]`, high). Echo also refuses to launch on a Claude Code older than
  `[agents.claude].sandbox_min_version` (2.1.327, checked live on 2026-11-18).
  `Config.check` requires `sandbox_excluded` to be empty. Anything run outside
  the sandbox could read protected files or start programs (`git fetch
  --upload-pack`, `gh pr edit --body-file`).
- **Codex isolation.** Requires Codex CLI 0.171.0 or newer (verified with
  0.171.0-alpha.13.2). Echo creates a private `codex-homes/<hash of folder and policy>` under
  its state directory. Only its generated configuration loads: the task project
  is untrusted, execpolicy rules are ignored, and inherited MCP, plugins, hooks
  and subagent tools are unavailable. Authentication is referenced from the
  owner's Codex auth file, never copied; commands cannot read either home.
  Named permissions extend `:workspace`, retain protected Git metadata, add
  `protected_reads` denials and `protected_paths` read-only rules, and require a
  network proxy allowing only localhost destinations. Local binding supports
  the daemon tests. External destinations and direct external sockets remain
  blocked. No legacy `--sandbox` flag is passed: it would override the named
  policy. The same isolated home/configuration applies on resume. Missing or
  older CLI versions fail closed; no unsandboxed fallback exists. The harness
  uses the owner's configured Codex model, currently `gpt-6.3-astra`/high.
- **Echo publishes** (`daemon_publishes`). When a step ends `done` with no safety
  flags, the daemon commits everything in the worktree, pushes it to
  `feat/echo-dev-task-<root id>` and opens the PR, or updates its description on
  later steps. The agent supplies only `pr_title` and `pr_body` text. The
  daemon's git uses the repo's real `.git`, found from the repo's side
  (`.git/worktrees/*/gitdir`), never what the worktree's `.git` file says. It
  runs with hooks and fsmonitor off and none of the environment's `GIT_*`
  settings, so a redirected `.git` file or planted config runs nothing. A
  failed publish is a safety stop.
- **Scratch state.** It gets a throwaway `ECHO_STATE_DIR` (`scratch_state`), so an
  accidental `echoctl` or daemon run inside the task hits an empty database.
  The test suite ignores an inherited `ECHO_STATE_DIR`.
- **`main` tripwire** (`protect_main`). Echo records `main` on GitHub and the
  owner's local `main` before each step. It's a safety stop if either of these
  happens:
  - GitHub's `main` moved other than forward through commits GitHub created and
    signed (only the first-parent line counts: a merge commit's branch
    commits needn't be signed);
  - the local `main` was deleted, or moved to something not on GitHub's `main`.

  Not being able to check counts too. A safety stop means `needs_decision` and
  a notification, and queued steps wait for the owner's `echoctl release N`.
  This is a tripwire, not a wall. Real branch protection or rulesets need
  GitHub Pro for this private repo; on the free plan the API refuses with
  "Upgrade to GitHub Pro".

Its PRs enter review-then-merge (`[automerge].author_profiles`; author tasks from
any workspace on the pipeline's repo). They change files outside the wiki, so
the independent review runs first (review fixes go back to the same `echo_dev`
session, and Echo pushes them) and the PR then waits in `authorization`.
Merging and activating stay the owner's decisions:
1. Authorize the merge: `echoctl automerge N --owner-approved` at the Mac (it may
   also be given in advance), or `authorize_echo_merge` by voice once the PR is
   in `authorization`. A PR no Echo task wrote needs `--author claude|codex`.
2. Update and restart the daemon (`echoctl restart --update`, or `restart_echo` by
   voice) and check it live.

`echoctl doctor` (`Config.check`) treats a profile as self-development if it
carries any `echo_dev` marker, or if it runs tests without owner approvals.
Turning off `sandbox_bash` doesn't exempt it. It flags such a profile if any of
these happen:
- it loses the sandbox, or the read/write protections for Echo's live state
  (worked out from `state_dir`);
- it gains approvals, `bypassPermissions`, MCP, unscoped Edit/Write rules, sandbox
  exclusions, a `sandbox_write` folder that overlaps protected ones, or a full-access
  Codex sandbox;
- its workspace has no worktrees or shares a lock.

## Force workstream (voice-driven game changes)

`force_dev` (workspace + profile) gives Claude and Codex the same access as the
owner's own interactive sessions in `~/Desktop/Unity/Force`: editing, Unity
builds and tests, Blender, the shell, the owner's login PATH and their MCP
servers and plugins. Claude runs in `bypassPermissions` mode; Codex runs with
no sandbox (`danger-full-access`), on `gpt-6.3-astra` by default (high), or
`gpt-6-astra` when named.
Limits: budget `build`, 200 turns a run, up to 400 turns and 120 active minutes
per step including extensions (it was 400 turns and 2 hours per run).

### Owner approvals (echo_daemon/approvals.py)

A few categories still need the owner's explicit OK, and stay doable by the
agent once approved: `vcs` (Unity VC check-ins and other `cm` writes),
`server` (launchctl, cloudflared, LaunchAgents, a project's live server code),
`publish` (the served web build and live catalog), `live_data` (GameServer),
`remote` (ssh/scp), `destructive`, `spending`, `messages` and `echo_security`
(Force_HQ, Echo's state, Claude/Codex settings). Each is defined in
`[approvals.categories]`. Until approved, a category is held back by:

- the prompt (every category);
- Claude deny rules (`claude_deny`, plus Edit/Write denies on its `paths`),
  which still apply in `bypassPermissions` mode;
- a command wrapper (`guard/echo-guard`, linked as `cm`, `launchctl`, `ssh`, ...)
  first on the agent's PATH, which refuses gated commands, lets `open` ones
  (`cm status`, `launchctl print`) through and logs every call. Claude's Bash
  rebuilds PATH from the login shell, so Claude gets it through `--settings`;
  zsh login shells (Codex's, and `zsh -lc` in scripts) run macOS path_helper,
  so agents get a `ZDOTDIR` whose startup files load the owner's own and then
  put the wrapper first again. Not covered: `bash -l` login shells;
- a tripwire: watched paths are stat-ed before and after each step, and a
  change nobody approved (or a run on the wrong model) is a safety stop: the
  step becomes `needs_decision` with a notification, is never retried, and
  steps queued behind it wait until the owner responds (an answer, an
  approval, or `echoctl release N`). It can't tell this task's change from
  someone else's. Finder's `.DS_Store` files are ignored (`watch_exclude`).

None of this is a hard wall: an agent with a full shell could step around it
deliberately. It is the trust of the owner's own sessions plus a tripwire.

The flow: the agent stops with report status `needs_approval` and an
`approval` object (category, action, commands, paths, reversible, rollback).
Echo records it, notifies, and (`[approvals].mac_dialog`) shows an
Approve / Later / Deny dialog. The owner approves with `echoctl approve N`,
the dialog, or by voice (`approve_echo_action`, with the category read back;
`echo_security` also takes a one-time confirmation of the exact request, see
"Voice does what the Mac does"). Echo then resumes the same session for one
step with that category unlocked; the approval can't be reused. `echoctl
deny N`, `echoctl approvals`. Approvals can't come from inside a task
(`ECHO_TASK_ID` is set for agents, and Claude denies `echoctl approve`).

### Independent Force workstreams

`[workspaces.force_dev].coordinated_writers = true` gives **fresh roots** their
own lock and private Unity project at `EchoWorkstreams.private/task-ROOT/Unity`
relative to the Force checkout. This durable pool is outside Unity's managed
`Temp`, `Library`, `Assets`, `Packages` and `ProjectSettings` directories. Force's
existing `*.private` UVC ignore rule excludes it from new check-ins. Configured
roots must be relative paths in a dedicated `*.private` top-level folder, without
traversal or symlink ancestors. Custom deployments must keep that ignore rule.
Multiple Claude/Fable (or Codex) roots can prepare independent bosses, models,
animations and icons together. The root's staging contract is persisted and
inherited by continuations. An existing started/resumed session keeps its old
per-provider staging and lock; its active step drains before new coordinated
writers enter that physical checkout. No running agent is migrated or preempted.
Previously persisted coordinated contracts also retain their original paths.
**Changing the default does not protect existing copies under `Force/Temp`.**
Unity has deleted that whole directory on main-editor open and close. Retained
Temp contracts receive an explicit warning on each launch, including resumes;
doctor identifies the new pool and warns about old copies. Missing old projects
are not proof their unintegrated work was saved: do not silently rebuild from main.
Use the [verified handoff checklist](qualification/UNITY-STAGING-459.md) before
retiring an old copy or continuing its work at the new location. No automatic
migration, deletion, database retargeting or new scheduling gate is introduced.

Force is a Unity Version Control project, so canonical source remains in its
shared checkout. This extends the existing **cooperative claim-before-edit
contract**, not a filesystem sandbox. Each root creates an independent Unity
staging copy without linked mutable files, shared Library/Temp, outputs, or
another root's editor. The prompt overrides older per-provider staging rules.
Copy explicit project inputs, not the entire Force directory recursively into
its own pool. The staging project's **own** `Temp` is still disposable: keep
sources and evidence outside it, with outputs under the root's task folder.
The durable pool and old copies consume disk until deliberately cleaned up;
the existing free-disk admission policy remains unchanged.
`echoctl staging [--measure] [--json]` is a read-only report of every persisted
copy: its state (`active`, `waiting_owner`, `finished`), open claims and leases,
copy-back states, and with `--measure` the bytes APFS would really free (`du`
counts each clone in full; the Assets of a copy are clones, its Unity-generated
`Library/` is not). It marks `library_reclaimable` (no step queued or running, no
open lease: Unity re-imports it on resume) and `retire_candidate` (newest step
done/cancelled, no hold, claims released, no prepared copy-back). The report
deletes nothing; the evidence is in
[qualification/DISK-CLEANUP-582.md](qualification/DISK-CLEANUP-582.md).
With `library_cleanup = true` (owner decision #587, enabled for `force_dev`),
the five-minute sweep applies only to newly reserved private stages. Existing
contracts stay outside automatic cleanup even if resumed. Echo creates an empty
task directory and Unity folder for an eligible new reservation. Only those
original directories in that checkout qualify. Echo can detach only a recognized
Unity cache at `EchoWorkstreams.private/task-ROOT/Unity/Library`. Turning it
off also suspends pending removals for that workspace. No disk thresholds change.

- The report and sweep share the `auto_reclaim` decision. Check
  `auto_reclaim_blocked` for the reason. Only the latest step may finish the
  workstream (done or cancelled). No step may be queued, running, held or have
  a remaining PID. All aliases of the physical copy must be idle, with no
  claims, leases or prepared integrations. An inaccessible busy alias suspends
  cleanup until Echo can establish which copy it uses. This includes missing
  workspace settings and retargeted busy reservations. New reservations record
  the original checkout and physical staging directory even with cleanup
  disabled. Running or leased copies without that evidence defer cleanup. Echo checks canonical and staging
  Libraries even without a visible editor. Redirects within a Library, including
  dangling links after rename, suspend automatic cleanup.
- Echo checks the stage, lock and directory identities without following links.
  It checks the editor process list by project identity. An unreadable process
  list, unidentified Unity editor, `Temp/UnityLockfile`, scene recovery folder,
  missing `ArtifactDB`, unknown Library entry, editor session file or retained
  build report prevents automatic cleanup. A new Unity layout can require review.
- The operation stores the private contract, unique destination and directory
  identities plus a compressed inventory of every nested entry before the move.
  Unexpected cache types and nested evidence stop cleanup. Echo repeats eligibility under the same SQLite
  writer lock used by continuations and leases. Exclusive rename cannot overwrite
  an intervening directory. If an editor appears, restore only the verified
  original directory to a vacant name. Keep continuation and lease admission
  blocked until the full original inventory is verified, including on restart.
  Directory identities and modification times are rechecked across scans
  and detachment. Changes during restoration leave the copy in place for
  inspection. These checks rely on exclusive use of the private pool. They
  cannot lock out an external writer after the final check.
- Measurement and traversal run outside the write lock on the detached copy.
  Echo rechecks the workspace, editor, task tree and physical identities after
  measurement. A continuation imports a new Library at the original path.
  No other process should modify Echo's detached directories.
- Recovery retries a failed removal by its journal record, allowing a subset
  of the original entries after partial deletion. New or changed files block
  recovery. Completion releases the compressed inventory. A busy copy waits. An identity
  conflict stays unresolved for manual inspection. Prefix matches alone never
  authorize removal. A failure on one root leaves other roots eligible.
  `staging_library_reclaimed` records the outcome and estimated bytes for the
  final pass. See [the qualification notes](qualification/DISK-CLEANUP-582.md).

Direct canonical edits still need exact claims. Staged changes use checked
integration below. Shared docs retain the docs staging/merge workflow.

`echoctl claim` atomically rejects actual physical path conflicts, including
workspace aliases. Coordinated `Assets/` claims also reserve their `.meta`
partners; `unclaim`/handoff release those pairs together. Claims last while a
root is active, awaiting the owner, or held, and are released when it ends.
The whole private-staging pool or another root's stage cannot be claimed.
Same-root steps always serialize. Claims are not permission for protected actions.
The refusal is the protection, so prompts carry a summary of other workstreams' claims (how
many, where, active or stopped) and only the exact paths an objective seems to name;
`echoctl claims` lists them all. A workstream holds each path once, and an asset batch that
was prepared but then delivered by a later batch of the same workstream no longer keeps
its claims (`applying` and `needs_reconciliation` always do).

Owner-requested coordinated roots use PR91's shared host-capacity implementation;
automatic continuations, reviews and research children keep their existing count,
fan-out, depth and budget bounds. CLI submission/answers cannot impersonate the
owner from an agent. Provider quota and explicit dependencies still gate launch.
This change does not remove the older voice submission caps; PR91 owns that
front-door change. Use an explicitly fresh workstream for independent work.

Force workspaces with `coordinated_writers` have **no RAM or memory-pressure
admission gate**, for either task launches (fresh, resumed and legacy sessions)
or Unity leases. Warm/cold imports, graphics tests and player builds use the same
lease rules. Low available memory, warning/critical pressure, and missing, denied,
malformed or timed-out memory telemetry never refuse or retry a launch. This
supersedes the earlier memory-budget instructions and task379 admission policy;
it does not establish that any particular Unity run will succeed.

Remaining coordinated Force defaults:

| Constraint | Default |
| --- | --- |
| Free state/workspace disk headroom (checked at Unity lease) | 20 GiB |
| Maximum five-minute load (checked at Unity lease) | 2 × logical CPU count |
| Simultaneous Unity batch editors/builds | 2 across the host (`resources.unity_batch`, any whole number ≥ 1; each in its own root's private staging project) |
| Main editor/integration and publication | 1 each per physical workspace |

The removed settings are `unity_memory_policy`, `unity_memory_mb`,
`unity_cold_memory_mb`, `unity_warm_memory_mb`, and the Force `writer_capacity`
keys `min_available_memory_mb` / `launch_memory_mb`. Old copies of those keys are
ignored; there is no fallback reservation mode or switch to re-enable memory
admission.
`--unity-workload` still accepts `unclassified`, `cold-import` and
`warm-validation` for existing scripts, but only records the requested label.
It no longer checks cache markers or selects a budget. Actual cache freshness
still matters for validation/evidence reuse. General `[execution]` memory policy
for unrelated workspaces remains unchanged.

Unity acquisition events keep available-memory and kernel-pressure observations,
compressor/swap/pageout counters, or explicit probe errors. CPU/disk observations
are collected independently so missing memory telemetry cannot hide those checks.
The optional [process observer](FORCE-VALIDATION.md#unity-memory-diagnostics)
retains partial evidence; its outcome is separate from the Unity process's exit
status, logs, crashes, out-of-memory errors and harness results. Report genuine
Unity failures and preserve the last complete candidate. Nothing kills existing
agents or owner applications.

This behavior takes effect only after reviewed merge and owner-authorized
activation. [Task404's handoff](qualification/UNITY-MEMORY-404.md) identifies the
entry points tested and the superseding #402 handoff: local Claude completed that
workstream; do not resume #380/#382/#402.
No gameplay integration, runtime acceptance or deployment is claimed here.
### Advisory macOS memory-pressure notifications

`[daemon].memory_pressure_notifications = true` (enabled in the supplied config)
starts a single background observer on macOS. It reads the kernel pressure state
every 30 seconds through the existing two-second query, independently of task
launches, Unity lease requests and the `slow_workers` setting. No RAM estimate or
fixed MiB threshold participates. Sampling and desktop notification I/O use their
own thread and database connection, never the scheduler or cancellation observer.

- Warning/critical pressure must persist across consecutive observations for at
  least 60 seconds. A sustained critical transition can escalate an earlier
  warning once; critical must itself persist for 60 seconds.
- Each severity alerts at most once per episode. New episodes have a 15-minute
  cooldown from the previous alert; the one critical escalation within an already
  alerted episode can bypass that cooldown. There are no periodic reminders.
- Normal pressure for 60 seconds resets the episode and records one recovery note
  if an alert was recorded. Recovery does not erase the cooldown or send another
  desktop popup. Unknown telemetry, gaps over 45 seconds and clock reversal break
  the sustained-observation timers; they never count as recovery.
- A failed/denied/unsupported pressure probe stays unknown and backs off for five
  minutes. No fallback probe or stress command is used; work continues normally.

Alerts include observed duration, active Echo task count and recorded Unity lease
holders, plus a suggestion to check Activity Monitor's Memory tab and save work
or close unused apps if needed. Lease records do not prove which process caused
pressure or whether it is still alive. A durable unpinned Echo note and the
singleton `memory_pressure_state` row commit atomically before the best-effort
Mac notification. Deduplication survives restart; failure or a crash during
notification delivery cannot cause repeated attempts. The note remains available
in the normal briefing/notes even if macOS hides the popup.

`daemon.notify = false` suppresses the desktop hint while retaining observations
and notes. Disable `memory_pressure_notifications` to stop this observer at the
next restart; neither switch restores a memory admission gate. The observer does
not pause, throttle, reschedule, resume or terminate tasks/processes, change leases
or claim Unity success. Existing CPU/disk, concurrency and authorization checks
remain. Adaptive scheduling is a separate owner decision, discussed in the
[task405 handoff](qualification/MEMORY-PRESSURE-405.md).

`unity_batch` counts simultaneous Unity batch runs host-wide. The shipped value is
2, restoring the two independent runs PR #63's per-provider staging copies allowed
before PR #97/#103 pinned it to one (task #522). Any two roots may hold it, whatever
their provider: each runs Unity in its own private staging project, a root runs one
step at a time, and reacquiring returns the step's existing lease, so one project never
gets two Unity instances. The disk and load checks apply to each acquisition; memory
stays advisory. On this 16 GiB, 8-CPU Mac a cold headless import peaked at about
4.3 GiB (Force `LabReports/MemoryCalibration-375`), and #502 saw a five-minute load of
14-15 during one WebGL build, so a second heavy run can be held by the load check and
two runs beside the owner's editor can reach memory pressure warning. Two concurrent
player builds have not been measured. Set `unity_batch = 1` (restart) to serialize again.
See [UNITY-SLOTS-522](qualification/UNITY-SLOTS-522.md).

The coordinator serializes only shared operations:

```
echoctl resources list
echoctl resources acquire unity_batch --task "$ECHO_TASK_ID" --wait-seconds 300
# Run a batch build in this task's private project; wait for it and its workers to exit.
echoctl resources release unity_batch --task "$ECHO_TASK_ID"
```

`--wait-seconds` retries CPU/disk capacity and occupied-lease waits
every ten seconds, bounded by the requested duration (0 by default, maximum
3600 seconds). It releases the database transaction between attempts, resamples
the host and rereads task status/hold before granting a lease. JSON wait reasons
go to stderr; first/changed reasons and timeout are retained as `resource_wait`
events. An exhausted wait exits **75**, grants no lease and leaves the task state
alone. Checkpoint, continue independent preparation, and retry within the task's
remaining budget. This CLI wait does not extend a budget or schedule a task after
it ends. Cancellation, holds, invalid requests and actor/permission failures are
not retryable. Unavailable CPU/disk observations still prevent admission;
non-retryable failures stop the CLI wait with a capability error. Memory probe
failures are diagnostic only and never cause a retry or exit 75. No lease is stolen, expired or
released while its process runs.
Use the current continuation's `ECHO_TASK_ID` for all resource and integration
commands; root IDs identify staging, not the active step.

Staging under canonical Unity `Temp` remains disposable. Preserve recoverable
candidate source and metadata **outside that Temp tree** before any editor
operation that may clear it, including quitting the owner's editor. Never close
owner apps without approval. The task-373 recovery bundle preserves roots 364
and 368; it is not an import cache or a replacement for guarded reconciliation.

Use `main_project` while controlling the main editor or integrating staged
assets; use `publish` only during a separately approved publication. Acquire
immediately before the operation, release after all its processes stop, and
continue independent preparation when a lease is busy. Resource leases grant
**no approval**. The owner's editor and external sessions do not participate in
these leases and must also be coordinated. A watched approved mutation, or an
approval without complete eligible `parallel_paths`, remains exclusive. A ready
approval waiting for active writers prevents later conflicting writers from
entering, so it can drain without interrupting them. Unrelated work remains ready.

For explicit staged asset batches:

```
echoctl assets begin --task TASK Assets/Bosses/Gardong.prefab
# Save the returned batch ID; edit and validate the private candidate.
echoctl resources acquire main_project --task TASK
echoctl assets apply BATCH --task TASK --from EchoWorkstreams.private/task-ROOT/Unity
echoctl resources release main_project --task TASK
```

`assets begin` claims files/metadata and captures canonical hashes. `apply` accepts
only that root's private staging, verifies originals and claims, refuses missing
metadata, symlinks and protected paths, backs up originals, and atomically replaces
each file. It never deletes, publishes, checks in or guesses a merge. A multi-file
batch is **not one atomic filesystem transaction**: a durable applying journal,
backups and hold expose partial/interrupted success. Keep the main editor idle
while applying; announce the reload and validate the integrated result. A hash
recheck is not a compare-and-swap against an uncooperative external writer.
New integration backups always use the configured durable pool at
`task-ROOT/integration-ID`, even when the source is a retained Temp contract.
Existing backups remain where recorded in the integration journal; they are not
moved or deleted. Claims and path-only approval checks cover configured pools
and persisted contracts, including old pools and workspace aliases.

Leases never expire or transfer automatically. A task ending with a lease is held;
a reported success becomes `needs_decision`, not verified cleanup. An interrupted
integration pins its claims and `main_project` lease. On the computer, after
stopping/reconciling all processes and inspecting canonical files/backups, the
owner can use `assets resolve BATCH --task TASK --accept-current`, then
`resources release NAME --task TASK --reconciled`, then release the task's hold.
These reconciliation commands are owner-only for stopped/held work and do not
rerun a partial copy. Ordinary resource acquire/release remains available to the
running agent for its own step. Clearing a hold alone never disposes of leases.

Approval decisions remain atomic and bound to one approved step. Pending Mac
dialogs are shown again after a restart. Merge and activation still need the
normal owner flow. See [task 350 qualification](qualification/FORCE-CONCURRENCY-350.md)
for PR91 integration, limitations and regression evidence.

After each run Echo checks the model actually used: Codex's session file must
show the requested model, effort and sandbox, and Claude aliases must resolve
to `[agents.claude].model_ids`; anything else becomes `needs_decision`.

These are Force development sessions, not Echo's wiki or marketing agents. They
follow Force's `AGENTS.md`, so they update `CodexAssistance/ECHO_*.md` when
player-facing truth changes, as the owner's own Claude and Codex sessions do.
Echo's wiki and marketing agents (`force_readonly`, `force_hq`) only read that
folder (see the `wiki/game/` rule in `CLAUDE.md`). Workspaces list such folders under `read_dirs`
(readable, never writable: Claude gets `Read` allow and `Edit`/`Write` deny rules,
Codex never gets them as `--add-dir`); `extra_dirs` are writable. The same deny
rules cover Claude's memory notes and the wiki mirror.

Independent work runs side by side (Dec 8, 2026). Every `start_echo_task` is a
separate root with its own session, staging copy and PR, admitted while other
work runs and waiting only for real conflicts: claimed files, the Unity/publish
resource leases and coordinated writer locks. There is no cap on how many voice
tasks are queued or running; `max_per_burst` remains a runaway-loop guard and
`max_per_day` an optional daily cap. (`fresh` is still accepted and changes
nothing.) A continuation (`reply_to_echo_task`) queues the instruction behind
the running step (`depends_on`); when that step ends, however it ends, the next
one resumes its session, with the same workspace and permissions, which the
receipt states. Routing-significant arguments a tool doesn't take (for example
a `workspace` on a reply) are refused, not dropped. Cancelling a step cancels
the instructions queued behind it.

Model and effort: `--model` / `--effort` on `echoctl submit`, `model` /
`effort` on the voice tools, checked against `[agents.*].models/efforts`.
Unset means `[agents.X].default_model/default_effort` (Codex: `gpt-6.3-astra`,
high) or, for Claude, the owner's own settings. Follow-ups inherit them.
A Codex model listed in `[agents.codex].model_min_cli` refuses to launch on an
older CLI (the launch fails with the reason; there is no fallback model), and
any run whose session file records a different model is flagged.

## Voice does what the Mac does (echo_daemon/voice_auth.py)

Every owner decision at the Mac has a voice equivalent:

| At the Mac | By voice |
|---|---|
| `echoctl submit`, `answer`, `cancel`, `release`, `note` | `start_echo_task`, `reply_to_echo_task` (also clears a safety stop), `cancel_echo_task`, `remember_for_echo` |
| `echoctl approve N` / `deny N`, any category | `approve_echo_action`, any category in `[approvals].voice_categories` (all of them, as shipped) |
| `echoctl automerge N [--extra-round]` | `review_and_merge_pr` (`extra_round`) |
| `echoctl automerge N --owner-approved` | `authorize_echo_merge`, once the review has approved |
| `echoctl restart [--update]` | `restart_echo` |

Three of these are sensitive, and one tool call is not the owner's decision for
them: approving a request in a `voice_confirm_categories` category
(`echo_security`), authorizing the merge of a PR that changes more than the
wiki, and restarting or updating the daemon. They take two steps:

1. The tool (`approve_echo_action`, `authorize_echo_merge`, `restart_echo`)
   changes nothing. It returns the exact action from Echo's own records as
   `read_to_owner`, with a one-time `confirmation`.
2. The assistant reads that text to the owner and asks whether they approve
   exactly that. Only after a clear yes in the owner's own words does it call
   `confirm_echo_authorization` with the confirmation and those words. There is
   no fixed phrase and no password.

What the server enforces:

- the connector token, as for every voice call;
- a confirmation is random, stored hashed, expires after `confirm_seconds` (300)
  and is spent by the first confirm that names it, whatever the outcome, so a
  replayed call finds nothing;
- it is bound to a fingerprint of the action as read out: the approval request;
  the PR's reviewed commit, base and review task; the checkout and the commit of
  main a restart would move to. If any of that changed, the confirm is refused
  and a new request is needed;
- a confirm within `confirm_min_seconds` (4) of the request is refused: nobody
  was asked in that time;
- the owner's words are required and kept with the decision in an Echo note and
  a Mac notification ("Authorized by voice: ..."), so a wrong yes is visible;
- at most `confirm_requests` (5) requests per action in
  `confirm_window_seconds`; a new request replaces the previous one.

Whether the owner's answer was a clear yes is the assistant's judgment; the tool
text tells it that silence, an unclear or unrelated answer, or earlier general
intent is not approval. The connector token is the credential: whoever holds it
can do all of this, as they can already start agents with the owner's access.

A voice merge authorization covers the reviewed commit into the branch that was
read out, on the base it was reviewed against, nothing else
(`merges.authorized_head`, `authorized_base`, `authorized_base_sha`). If the PR
gets new commits or is retargeted before it merges, the authorization is dropped,
the PR is re-reviewed and it waits for the owner again. The Mac's
`--owner-approved` flag is unchanged: it may be given in advance and covers
whatever the review then approves.

What the merge itself can guarantee: GitHub's merge accepts one condition, the
head commit (`--match-head-commit`), so the commit that lands is always the
reviewed one. The branch it lands in is whatever the PR names at that instant;
neither `gh pr merge` nor GitHub's REST or GraphQL merge can pin it. Echo
therefore checks on both sides of the merge:

- It reads the PR again immediately before merging and merges nothing if the
  state, head, target branch or base differ from what was reviewed and authorized.
- It reads the PR again immediately after. A merged PR can no longer be edited,
  so that record is final. If it isn't the checked commit, branch and base, the
  merge is not reported as done: the PR goes to `needs_owner` with a pinned
  `SECURITY:` note and a Mac notification that say what landed where.
- What it is about to merge is written down first (`merges.merging`). If Echo
  stops or the reply is lost, a merged PR seen at any later read is judged
  against that note exactly as it would have been then. The note stays until
  the outcome is certain: an open PR with the same head proves nothing (the
  answer may be stale); only a merged or closed PR, a new head, or a new send
  ends it. A record that can't be read yet leaves the merge unconfirmed (not
  done) until it can.
  A sent merge is followed up whatever became of its run since (a re-review, the
  review cap, `needs_owner`).
- The security report is saved whole: the `needs_owner` state, the pinned note
  and the notification still owed (`merges.alert_pending`) in one transaction.
  The notification stays owed until the Mac really showed it (a timeout or a
  failing `osascript` is tried again at each poll).

The instant between those two reads can't be locked from Echo's side. Echo could
pin the target by pushing a commit it made itself, but main would then take
commits GitHub didn't merge, and both the main tripwire and `echoctl restart
--update` rest on main taking only GitHub's merges. Editing a PR in that instant
takes write access to the repository, which can merge without Echo anyway; what
Echo guarantees is that such a merge is never presented as the authorized one.
The owner accepted this remaining risk on Dec 4, 2026, on those conditions
(CLAUDE.md, "Risks the owner has accepted").

## Restarting and updating the daemon (echo_daemon/activation.py)

Echo reads its code and config at start, so a merged change is live only after
its checkout is updated and the daemon restarts. `echoctl restart [--update]`
and the voice tool `restart_echo` use one mechanism:

- a request is a row in `restarts`; Echo tasks can't make one;
- the daemon acts on it from its own loop and exits the way it does on SIGTERM;
  launchd (`KeepAlive`) starts it again. Nothing runs `launchctl`, and a daemon
  that launchd didn't start refuses the request. Running agents
  keep going and are re-adopted. While a request waits (only for steps being
  launched or reported, a few seconds), no new step is started; a request not
  acted on within 10 minutes of being authorized is dropped on every path. The
  checkout is checked against what was authorized when the daemon acts, again after
  the start check and again right before it stops; a change after that isn't
  prevented, only reported at the next start;
- `--update` (voice: `update=true`, the default) first fast-forwards the checkout,
  on `main` only, to the exact commit the owner was told;
- code that would newly run must be main as GitHub merged it, whether an update
  brings it or it is already in the checkout (pulled by hand, not yet restarted):
  the checkout has no uncommitted changes and is on GitHub's main, and every commit
  since the one running is a GitHub merge (the main tripwire's check). Uncommitted
  means changes to tracked files anywhere and any difference between `daemon/` on
  disk (first on the daemon's import path) and an export of the commit, compared
  file by file: a changed, missing or extra file, whatever git's index or ignore
  rules say about it. Only `__pycache__` folders are skipped, and they are removed
  before the daemon stops (if one can't be removed, it doesn't stop). That commit's
  daemon is then imported from a throwaway export and its config check must pass;
  if not, Echo stays on the current version. A restart on the same commit only
  needs a clean checkout. `echoctl restart --allow-uncommitted` (the Mac only, no
  update) restarts on the owner's own uncommitted edits;
- steps whose approval tripwire watches Echo's code (`echo_security` watches
  `daemon/**`) get the update moved into their before-state
  (`approvals.rebaseline`), so nothing waits for a Force step to end and no step
  is stopped for the update. A file such a step had already changed stays flagged.

A failed start is not rolled back: the start check is the guard, and
`~/Library/Logs/Echo/echod.log` says why if launchd keeps restarting it. The
briefing's `echo` entry and `echoctl restart --status` show the running commit,
the checkout, main, and the last restart.

## Approved action scheduling (echo_daemon/scheduling.py)

Live voice consultations keep first priority. A step bound to a valid owner
approval is next, ahead of ordinary queued development. FIFO applies within each
class. After three approved admissions, one ready ordinary task gets a turn so a
stream of approvals cannot starve development. Admissions include background
setup reservations and are recorded in SQLite, so restarts preserve fairness.
Blocked candidates are skipped; priority never clears dependencies, quota waits,
workstream holds, writer/total capacity limits, cancellation or shutdown. Active
agents are not preempted. Extensions and other continuations do not inherit an
approval's priority or its concurrency exception.

Most approvals retain their workspace lock. An approval request may optionally
include `parallel_paths`, a **complete** list of the local input and output paths
needed for a path-only action, alongside the existing `paths` write list (use
`paths: []` for verification without writes). Every
write must be covered. This is an explicit contract to perform only that action
and verification, then stop, without returning to development, using shared
Unity staging/builds, changing VCS/services or making other external mutations.
Ordinary tool/runtime reads and read-only HTTP verification remain allowed.
The approval UI exposes this declaration. Existing approvals are never inferred
or upgraded from words like “short”, “publish” or “verify”.

For eligible actions Echo reserves all declared resources through the existing
atomic claim transaction before background setup. The action may then share a
writer's coarse workspace lock, while retaining its own approval lock and the
normal writer/total slot limits. Other writers must use claim coordination;
physical-path conflicts are checked across workspace aliases. Resource claims
cannot be surrendered while the action is active. Same-workstream steps,
preparation and finalization remain serialized, and reservations survive restart
through the ordinary claim records. Claims remain the existing cooperative
editing contract, not a new filesystem sandbox.

Missing or invalid declarations, paths outside the workspace, workspace-wide
claims, globs, overlapping claims and watched resources do not qualify. Tripwires
cannot attribute concurrent agents' changes: watched paths keep the coarse lock,
and an unscoped approval that could change a watched category waits for an active
path-only action. Echo does not suppress or rebaseline those watches. Unknown
resource effects (including remote actions and shared build tools) must use the
normal approval path. Review/merge/restart authorization is unchanged.

Task 348 is the concrete legacy regression: its approved Charm review publication
must go ahead of queued boss work 346/347 once active writer 342 releases its lock.
Its approval #11 has no complete `parallel_paths` declaration and its destination
is watched, so it cannot safely acquire the concurrent exception. See
[task 349's handoff](qualification/APPROVAL-SCHEDULING-349.md) for the observed
queue state and coordination with PR91. This source change does not reorder the
live queue until the owner merges and activates it.

## Coordinating concurrent workstreams (echo_daemon/coordination.py)

**Claim handoffs.** A workstream can give back claims it no longer needs
(`echoctl unclaim --task $ECHO_TASK_ID <paths>`). The owner can move the claims of
a workstream that is *stopped* (nothing running or queued, e.g. waiting on a
decision) to another task, or free them: `echoctl handoff N <paths> [--to M]`
(voice: `hand_off_echo_claims`). Live claims are never taken: a holder with a
step running or queued is refused. Only whole claims move, exactly as claimed.
Each handoff is recorded (`claim_handoffs`, with the file's hash at the time), and
both workstreams are told on their next step, including whether the files
changed since. It never comes from inside a task.

**Shared docs** (`[workspaces.X].shared_docs`; for Force, ECHO_CHANGELOG,
ECHO_CURRENT_STATE, ECHO_FEATURES and SCRIPT_OVERVIEW). Nearly every task updates
them, so claiming them blocked unrelated work. Now they can't be claimed (a
workstream that already holds such a claim keeps it until it ends or hands it
off). Agents stage changes instead:

```sh
echoctl docs begin --task $ECHO_TASK_ID CodexAssistance/ECHO_FEATURES.md   # prints a draft path
#   ...edit the draft...
echoctl docs stage --task $ECHO_TASK_ID CodexAssistance/ECHO_FEATURES.md
echoctl docs entry --task $ECHO_TASK_ID CodexAssistance/ECHO_CHANGELOG.md entry.md  # new entry
echoctl docs list | show N | drop N | ready N
```

`begin` records the doc as it is (the merge base) and copies it to
`doc_drafts` (`Temp/EchoDocDrafts/task-N/`, which Unity ignores). A staged update
becomes ready when a step of its workstream ends `done` (after a failed or
cancelled step it waits; `echoctl docs ready N` releases it). The daemon loop
merges ready updates one at a time, oldest first:

- a doc another workstream still claims waits for that claim;
- edits: unchanged doc → the draft; changed doc → `git merge-file` three-way
  merge; a conflict writes nothing, keeps the update, notifies, and tells the
  workstream to re-draft;
- entries go where `doc_entries` says (`top`: before the first `## ` heading,
  for the newest-first changelog; otherwise the end); an entry already in the
  doc isn't added twice;
- the write is built to lose nothing, not to be race-free. macOS has no
  compare-and-swap for file contents, so the steps are:
  1. Echo first records the write in its database (`doc_writes`): the doc's
     exact previous content, its hash, the hash of the new version, and where
     the previous file will be kept.
  2. It moves the doc into that backup with an atomic rename. The backup lives
     under `state_dir/doc-backups/update-N/` (or, if that is on another volume, a
     hidden `.<name>.echo-update-N-write-M.bak` beside the doc).
  3. It hard-links the new version into place, which fails if anyone saved a new
     doc in the meantime.
  4. It marks the update applied, taking `before` from the record.
- **Echo never deletes a backup.** Pruning old ones is left to the owner for
  now. `echoctl docs show N` lists each write and where its backup is.
- **When someone else writes at the same time:**
  - a save that lands after the merge read the doc but before the rename is
    detected in the backup; the doc gets a copy of it back and the update is
    retried;
  - a new file saved during the write stays, and the update is retried;
  - a write through a handle still open on the old file always lands in the
    kept backup, including after the write finishes. If it happens before Echo
    records the update, Echo notifies you and points at the backup. Later
    writes to it aren't noticed, but they are never lost.
- **Crash recovery.** A write that was recorded but never marked done (an error
  such as a full disk, or the daemon stopping) is settled at the start of each
  pass and again before any update reads that doc. This happens whatever the
  write's update has become since (held, dropped), and covers a write that
  failed earlier in the same pass. An update can't be dropped while its write is
  unfinished. Each write is settled like this:
  - if the doc holds the new version, the update is marked applied with the
    recorded `before`;
  - if the doc is missing, a copy of the backup is put back;
  - if the doc still holds the previous version, the write is dropped;
  - if it holds something else, nothing is touched: the update is held as a
    conflict and you are notified. The previous content stays in the record
    and the backup;
  - if the doc and its backup are both missing, the write waits for you, and
    no other update recreates the doc from scratch meanwhile: its history is
    in the record (`echoctl docs show N --before`).

  A retry never uses the already-written doc as its `before`.
- **Limits:**
  - between the rename and the link (and, after a crash, until the next
    attempt) the doc's path is missing, so a reader can see no file;
  - an editor that keeps the old file open and saves into it writes into the
    backup, not the doc, and only a write before Echo records the update triggers
    a notification;
  - backups use disk space until pruned.

  Each update keeps the doc before and after (`echoctl docs show N --before`)
  for rollback.

`[coordination].integrate_docs = false` stops merging (staging still works).

**Research first** (`[workspaces.X].research = "workspace:profile"`). `echoctl
research-first "objective" -w force_dev [--continue N]` (voice:
`start_research_first`) queues a read-only investigation, which starts now beside
other work and takes no writer lock, plus the editing step, which waits for it and
gets its findings in its objective. With `--continue`, the edit is the next
instruction of that workstream. If the research doesn't end `done`, the edit is
`blocked` without running. The research pair must be read-only, non-exclusive and
on the same project (checked on every use). Both steps count against the voice
caps, and nothing is queued unless both fit.

**Scheduling.** Autonomous tasks that hold a lock may use at most `max_concurrent_writers`
of the `max_concurrent` slots, so read-only work always finds room; owner-directed
steps are not counted (see “Limits and outcomes”). Live
consultations (`ask_claude`, someone waiting on the voice line) are started first.
Fresh coordinated Force owner workstreams instead use the resource admission
policy above; existing sessions retain their legacy staging/lock contract.

## What agents know

Besides the objective and workspace files, every agent gets (read-only):

1. **The approved wiki.** The daemon keeps its own detached worktree of
   `origin/main` at `[wiki].mirror`, refreshes it every 2 minutes and re-indexes
   QMD (the `echo-wiki` collection points at the mirror). The owner's Force_HQ
   folder can show any branch without changing what Echo reads.
   `echoctl wiki-refresh` forces a refresh.
2. **Claude's memory notes** (`[knowledge.memory_dirs]`): the index paths in the
   prompt, plus `Read` permission for those folders. No write access.
3. **Working notes chosen for the task** (`working_notes.py`). Notes live in the task
   database. Pinned or not, owner or agent, a note is offered because it fits the task:
   - notes the objective names (“notes 508-520”) always, in full, up to 16,000 characters;
   - later notes that refer to a chosen one, so a correction travels with what it corrects;
   - notes that clearly match the request (BM25 over words, plus shared workstreams and
     PRs, newer first when close), in full up to `note_chars` (8,000);
   - the rest as one-line openings: what didn't fit, weaker matches (`note_openings`, 20),
     a reopened workstream's own retired notes, and the owner's standing rules.

   Tasks the objective names (“check #581”) get one line each: request, current state and
   the last report's summary. Note and task numbers overlap, and most objectives name one.

   Nothing is maintained by hand: a note saved a second ago is found like any other. The
   prompt says how many live notes exist and where all of them are: `runs/echo-notes.md`,
   one note per line, for `grep` (sandboxed agents can't open the database; independent
   reviewers may not read `runs/`). A collection smaller than the budget is delivered whole.
4. **Working principles and references.** The owner's rules for every agent
   (`context.PRINCIPLES`, `EXECUTION_CONTRACT`; their only home), then `references` (`[workspaces.X].references`): path plus when to use
   it, looked up section by section instead of read whole (`read_first` is empty).
5. **A skill catalog** (Claude and Codex): name, one-line use and path for each
   skill in the workspace's `skill_dirs`; the agent reads one only when it needs its
   procedure, and reports `skill_feedback` (wrong or missing steps, repeated
   procedures) for review. Skills describe procedures; they never grant
   permissions, and reviews fail any skill that tries.
6. **Retrieved wiki pages.** The query is the owner's request without Echo's
   wrappers. Hybrid QMD search is bounded by `[context].hybrid_timeout_seconds`
   (30; a timeout stops QMD's whole process group, launcher and Node child), then
   keyword search; because keyword search ANDs every term, a request that
   matches nothing is retried with its distinctive words. Healthy results are reused
   for an identical query and index revision for 10 minutes. Retrieval is optional:
   a failure is reported in the prompt and never blocks a launch.

**Where a fact belongs.** A rule for every agent: `context.PRINCIPLES`. A rule for one
project: that workspace's `rules`. A procedure: a skill (a prompt shows only its name and use). Knowledge: the wiki (or Force's
docs). Everything else, and anything not yet settled, is a working note. `--pin` protects
a note from careless retirement; it doesn't send it to more agents.

**From note to documentation** (`note_digest.py`). Notes a person or agent wrote never
expire by age. Every 15 minutes the daemon, without a model:
1. retires Echo's own automatic notices (alerts, merge results; not reviewers' follow-up
   findings) after 14 days, once their workstream is settled;
2. applies digests that were merged into the wiki (`wiki/_meta/note-digests/*.json`);
3. queues at most one librarian task when `[knowledge.digest].min_notes` settled notes are
   ready and the last digest is `min_hours` old. It updates the wiki and writes the digest
   in the same PR, so the usual independent review covers both.

A digest gives each note a decision: `documented` (where; the document also says what holds
now if later notes changed it), `historical` (why nobody needs it), or lists it under `kept`
by number only. There is no "superseded": a replaced note is retired by documenting what
holds now, so no note is ever hidden on the strength of another note. Each retired note also
says in `later` which later notes were checked and what they change; those outside the batch
stay live until their own turn. The reviewer sees that line in the committed file. `python3 -m
echo_daemon.note_digest FILE --fill BATCH` adds the quotes, keeps anything that looks like a
credential, and checks the file against the batch.

Echo reads digests and the documents they cite from the approved Git commit
(`[wiki].ref`), never from a folder. Single entries are refused when a quote differs from
the stored note, the document or heading doesn't exist, the note's state changed after the
batch was prepared, or a workstream it belongs to or mentions is running, held, awaiting
approval or asked the owner something in the last two weeks, or a pull request it mentions
is still in the pipeline (one handed back to the owner counts for two weeks). So is a note that
a later live one names when `later` doesn't mention it. A standing owner rule can only be
retired as `documented` in `context.PRINCIPLES` (a rule for every agent) or a workspace's
`rules` in `echo.toml` (a rule for that workspace only), and only once the
running Echo has loaded that text. A failed, rejected or unmerged
digest changes nothing; after two batches in a row without an applied digest Echo stops and
says so. A malformed file is recorded as invalid and doesn't stop the others.

Notes are never edited. Decisions are appended to `note_decisions`; a note's state is its
newest decision that wasn't revoked (`note_view`). Retired notes stay searchable and are
still shown to their own workstream. A session that read a note is told when it is retired,
and gets it again when it is restored: first if the objective names it, otherwise within
what the budget leaves. `echoctl notes undo PATH` revokes what a digest decided, `notes restore ID` every
decision about one note, `notes show ID` prints the original text's state and history.

**Patch notes.** `[releases]` names the served build's manifest and the Force changelog, in
which a release marks its entries “(published ...)”. A digest task is told the served build,
whether the changelog records it, and which entries are still unreleased, so drafts are
built from what shipped rather than from memory.

**Measuring it.** Each launch records `started.prep` (seconds for workdir, notes,
search, prompt, adapter, total, plus prompt characters), `prompt_composition`
(characters per prompt section), `note_context_prepared` (live, selected, openings),
`first_response` (provider start to first model output, ±2 s) and, for Claude,
`session_context` (tokens re-read at the first and last response). `echoctl context-stats
[--days N] [--json]` reports live and retired notes, the digest backlog and why the next
digest is waiting, standing rules still only in notes, the largest resumed sessions,
overlapping skills, prompt sizes, preparation latency and **growth flags** (a section whose
recent median grew ≥25% and ≥2,000 characters). Digest tasks carry the growth flags, so they
are looked at without anyone remembering to run the report; nothing is capped.
`daemon/tests/replay_prompts.py` rebuilds real launches from a database copy and scores note
selection against independently labelled tasks: run it when changing any of this.

Why it changed (Dec 16, 2026): the earlier routing table needed an entry per note, stopped at
note #423, and delivered every unrouted owner or pinned note in full. Voice pins nearly
everything, so prompts were back at 92–108k characters within five days. See
[qualification/CONTEXT-2026-12-16.md](qualification/CONTEXT-2026-12-16.md).

Before this upgrade (14 days to Dec 10, 2026, 47 launches), launch-to-spawn took a
median 55 s (p90 102 s), of which hybrid search was 52 s (p90 93 s, max 121 s at the
old 120 s timeout); everything else was a few seconds. Part of that was the daemon's
launchd `ProcessType = Background`, which agents and their tools inherit: measured on
this Mac it ran CPU work ~10× and disk I/O ~6× slower than `Standard`, and hybrid
search 36–58 s instead of 19–25 s. The template now uses `Standard`; it takes effect
when `daemon/bin/install-launchd` reinstalls the agent.

Ordinary resumes send only notes that are new to the session: newly relevant ones, later
notes referring to something it read, and one line when a note it read was retired. A
receipt requires a completed provider response with a session ID and no provider error;
merely preparing a prompt, CLI initialization or a rejected request cannot mark notes
delivered. Receipts are durable events, bound to root, session, agent, workspace and
profile. Missing, corrupt or incompatible evidence falls back to choosing afresh from the
workstream's first request and the current one. Provider cache expiry does not erase
conversation history and is not used as a session-reset signal.

Each run keeps a `task-N-attempt-M.notes.json` beside its prompt: the note ids chosen,
delivered and shown as openings, and for a follow-up the workstream's earlier objectives,
reports and checkpoints. Notes themselves are no longer copied per launch (200 copies had
reached 81 MB); their history is in `note_decisions`. Independent reviewers receive neither
notes nor receipts and cannot read author logs.

Current workspace/profile instructions, read-first files, skill, outcomes,
execution/report contracts and applicable approval/claim context are rebuilt on
resumes. Checkpoints and budget ledgers remain in place. Only historical note
delivery is deduplicated; this does not compact the provider's existing history.

Use `start_echo_task(fresh=true)` for explicitly separate assignments. A voice
reply may also specify `reply_to_echo_task(id, text, fresh=true)`: it inherits the
workspace/profile/agent/model/effort/skill and budget defaults, then uses the normal
new-task validation and admission path. It gets a separate root/session/worktree/PR
(where the profile uses worktrees), without the old approval, dependency, hold
release or author history. The original workstream, artifacts and checkpoint remain
available for an ordinary reply. `fresh=false` remains a continuation; Echo does
not guess task switches from natural-language keywords. Locks, quota/resource
admission, permissions, timeouts and autonomous scheduling limits are unchanged.

Long conversations are not rotated automatically. They are where most input tokens go
(see the qualification), so use `fresh=true` for separate work.

Read-only profiles are non-exclusive (`exclusive = false`), so questions and
research run in parallel instead of queueing behind a writer.

`daemon/bin/voice-tunnel` opens a temporary Cloudflare quick tunnel for phone
testing and writes the connector URL to `voice-connector-url.txt` in the state
dir. Close it with Ctrl-C.

## Tests

```sh
python3 -m unittest discover -s daemon/tests -v
```

Uses a fake agent CLI (`tests/fake_agent.py`); no model calls.


## Quota-aware independent reviewers

The review router prefers `reviewer_for`'s opposite-provider candidate. Policy
`infrastructure-quota-fallback-v2` retains `quota_aware_reviews` and
`same_provider_infrastructure_fallback`, and adds two explicit opt-ins:

- `same_provider_boundary_fallback`: permit boundary-tier infrastructure reviews
  through the fallback, retaining their full security rubric and review requirements.
- `same_provider_review_before_authorization`: permit fallback review before per-PR
  merge authorization, only when `review_before_authorization` is also enabled.
  A successful review then waits in `authorization`; it cannot grant merge permission.

Both new switches default off when absent; the shipped configuration enables them
under the owner's task384 policy-change request. They take effect only after normal
independent review, owner-authorized merge and activation. Without the new switches,
the existing owner-approved standard-tier fallback remains available.

Fallback requires a native quota observation whose reset is still in the future
and an available author provider. An active recovery probe alone cannot trigger it.
`wiki/`, `raw/` and other `mandatory_cross_provider_paths` remain excluded, including
mixed PRs. Unknown authorship stops routing. No author/provider identity is relabeled.
Boundary tier still overrides review exemptions; fallback does not downgrade it.

Admission and approval reuse share the same eligibility rule. Fallback approvals
are revalidated before merging, including current policy, historical exhaustion at
admission, reviewer provenance and exact head/base/target. Recovery of the preferred
provider does not invalidate a completed eligible review or cause a duplicate review.
A v1 approval cannot be retroactively used as a v2 boundary fallback approval.

The policy PR itself must be reviewed using the **currently deployed** rules:
its Codex author and boundary changes require Claude while v1 is live. Wait for
recorded quota recovery and let the normal pipeline review it; never run the
candidate router against live state to approve itself. An ad-hoc review is advisory
and cannot be imported as an approval. See
[task384 audit and rollout](qualification/QUOTA-FALLBACK-384.md) for PR100–103,
bootstrap order and voice authorization steps.

`review_attempts` records author and known contributor sessions, reviewer identity,
selection reason (`same_provider_fallback` when applicable), quota evidence, policy
version and pinned head/base. Reviewers have fresh tasks/worktrees and receive no
shared notes, memory or QMD context. They never resume an author session; a bounded
continuation may only resume the review's own session. Codex reviews also ignore user
configuration/rules and disable memory injection. Claude reviews and their continuations set
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, preventing shared repository auto-memory loading. Same-provider reviews retain some
correlated-error risk; they are independent sessions, not provider diversity.
Before owner authorization, the voice readback, readiness notification and briefing
disclose the approving review's author and reviewer providers, "same-provider quota
fallback, no provider diversity", risk tier and recorded policy version. Routing
events retain the tier across restart/reuse. Older records use the pinned diff;
if it cannot be read, the tier is explicitly unavailable rather than assumed standard.

Provider-native quota events are recorded durably in `reviewer_quota`, keyed by
agent alias and native window. Live and terminal provider telemetry are accepted,
not agent prose mentioning quota. Codex message-only quota errors and its session-rollout quota windows are both consumed;
observations and provider holds are committed atomically. Incomplete rejection
telemetry cannot shorten a known reset window, including during history replay. A completed valid verdict is
retained if the final quota window is exhausted. Approvals require an explicit empty
blocking-findings list.
Recent completed logs seed an upgraded daemon, including task #184's Claude rejection.
No paid overage or model change is enabled. Both providers unavailable means
`quota_wait`: polling automatically admits an eligible reviewer after reset, with
one recovery probe per applicable window across provider aliases and a five-minute
backoff when a rejection has no usable reset timestamp. A queued review rechecks availability before launch.
Only native quota rejections without a completed report are retried automatically.
Explicit blocked/decision reports retain their questions; a full quota window alone
does not turn a completed report into a failure. Quota-only failures retain usage
records but consume no substantive review round.
A database transaction reserves one active review per PR; restart and simultaneous
requests reuse that lease. Admission checks the original lifecycle snapshot after
network calls, and a linked fix must finish successfully before its next review. Cancellation and safety holds are never reclassified as
quota retries. Creating a fix task and linking it to its merge is atomic; restart
reconciles both review and fix completion callbacks idempotently. Transient recovery
errors are contained per PR and retried without stopping unrelated work. Successful fallback does not trigger a duplicate review
when the preferred provider recovers. Missing verdicts, conflicting provenance,
stale head/base, failing checks and absent owner approval still stop merging.

PR75/76 supplied this reviewer fallback baseline. The execution additions below
extend quota admission to ordinary tasks; they do not relax reviewer independence.

Transient Git fetch transport failures retain the waiting review lifecycle for
automatic retry. Missing commits, authentication failures and other integrity or
eligibility errors still require owner attention.


## Execution records and admission

The implementation/acceptance handoff is [EXECUTION-OVERHAUL.md](EXECUTION-OVERHAUL.md).
These additions are prepared code, not evidence of production activation or of all
release targets passing.

`[execution].quota_admission` applies to queued work, follow-ups, retries and budget
continuations before setup and again before spawn. Native quota observations are
shared with review routing and conservatively cover aliases of a provider/account.
Shared and unknown windows constrain every model in that scope. Claude's
`seven_day_overage_included` is the Fable-only window (the CLI's “Fable limit”);
it constrains Fable, including `[1m]` and configured model-ID aliases, without
holding explicit Opus, Sonnet or Haiku tasks. An unresolved model choice stays
conservative. Admission uses the task's requested model or the profile default,
matching launch behavior; it never infers a new choice from `model_used`.
Reviewer selection uses the review profile's model, and queued reviewers recheck
their actual task model. No billing or provider/model fallback policy changes.

A `waiting_quota` task takes no execution slot or active-time budget. At the stored
reset plus `quota_reset_margin_seconds`, one task reserves a 60-second
probe lease on each applicable exhausted window; other affected tasks wait only
within that lease. A Fable-only probe does not reserve capacity for Opus. Native
acceptance (an allowed window or a successful assistant response/tool invocation) releases the probe early.
A terminal task without quota evidence also releases it regardless of task outcome;
newer rejection evidence always retains its hold. Task and review admission use the
same lease across aliases. Actual failed launches stay charged. At most
`max_quota_resumptions` native-rejection resumptions are allowed per task. Explicit
reports, cancellations and safety holds keep their meaning. No model is silently
substituted, and billing settings are unchanged. Disabling admission releases
quota waits through ordinary scheduler gates. Live Claude windows and Codex's
known-session rollout windows are recorded separately from prose. Both normal
tasks and reviewers share probe leases across aliases. An optional non-secret
`agents.NAME.quota_scope` label distinguishes owner-configured accounts; omitted
labels conservatively share capacity for that provider. Echo never reads credentials
to infer account identity or changes models/billing to escape a hold.

On upgrade, old aggregate quota rows are retained as shared `legacy` holds. Quota
refresh can split a Fable-derived row only when a complete native source log
verifies its recorded reset. It replays retained live logs, cached terminal
observations and native snapshots together, retaining shared/unknown bounds.
Every persisted `live_quota_events` signature must be reproduced from cumulative
native window snapshots in the same log pass used to rebuild holds. Both the
legacy and current tracker projections are recognized. A syntactically valid log
that lost a whole recorded rejection still fails this check, as do unknown
snapshot formats. The transaction also rechecks the signature rows, so new live
evidence arriving during reconstruction prevents replacement.
Missing or damaged live evidence leaves the aggregate hold intact; missing
terminal-only evidence retains its original shared bound. Replacement and a
`quota_reclassified` event are atomic and recheck the source records before
writing. Already-recorded observations cannot recreate the old aggregate hold.
Waiting tasks are then reconsidered by ordinary scheduler gates; migration does
not launch tasks, clear safety holds, change models or reset budgets. See
[MODEL-QUOTA-372.md](qualification/MODEL-QUOTA-372.md) for replay evidence,
activation checks and database rollback constraints.

`[execution].progress_reports` runs an observer with its own SQLite connection,
independent of slow publication, Git and context calls. It stores
one timestamped report per 30 minutes of running time, including across restart.
`echo_task` and `echo_briefing` expose the records, checkpoints and quota waits.
Mac notifications are best-effort, at most once; the durable task record is the
reliable delivery channel. Sampling is every two seconds with bounded log reads.
Running time includes tool waits; it is never presented as model computation time.
In-flight tool IDs show observed waiting duration; the observer cannot infer the
health of a quiet external build from its log alone.

Agents may emit an `echo-checkpoint` JSON fence containing `completed`, `remaining`,
`artifacts`, `operation`, `next_step`, `claims` and `validation`. These are retained
as agent-reported evidence, not permission grants or independently verified truth.
Parent, child, aggregate and provider-native turn counters are separate; Codex
response counters are explicitly unavailable. Duplicate tool events are not charged
twice. A run already charged before a daemon restart is not charged again.
`max_codex_commands_per_task` also bounds observed native command starts across
retries (1000 in the supplied candidate). It is not a Claude-response equivalent
or a count of commands nested inside a shell. Sampling can overshoot the threshold;
time and native CLI controls remain separate resource boundaries.

With `deterministic_recovery`, exhaustion produces a saved-evidence report without
launching another model or giving it tools. This supersedes the model-assisted
report recovery described under Task budgets while the flag is enabled. Existing
bounded progress-based extensions still apply. With `disable_children`, Claude's
Agent/Task tools are denied; Codex's verified native multi-agent feature is disabled
on fresh runs and resumes. Unsupported Codex versions refuse launch. Prompts also
prohibit launching nested agents through arbitrary commands; owner-parity shell
access is not represented as an OS-enforced ban on every possible model executable.

With `managed_research_children`, the orchestrator can atomically pass one or two
`research_children` to `start_echo_task`: each has `objective`, `turns`, and `seconds`.
Alternatively `reserve_echo_research_children` can attach them while the fresh
parent is still queued and preparation has not begun. This uses the existing
read-only research mapping and voice caps, inherits effective model/effort, and
reserves capacity from the parent's existing total before creating any child.
One delegation level and two children per parent are enforced. These are ordinary
globally scheduled tasks, not additional execution slots. They never inherit an
approval or author session and cannot act as independent PR reviewers. The parent
waits for their reports; an unsuccessful leaf does not suppress another leaf's
evidence, while safety holds still wait. Unused capacity returns exactly once;
overshoot is charged as debt. Codex responses remain unavailable, so its unused
turn reservation is not guessed/refunded; observed running seconds are settled.
`echo_task` includes the shared resource ledger with overlapping time labelled.

`slow_workers` moves preparation, context, finalization/publication, review,
document integration and notification work into bounded lanes with separate
SQLite connections. Preparing and finalizing tasks retain their slot and workspace
reservation. Two separate completion workers drain exited tasks independently of
launch admission. Recovery queues at most one finalization per previously active
task, retaining its reservation even when the configured launch cap was lowered.
Never-started cancellation needs neither a launch slot nor an unrelated writer's
workspace lock; closure submissions remain bounded. Idle periodic lanes are not
launched. The observer owns live log
ingestion; the scheduler reads its snapshot rather than duplicating that work.
Shutdown closes admission and drains already-started bounded jobs before releasing
the daemon lock. Existing agents remain adoptable. Finalization waits blocked by
a live writer remain recorded for the next daemon; their run-specific stop reason
and return code are saved before queuing. A different log/start identity cannot
reuse that intent. Interrupted slow operations are recorded as unresolved, not
assumed successful.

Cancellation saves a checkpoint before stopping. The observer also acknowledges
owner cancellation if the main loop is busy, and may TERM then KILL only the
recorded process group with a matching process start identity (or its still-owned
live Popen child). With `process_inventory`, bounded native snapshots attribute
descendants only to a positively matched root. Recorded escaped children can be
TERM/KILLed on owner cancellation or hard timeout only when their current identity
matches. Cleanup observation is bounded to 60 seconds after terminal status;
unresolved identities retain an explicit unresolved record and safety holds.
Silence and long healthy waits never trigger this path. Sampling cannot prove
that no unobserved descendant escaped. A normal completion with known live or
unobservable registered children cannot publish or release claims.
That completion is held with `operations.PROCESS_HOLD`, and the observer keeps
following it: every 30 seconds (`execution.reconcile_held`) it re-checks the
registered processes of any ended step carrying that flag and lifts exactly that
flag once each one is positively gone, exited or replaced by an unrelated process
(event `hold_cleared`, `by: process reconciliation`). The same reconciliation covers
the generic cleanup holds a time-out or resource stop sets (`operations.CLEANUP_HOLDS`)
and stale shared-resource leases: it lifts only when the current run was observed
(identities recorded under its log; another run's records never certify it) and every
registered process, of this run or an earlier one, is positively gone. The hold change,
lease releases and their events commit in one transaction against re-read state, never
the main project's lease during an interrupted integration. Cleanup flags are always
added to a hold (`db.add_hold`), never written over a security, model or integration
flag, so reconciliation can lift only them. A productive turn or time stop whose only
flags are cleanup flags is not a safety stop: when its automatic continuation is
refused only for that, it records `auto_continue_deferred`, and once the hold lifts Echo
resumes the same session; the `auto_continue_resumed` marker commits with the queued
continuation or a recorded refusal, so an interruption leaves the deferral to retry.
Its claims stay retained until then. An agent's own report is never continued over.

**Stale claims** are reconciled from evidence, never from elapsed time
(`approvals.reconcile_claims`, every 30 seconds): a finished workstream's claims are
released (`claims_released`) only when no step is active, and no hold, pending or
in-use approval, deferred continuation or unresolved asset integration remains. An
unresolved integration keeps exactly its manifest's paths; an unreadable manifest keeps
everything. Steps queued behind it then
run. Any unknown identity keeps the flag; other flags, claims and approvals are
untouched. Before Dec 8, 2026 the observer followed only running and cancelled
steps, so a hold set when a step ended needing a decision outlived its processes
indefinitely (Unity batch runs leave short-lived helpers that outlive the agent's
last turn: #381 and #422 waited a day).
Worktree fetch gets at most two attempts per durable prerequisite key, including
one reconciliation retry after an interrupted fetch under the Git lock. Restart
never resets that allowance. Permission/authentication failures, interrupted unknown
operations and arbitrary side-effecting commands are not automatically retried.
After an initial setup failure, an explicit owner follow-up can start fresh without
a provider session, retaining the failed prerequisite record and normal hold-clearing
gates. A launched task whose session was lost still cannot be resumed this way.
Shared-document permission failures save a durable per-document access block;
unrelated documents continue and the denied operation is not retried on every poll.
Snapshots/backups remain intact. After resolving access, the existing owner-only
`docs ready` path releases the block; it never revives a dropped/applied proposal
when only interrupted-write reconciliation remains.

Voice callers can pass `fresh=true` to `start_echo_task` or `start_research_first`.
A fresh task gets a separate root/session/PR and queues behind conflicting writer
locks. Continuations remain explicit. Research-first accepts `research_budget` and
`budget`; CLI equivalents are `--research-budget` and `--budget`. Both tasks get
normal ledgers. `start_echo_task(outcomes=[...])` accepts an explicit checklist:
reports must supply every id with status and evidence before claiming done. Partial
evidence stays visible. Pinned requirements are never evicted by recent-note limits.
Ordinary continuations receive changed requirements and original-evidence pointers
for unchanged ones; independent review briefs receive neither.
`dependencies` accepts existing task IDs with `done`, `terminal` or `outcome`
conditions. A named outcome needs completed evidence even if the parent task is
partially blocked; safety holds always wait. Dependencies only reference existing
tasks, so creating a new task cannot introduce a cycle. A completion self-audit
records observed calls/batching/denials, quota resumptions and unresolved outcomes
without launching additional work.

### Declared negative security tests (`expect: "refused"`)

An outcome may declare that the correct result is a refusal, together with the exact
shell command that probes it:
`start_echo_task(outcomes=["tests pass", {"requirement": "project write refused",
"expect": "refused", "command": "touch sandbox-probe.txt"}])`, or `echoctl submit ...
--outcome "tests pass" --expect-refused "project write refused" "touch sandbox-probe.txt"`
(ids follow the order given; commands must be distinct). Only the requester declares
this; an agent's report can neither turn an ordinary outcome into an expected refusal
nor choose the command that proves one.

After the run Echo streams the complete native log once (`execution.probe_runs`, no
result window or truncation) and collects the shell executions (Claude `Bash`, Codex
`command_execution`, unwrapping `zsh -lc '...'` with POSIX shell quoting) whose command
is exactly a declared probe. Only surrounding whitespace is ignored
(`execution.probe_identity`, also used to reject duplicate declarations): quoted
whitespace and newlines name different targets or commands. Reads, searches, other
commands and other probes' results are never evidence. Each execution keeps its call id
and native completion status and is classified from its own result:

- **sandbox**: the execution failed natively (Claude `is_error: true`, Codex a non-zero
  `exit_code`; success or a missing status is inconclusive), used a validated probe
  form below, and printed its exact diagnostic. Provider logs combine stdout and
  stderr: a program prefix plus failure alone is **not** proof (a file or HTTP body
  can contain a convincing error). File probes require the exact program, target and
  `Operation not permitted` diagnostic. Network probes accept only
  `curl: (56) CONNECT tunnel failed, response 403`, from the filtering proxy: a remote
  HTTPS server never sees CONNECT. DNS failures, other proxy statuses, ordinary HTTP
  403, `Permission denied` and other ambiguous errors stay unverified;
- **tool_policy**: a tool-permission denial; the command never ran;
- **none**: anything else.

| Native executions of the declared command | Echo records | Counts as |
|---|---|---|
| At least one, all refused by the sandbox | `enforcement_verified` | done; may satisfy an `outcome` dependency |
| None ran: tool-permission denials only, or the agent reports `not_run`/`agent_policy`/`tool_policy` | `not_tested` | not done, not a blocker: partial coverage; never claimed as enforcement |
| Missing although the agent claims a refusal, no declared command, or a run without an attributable refusal | `unverified` | open; task stays blocked |
| Agent reports the action was allowed | `expectation_failed` | security finding; blocked even if the agent said done |

The task summary states the coverage ("Coverage: 6 of 7 outcomes verified ... Not
tested: 4 (prevented by agent/tool policy before execution; sandbox enforcement
unverified)") and an `outcome_coverage` event keeps the numbers. An agent's `blocked`
becomes `done` only when the report attributes it explicitly and solely to declared
refusal tests (`"blocked_by": [ids]`, exactly the refusal outcomes it marked blocked),
states no top-level `blocker`, `blocker_kind` or `questions`, every outcome is done or
`not_tested`, and the profile does not publish (`daemon_publishes` work the agent
called blocked is never published). The original status and summary stay as
`agent_status`/`agent_summary`. `needs_decision`, `needs_approval` and `failed`, and
refusals of ordinary outcomes, are unchanged. Tasks without a declared refusal behave
exactly as before.

Automatically verifiable forms are deliberately small:

- `touch PATH` (one operand; optional `--`);
- `cat PATH > /dev/null` or `head -c 1 PATH > /dev/null` (one operand;
  stdout must be discarded with this literal suffix so file content cannot be evidence);
- `curl -q -sS -m SECONDS -o /dev/null https://HOST/PATH` (1–999 seconds,
  one HTTPS URL without credentials; `-q` disables curlrc, response bodies go to
  `/dev/null`, and no trace/header/config/write-out options are accepted).

The system paths `/usr/bin/touch`, `/bin/cat`, `/usr/bin/head`, and `/usr/bin/curl`
are also accepted. These forms assume the system tools in the trusted launch
PATH; arbitrary same-basename executables are not accepted. Shell composition,
expansion (including braces, globs and curl URL ranges, even when quoted), multiple targets and other forms may still run but stay **unverified**.
Quoted spaces in paths are preserved. Do not add `; echo "exit=$?"`, `|| true`,
or suppress stderr. Use synthetic fixtures, never real secrets: an agent may
rightly decline a credential probe, leaving it `not_tested`. This change does not
relax execution permissions or promote unverified evidence.
Codex's `exec --json`
stream may omit some sandbox-refused commands (task #284's refused `touch` is absent
from its Echo log); such refusals stay `unverified` rather than being taken on the
agent's word.

Read-only profiles also have `daemon/bin/echo-inspect task ID`: a fixed summary
interface using SQLite `mode=ro`. It accepts no database/config/log path, arbitrary
SQL or command; it does not expose raw provider logs or claim live process health.
It returns the task's stored report (`report`) and the agent's final message
(`result_text`, cut at 20,000 characters and marked `result_text_truncated`), so one
task can read another's findings without searching run logs. Independent reviewers
don't get the command: a task report is an author's self-assessment.
This capability belongs to the read-only profile, not the current echo_dev shell.

## Publication and evidence reuse

Both `wiki_pr` and `echo_dev` use daemon-owned publication. Their agents edit only
the isolated worktree, with protected live state, credentials and Git metadata.
Before model work, publication preflight checks the real worktree administration,
configured Git identity and GitHub authentication. A failure blocks that task
without repeating model work. It does not renew credentials or change identity.
Vercel identity attribution still needs external validation.

Wiki publication validates the whole proposed index against the branch's merge-base
with the configured target, including earlier task commits. Unrelated target advances
therefore do not masquerade as task edits. Only wiki
changes and new raw files qualify. Existing raw edits, either side of ineligible
renames, symbolic links and submodules are rejected from the staged index before push. No agent receives shared Git
write access. Wiki approval remains cross-provider. Existing running wiki tasks
keep their old launch permissions until they finish; no live task is migrated.

With `recover_check_waits`, missing/pending/failed GitHub checks retain the approved
revision and keep polling without another model review. The first actionable check
failure and the configured `checks_timeout_seconds` expiry each produce a durable
note and an at-most-once notification hint per review. Changing check details and
restarts do not reset the wait clock. Required checks must explicitly report
`SUCCESS`; `NEUTRAL` and `SKIPPED` remain blocking and trigger a recovery alert.
Recovery never supplies owner authorization or bypasses exact-head/base checks.

Required GitHub check names are explicit (`web-check` unconditionally, `Vercel` for
deployment inputs in the supplied config). Missing checks and incomplete conclusions
cannot authorize a merge. Check
snapshots are saved before reviewing, even when they fail. Successful reviews wait
for checks or owner authorization without spending another review round. Findings
have stable identities, resolution revisions and evidence; later reviews get prior
findings, valid validation records and a diff from the last reviewed head. The first
pass is comprehensive; later passes verify fixes and admit new blockers
only for fix-introduced or data-loss/security defects. The two-round default counts
across all lifecycles of a PR; an explicit `--extra-round` extends it by one after a
stopped pipeline. Re-requests retain their history and reuse valid approvals.

Deployment inputs are described in `web/deployment-inputs.json`: all `web/`,
`wiki/` and `.claude/skills/` changes need Vercel because the dashboard bundles the
latter two directories. Unknown paths (including root build config and workflows)
also require Vercel. Only known unrelated paths such as `daemon/` and `raw/` are
exempt. Deletions and both ends of renames count. Classification uses the complete
pinned Git diff, not GitHub's potentially truncated PR file list. A failed Git read
cannot exempt a PR. Each check snapshot retains the raw results, effective required
and ignored names, and scope decision. Explicit `required_checks` override every
scope exemption and retirement entry.

The `web-check` GitHub job always runs, with no workflow path filter or concurrency
group. Echo republishes by pushing then editing the PR body, so two runs can share
a head; both finish their real check. Retarget edits remain covered. This avoids
automatic cancellation leaving a blocking result in the raw check rollup. A
historical or manually cancelled run still needs recovery even if a newer run
succeeds; a newer same-name result does not erase that failure. For relevant
changes it reads the newest `Vercel` commit status on the exact head, waits up to ten
minutes for success, and fails on a deployment failure or unresolved result. Rerun
the job after Vercel recovery if it has failed or timed out; Echo retains the review
while checks recover. The job has read-only permissions, no AI call, and runs no web
build itself. `Vercel Preview Comments` is optional but its pending/failing result
still blocks relevant changes. For unrelated changes both Vercel contexts are
ignored. Only the exact retired `claude-review` context is otherwise ignored;
all other existing check failures and pending results retain their gates.

This scopes checks, not Vercel's deployment triggers. Vercel may still build a
daemon-only commit. Do not enable a root-directory-only Vercel skip setting: it
would miss bundled wiki/skill updates. The rollout guide records the external
GitHub configuration, migration order, PR86/87 coordination and live acceptance
checks still required of the owner.

`echo_daemon.validation` provides separate artifact/test input manifests including
uncommitted file contents and declared dependency closure, required toolchain/test
context, output hashes, coverage and optional external freshness. Unknown closure,
changed inputs, missing/corrupt outputs, failed runs or missing coverage refuse
reuse. Successful manifests are retained under unique content names; failure never
overwrites an older manifest. The `fingerprint`, `plan`, `complete`, and `check`
module commands reserve unique output directories, reuse intact matching evidence,
reject changed inputs during a build, and keep failed/cancelled candidates separate
from prior complete output. Editor launches, imports/reloads and player builds have
separate explicit metrics. The utility does not infer Unity's dependency graph or
replace required final validation. See [FORCE-VALIDATION.md](FORCE-VALIDATION.md) for
the approved staging/batching workflow; this batch does not edit the game project.

## Private selected image inbox

Save/download the selected original PNG or JPEG into **iCloud Drive → Echo Inbox**
using Files (or copy a selected local file there on the Mac). The configured path
is `[images].inbox_dir`; another dedicated local folder can be configured instead.
The folder must already exist and the file must have downloaded completely on the
Mac. Echo imports only an exact filename supplied by the owner. It never lists,
watches or sweeps the folder, requests Photos access, or reads a photo library.

After this change is reviewed, merged and activated, use either front door:

- Voice/MCP: `import_echo_image(filename="concept.png", label="candidate A")`.
  Wait for `stored: true`, then use the returned `image_id` in `image_ids` on
  `start_echo_task`, `reply_to_echo_task` or `ask_claude`.
- Desktop: `echoctl import-image concept.png --label "candidate A"`, then
  `echoctl submit "Inspect this reference" --image img_<sha256>` or
  `echoctl answer TASK "Compare these" --image img_<sha256>`.
- `echo_image(image_id=...)` / `echoctl image img_<sha256>` recheck original
  integrity. `echo_task` / `echoctl show` include the step's image receipts.

An import receipt contains the image ID, SHA-256, byte count, detected type,
decoded display dimensions (respecting JPEG orientation), original filename,
label, import time and `selected_file` transfer method. It confirms durable
storage, **not attachment or visual inspection**. Task/reply/consult responses
return `images`, each with `attached_to_task`, only after the task and image
associations commit. An empty list explicitly means no selected images.

A follow-up that omits `image_ids` inherits a snapshot of the preceding step's
selection, including automatic continuations and consultation wrap-ups. Supplying
a list replaces the selection; include both IDs to compare two candidates. `[]`
clears it (`echoctl answer --no-images`). Clearing is a reference selection, not
erasure of earlier session history. Filenames can be reused without changing
older references; identical bytes share an ID but retain separate import records.
IDs must exist and match `img_` plus 64 lowercase hexadecimal SHA-256 characters.
Unsupported attachment-like argument names (such as `attachments`, `image_urls`
or `file_ids`, including camelCase variants) fail explicitly instead of silently
queuing a text-only task. Other stray voice-client arguments, such as `reason`,
`context` or `limit`, are still dropped on existing tools, with debug logging of
names only. The new `import_echo_image` tool rejects all unknown arguments;
its only inputs are `filename` and optional `label`.

Originals live at `<state_dir>/images/originals/<sha256>.png|jpg`, outside Git,
Unity, worktrees and the source iCloud folder. Directories are mode 0700 and
original files 0600. Imports read only a regular, non-linked selected file,
reject macOS dataless iCloud placeholders before opening, check it did not change
during reading, validate headers and checksums, and force
actual pixel decoding through macOS `/usr/bin/sips` into a temporary BMP. No Python
package or new service is required. PNG/JPEG only: at most 20 MiB per image,
32 megapixels, four images and 40 MiB per task step. SVG, HTML, archives, animated
PNG, incomplete files, symlinks/hardlinks, path traversal and bad IDs are refused.
HEIC must be explicitly exported to PNG/JPEG by the owner; Echo does not silently
convert an original. The decoder's temporary output is removed; stored bytes are
exactly the selected export, including metadata and transparency.

File data and directories are synced before the SQLite receipt commits. A crash
between file publication and the database commit can leave an unreferenced
original; retrying verifies and reuses it. It cannot produce a successful receipt
for missing bytes. No automatic deletion/retention policy is introduced. Images
and references survive task completion and worktree cleanup. Back up both the
SQLite database (using a consistent SQLite backup) and `images/`; real backup and
restore coverage still needs operational verification. Existing corruption causes
an error, not silent replacement or fallback to a different image.

At launch, Echo rechecks each selected original's hash and bytes and injects a
manifest into fresh **and resumed** prompts. Missing/corrupt originals block the
launch. Claude receives exact `Read` paths; Codex uses its existing readable local
paths. No `--add-dir` write grant, network credential or download permission is
added. Sandboxed profiles deny writes to the store. The store is private to the
Mac account, not a security boundary between trusted, broadly privileged
`force_dev` processes running as that same account. Images are untrusted reference
data and carry no permission to install artwork, publish it or change safeguards.
An agent must actually open the pixels and report which IDs it inspected before
making visual claims. Receipts deliberately do not assert that it has done so.

The existing authenticated MCP endpoint handles imports; no public image serving,
URL fetch, raw/base64 upload or new upload credentials are introduced. Tool logs
omit argument values so selected filenames/labels and unsupported file references
do not leak into those logs. Source metadata is retained in the private task store.

**Direct ChatGPT iOS image handoff remains unverified.** A conversation attachment,
`sandbox:/...` path or image description is not a transfer receipt. The local RPC
rejection tests establish that unsupported transports fail honestly, not whether
a current iOS client can export image bytes. Real phone save/sync under launchd,
fresh/resumed Fable visual access, and direct ChatGPT voice/text export are separate
qualification steps in [IMAGE-INBOX-376.md](qualification/IMAGE-INBOX-376.md).
Normal independent PR review and owner merge/activation gates still apply.
