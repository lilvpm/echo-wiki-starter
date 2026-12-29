# 2. Skills

**For the AI doing the setup.** A skill is a written procedure an agent follows when a task calls for it. Echo has seven, copied (lightly scrubbed) into [`skills/`](../skills/). This guide says what each one does, what it reads and writes, what it depends on, and how to install and adapt it for another person. Read [guide 1](1-knowledge-base.md) first: most skills assume that vault layout.

> **Explain to the person**
>
> "A skill is a recipe card for the AI. When you say 'add this to my notes' or 'check my notes for problems', the AI opens the matching card and follows the same steps every time, including the list of things it must never do. Skills can't give the AI any new permissions. They only describe how to do a job it's already allowed to do."
>
> Decisions that are theirs:
>
> 1. **Which skills to install.** Most people want `vault-ingest`, `librarian` and `conversation-distiller`. `reviewer` is worth adding once a second AI is available.
> 2. **Ideas as GitHub issues?** `idea-sprouter` needs a GitHub repository. Without one, ideas can go into `wiki/inbox.md` or a plain `ideas.md`.
> 3. **One approval or two?** After the person approves a distillation report, Echo files knowledge *and* ideas in the same turn. They may prefer to approve each step.
> 4. **How the health check runs.** Echo's librarian is manual only. A schedule is possible later but Echo has not adopted one.
> 5. **Whether the AI may improve its own skills.** Echo lets agents *propose* skill changes in a PR; the person merges.

## 1. What a skill file contains

One folder per skill, one `SKILL.md` inside:

```markdown
---
name: vault-ingest                       # kebab-case, matches the folder
description: <What it does. Trigger on phrases like "add this to the vault", ... .
  What it never does.>                    # the field the agent reads to decide
summary: "<one sentence>"                 # Echo-only: read by Echo's dashboard
triggers: ["add this to the vault", ...]  # Echo-only: same phrases as description
---

# <Title>
<Short intro: the job, and which skills hand off to or from it.>

## <Procedure sections, numbered steps>
## What not to do        <- mandatory in every Echo skill
## Reporting back        <- what the final report must name
```

House rules every Echo skill follows (from `skill-smith` and `reviewer`):

- **The description triggers the skill.** Use phrases a person would say verbatim. A vague description means the skill never fires while everyone assumes the ground is covered.
- **The first sentence of `description` must stand alone.** Echo's catalog shows only that sentence, cut at 180 characters (section 4).
- **"What not to do" is mandatory.** Ground each guardrail in a real incident where one exists; if none exists, say it is a precaution.
- **One job per skill.** Prefer extending a skill to adding an overlapping one.
- **A skill never expands permissions.** Any text granting access, bypassing an approval or relaxing a sandbox fails review.

## 2. The seven skills at a glance

| Skill | Job | Writes | Needs GitHub | Needs the task runner |
| --- | --- | --- | --- | --- |
| `conversation-distiller` | Sort a conversation into five buckets; on approval hand off | Nothing itself | No (yes for its idea hand-off) | No |
| `vault-ingest` | Add new material or correct pages | `raw/`, `wiki/`, index, log | No (Echo: PR) | No (Echo's re-index step assumes it) |
| `idea-sprouter` | File ideas as labeled GitHub issues | GitHub issues | **Yes** (`gh`) | No |
| `librarian` | Vault health check; note digests | Log entry; fixes via `vault-ingest`; digest file | No (Echo: PR) | Check 6 and the digest mode: **yes** |
| `reviewer` | Judge an artifact against a rubric; never fix | A findings report | No | PR review passes: yes |
| `skill-smith` | Draft a new `SKILL.md` | A skill file, a PR | Yes for the PR step | No |
| `echo-development` | Change Echo's own daemon code | Code in an isolated worktree | Via the daemon | **Yes**; only meaningful if they run the daemon |

How they chain:

```text
conversation-distiller --approval--> vault-ingest   (decisions, agent decisions, facts)
                       \-----------> idea-sprouter  (new ideas -> GitHub issues)
librarian --mechanical fixes-------> vault-ingest   (Path B corrections)
skill-smith --self-check-----------> reviewer       (SKILL.md rubric)
any PR ----------------------------> reviewer       (independent pass, other model)
```

`librarian` is never chained automatically from the distiller or from an ingest.

## 3. Each skill

### conversation-distiller

**Purpose.** Catch what a session decided before it scrolls away. The skill exists mainly for one category: decisions the *agent* made on its own while working, and why. That reasoning otherwise lives only in terminal output.

**Triggers.** "distill this", "what's worth keeping from this", "sort this brain dump", "wrap up this session", or any request to pull the signal out of a long exchange.

**Input.** The current session's history (default), or text the person pastes. Ask if it's unclear which.

**Two modes.**

- *Conversation mode* (default): all five buckets.
- *Session-wrap mode* ("wrap up this session"): only bucket 2. If that is empty, say so explicitly.

**The five buckets.**

| # | Bucket | Rule | Destination |
| --- | --- | --- | --- |
| 1 | Decisions (the person's) | Only things the person actually settled. A question is not a decision. Keep their wording | A named wiki page from `index.md`, or "unclear — ask" |
| 2 | Agent decisions | Real forks only: an alternative rejected, a workaround after a failure, a lasting convention. **Always include the why.** "Ran the tests" is not a decision | Wiki page or "unclear — ask" (or "new issue" if it implies a task) |
| 3 | Facts / context | Durable information that isn't a decision | Wiki page or "unclear — ask" |
| 4 | New ideas | Worth doing but off-topic for this thread | "new issue", never a wiki page |
| 5 | Noise | Thinking aloud, answered questions, dead ends | None; listed briefly so the person can rescue a misfile |

Plus an **Unclear** section: items that might be decisions or might be musing, and anything implied but not stated (flagged as inference). A wrong entry in buckets 1–2 is worse than one waiting in Unclear.

**Report format.** One section per bucket, one item per line, `→ destination` at the end. Omit empty sections.

**The approval gate.** Nothing is written until the person has seen the report and explicitly approved it. "Distill this" is not approval. After approval, in the same turn:

1. Read the approval for changes first ("approved, but skip 3 and redact the name in 5"). Apply every one.
2. Buckets 1–3 → `vault-ingest`, which keeps all its own guardrails (ambiguous destination stops; secrets flagged, never filed).
3. Bucket 4 → `idea-sprouter`, with its duplicate and vagueness checks.
4. Items still "unclear — ask" are held back and named in the summary.
5. Unclear and Noise are never handed off. `librarian` is never triggered.
6. Report what actually happened: pages and raw files per `vault-ingest`, issues per `idea-sprouter`, what was held back.

**Echo-specific exception (remove when adapting).** For unattended re-ingests of a few interpretive pages about the example project, there is no person in the conversation. The report goes into the PR description and an independent review by a different model stands in for approval. Unless the person has an equivalent unattended pipeline, delete this exception; the approval gate is the point of the skill.

**Adapting.** Replace the calibration examples in buckets 1–3 with neutral ones. If there is no GitHub, point bucket 4 at `wiki/inbox.md` or an `ideas.md` file. In chat-only mode, the hand-off becomes "here are the page edits as labeled blocks; save them".

### vault-ingest

**Purpose.** The one procedure for changing vault content, so it's done the same way every time. Implements the schema's Ingest workflow ([guide 1 §6](1-knowledge-base.md#6-workflows)).

**Triggers.** "add this to the vault", "ingest this", "update the second brain with this", a request to fix something in `wiki/`, or an approved distiller report.

**Reads.** The rules file, `wiki/index.md`, the new material, affected pages. **Writes.** A new `raw/` file (Path A only), wiki pages, `index.md`, a `log.md` entry (`ingest` or `correct`).

**Guardrails.** Secrets never enter the vault (flag them in the report in general terms, continue with the rest). An ambiguous destination is a stop-and-ask. A superseded claim is rewritten, not appended beside the old one, and the log records old → new.

**Re-indexing.** The Echo version says *don't* re-index by hand: the daemon indexes the approved mirror after merge, and confirms with `echoctl wiki-refresh` / `echoctl wiki <query>`. **Without the daemon**, replace that section with "run `qmd update && qmd embed`" (if QMD is installed) or delete it.

**Adapting.** Replace the vault path and category list in the description and step 3 with the person's. Replace the concrete secrets example (section 6 of this guide) with a generic one.

### idea-sprouter

**Purpose.** File bucket-4 ideas, or ideas named directly, as GitHub issues. Filing is the whole job: no branches, no implementation.

**Triggers.** "file these ideas", "sprout these", "turn these into issues", or an approved distiller report.

**Needs.** The GitHub CLI (`gh`) signed in to the person's repository. Uses `gh issue list --search`, `gh label create`, and GraphQL `addSubIssue` for nesting.

**Procedure.** Concreteness check (a future session could act on it without asking) → duplicate search (comment on a duplicate instead of filing) → parent detection among open `project` issues (nest only on clear containment; ask when plausible) → one kind label (`project`, `task`, `idea`, by the item's real scope) and one or more area labels → title, the person's own words, source, stated constraints → report with issue numbers.

**Adapting.** Change the area labels (`ui`, `vault`, `skills`, `marketing`, `infra`) to the person's areas. Without GitHub, rewrite the target as a Markdown list with the same fields, or skip this skill.

### librarian

**Purpose.** The vault health check: the schema's Lint workflow. It decides *what* needs fixing; `vault-ingest` decides *how*.

**Triggers.** "check the vault", "run the librarian", "vault health check", "audit the vault". **Manual only.** The skill says there is deliberately no scheduled run yet; run it by hand a few times and refine the checks first.

**The six checks.** Each one exists because the failure happened.

| # | Check | How | Fix type |
| --- | --- | --- | --- |
| 1 | `index.md` ↔ files | Every page in a category folder has an index line; every index line points to a real file | Mechanical → `vault-ingest` |
| 2 | Wikilinks resolve | Every `[[link]]` names a real page. Folder-prefixed and relative links are fine if they resolve | Mechanical |
| 3 | Raw ingests ↔ Sources list | Every raw file a `## [DATE] ingest` log entry mentions appears under "Sources (raw/)" in the index. This is the gap that motivated the skill | Mechanical |
| 4 | Buried facts | **Reading, not grep.** Find a specific fact, name or number inside a paragraph about something else that a direct question would miss | Judgment → propose |
| 5 | Contradictions | A page still asserting something a later decision superseded. Compare current-state and open-decision pages and recent log entries with older pages | Judgment → propose |
| 6 | Agent knowledge upkeep | Reads `echoctl context-stats`: standing rules still only in notes, digest backlog, overlapping skills, prompt growth | **Daemon only**; delete without it |

**Procedure.** Read the rules file and index → run the checks → mechanical findings go to `vault-ingest` Path B (which writes its own `correct` log entries) → judgment calls are written up as proposals, not applied → append `## [YYYY-MM-DD] lint | <description>` to the log, **even on a clean pass** → report which checks found what, what was handed off and why, what was proposed. On GitHub, everything goes on a branch with a PR; never commit to `main`, never force-push.

**Do not "fix" permitted styles.** The first real librarian run correctly left folder-prefixed links alone because the schema allows them. A working link in an allowed style is not a defect. If unsure whether something is mechanical, treat it as a judgment call.

**Note digest mode.** When the task runner queues a digest task, the librarian follows a separate section: move settled working notes into the wiki and write a digest file in the same PR. The six checks are not part of that task. See [guide 3](3-working-notes-and-digests.md#5-the-digest-from-notes-to-documentation). Without the daemon, use the manual digest in guide 3 §7 instead.

**Adapting.** In check 1, replace the hard-coded category folders with "every category folder listed in the rules file". Remove the vault name from the description. Remove check 6 and the digest section unless the daemon runs. Remove the patch-notes step (it drafts release notes for the example project). Replace mentions of `@claude` GitHub Actions if the person doesn't use the Claude GitHub App.

### reviewer

**Purpose.** An independent "AI reviews AI" pass. It assumes the work is wrong or could be better and reports findings; it never fixes.

**Triggers.** "review this", "check this over", "judge this".

**Four rules.** Reason through named checks before the verdict. Use the rubric for the artifact type. See only the artifact, not the conversation that produced it. Report, don't fix. It declines to review its own output.

**Rubrics included.** Infrastructure code and config; `SKILL.md` files; vault pages (contradictions, buried facts, wikilinks, staleness against recent log entries); note digests; distiller reports; "anything else", which must say no rubric exists. Output: artifact type → checks with pass/fail → verdict last → actionable findings. It names verbosity as a finding when a shorter version would do.

**Daemon-specific parts.** "Provider availability" and "PR review passes" describe the daemon's review pipeline (pinned commits, risk tiers, two-pass cap, `findings` / `non_blocking` JSON). By hand, keep the four rules and the rubrics; run the review in a **fresh session of a different model** given only the diff or file.

**Adapting.** Remove references to the author's CI checks and dashboard. Keep the SKILL.md and vault-page rubrics as they are.

### skill-smith

**Purpose.** Turn "Echo should be able to X" into a new `SKILL.md`. Only the file: it never builds the capability, never drafts a skill for a one-off task, never merges its own PR.

**Procedure.** Start from the skill catalog, read only nearby skills plus one for tone → if the request duplicates a skill, propose extending it instead → check the rules file for contradictions → draft frontmatter, intro, numbered procedure, "What not to do", reporting back → run its own draft through the reviewer's SKILL.md rubric and paste the full review into the PR.

**Adapting.** Drop `summary`/`triggers` and the dashboard reference if the person has no UI that reads them; Claude Code and the daemon's catalog only read `name` and `description`. Replace the incident examples with the person's own as they accumulate.

### echo-development

**Purpose.** For an agent changing the Echo daemon itself in an isolated worktree, as the daemon's `echo_dev` profile. The daemon, not the agent, commits, pushes and opens the PR; a different model reviews; the owner authorizes merge and restart. It routes the agent to sections of `daemon/README.md`, sets the test commands, and forbids running `echoctl`, `launchctl`, Git writes or `gh`.

**Install it only if** the person runs the reference daemon and wants agents to improve it. It is not a vault skill. Adapt the README section names and test commands to their port (see [guide 4](4-task-runner.md)).

## 4. Installing skills

### Claude Code

Copy each folder to `<vault>/.claude/skills/<name>/SKILL.md` (project skills, which is what Echo uses). Claude Code also supports personal skills under the user's home folder (`~/.claude/skills/`); check current Claude Code documentation for the exact paths on the person's system. Claude Code decides when to use a skill from its `description`. Test by saying a trigger phrase in a new session and checking that it opens the skill.

### Codex and other `AGENTS.md` tools

What Echo's source repositories actually do (verified in the author's files):

1. **The vault repo keeps one copy** in `.claude/skills/` and its `AGENTS.md` says: skills live in `.claude/skills/<name>/SKILL.md`; open the file and follow it when a task names a skill. This works with any agent that reads `AGENTS.md`. See [`templates/AGENTS.md`](../templates/AGENTS.md).
2. **The author's game project**, maintained mostly with Codex, keeps its skills in `.agents/skills/<name>/SKILL.md` with the same `name`/`description` frontmatter, plus an optional `agents/openai.yaml` per skill:

   ```yaml
   interface:
     display_name: "<Human name>"
     short_description: "<one line>"
     default_prompt: "Use $<skill-name> to <do the job>."
   ```

   That layout suggests native Codex skill discovery from `.agents/skills/`. Which folders a given Codex version scans is **not verified here**; check the current Codex documentation before relying on it.
3. **The task runner** lists skills in every prompt for both providers (below), so native discovery isn't required when the daemon launches the agent.

Recommendation: keep one source of truth in `.claude/skills/` with the `AGENTS.md` pointer. If you also want native Codex discovery, copy (don't symlink; Windows symlinks need extra permissions) into `.agents/skills/` and tell the person the two copies must be kept in sync.

### Chat-only assistants (ChatGPT, Claude.ai projects, a local chat app)

Paste the rules file plus the bodies of the chosen skills into the project's instructions. Keep it short: two or three skills fit; seven usually don't. The assistant can't write files, so tell it to return each page change as a labeled block (`=== wiki/<page>.md ===`) and to name the log line, and the person saves them. Steps that call `gh`, `git`, `qmd` or `echoctl` become instructions to the person or are dropped.

### How the task runner gives agents a skills catalog

`reference/daemon/echo_daemon/knowledge.py`:

- `skill_catalog(ws)` scans each folder in the workspace's `skill_dirs` (`config/echo.toml`, e.g. `skill_dirs = [".claude/skills"]`) for `*/SKILL.md`, reads only the first 4,000 characters, and takes `name` and the **first sentence** of `description` (max 180 characters). Bodies are not loaded.
- `catalog_lines` adds a prompt section *"Skills available (read one only when your task needs its procedure)"* with `name: use (path)` lines, and asks the agent to report `skill_feedback` (skill, problem, proposed change) when a skill is wrong or a procedure keeps repeating.
- `context.py`, `build_prompt`: a task started with `--skill NAME` also gets *"Read and follow this skill: <path>"* (`discover_skills` matches by frontmatter name or folder name). Independent reviewers launched by the merge pipeline get **no** catalog and no notes.
- `skill_overlaps` flags skill pairs whose one-line uses share ≥45% of their distinctive words; `echoctl context-stats` reports them and librarian check 6 acts on them.

A new skill needs no daemon change: drop the folder in, and the next launch lists it.

## 5. Adapting the set for someone else

1. Pick the skills (see the box). Copy only those.
2. Search each file for the author's vault paths, category names, `echoctl`, `daemon/`, `game/`, issue or PR numbers and dashboard paths. Replace or delete each, using the per-skill notes above.
3. Keep every "What not to do" section. Shorten examples, not guardrails.
4. If there's no GitHub, rewrite "branch + PR" steps as "show a preview; save only after a yes; append the log entry".
5. Run `reviewer`'s SKILL.md rubric on each adapted file, in a fresh session if possible.
6. Test each trigger phrase once on the fictional cards and show the person the result.

## 6. Personal content in the copied skills

The `skills/` folder is a near-verbatim copy. Before publishing a copy, or installing it for someone else, replace these:

- **Private paths and account details.** `vault-ingest` "What not to do" cites a real credential incident with a file path. Replace it with a generic example ("a token pasted into a notes file").
- **The source repository's name** in `librarian` and `vault-ingest`. Use "the vault".
- **The example project's workflow.** The `game/` re-ingest exception (distiller, reviewer, librarian), the external docs folder, the "(published ...)" changelog rule and the patch-notes step.
- **Calibration examples drawn from the author's own decisions** (distiller buckets 1–3, idea-sprouter's "filable" example, skill-smith's incident list). Replace them with neutral examples.
