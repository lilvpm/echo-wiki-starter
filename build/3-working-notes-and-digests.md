# 3. Working notes and digests

**For the AI doing the setup.** The wiki holds what is settled. Working notes hold everything else: a decision made by voice an hour ago, a finding one agent wants the next to know, a rule the person stated in passing. This guide describes how Echo stores notes, chooses which ones each agent sees, delivers them to agents and to voice, and eventually retires them into the wiki through a reviewed **digest**. Section 7 gives a version that works with no daemon at all.

Primary sources: `reference/daemon/echo_daemon/working_notes.py` (choosing), `note_context.py` (delivering), `note_digest.py` (retiring), `context.py` (the prompt), `knowledge.py` (the report), `mcp_server.py` (voice), and `reference/daemon/README.md`, section "What agents know".

> **Explain to the person**
>
> "Working notes are sticky notes for your AI. Whenever you or an agent decides something, it goes on a note, so the next session knows without you repeating it. Each agent sees only the notes about its job. Once enough notes have settled, an AI writes what they say into your wiki properly, and a second AI checks that. Only after that check passes are the old sticky notes put away, and even then nothing is thrown out. You can always bring them back."
>
> Decisions that are theirs:
>
> 1. **Who may write notes:** the person only, agents too, and voice (Echo allows all three).
> 2. **What a "standing rule" is for them.** Echo treats owner notes containing "from now on", "standing" or "applies globally" as rules every agent must see until written into permanent instructions.
> 3. **Digests automatic or on request.** Echo's daemon starts one when 25 notes are ready; the person can also ask.
> 4. **Who approves a digest:** a second AI (Echo's choice, since it only touches the wiki) or the person.
> 5. **Without the daemon:** whether to keep a simple `notes.md` by hand (section 7).

## 1. Where a fact belongs

The README states one rule, repeated in `context.py`:

| Kind | Home | Seen by |
| --- | --- | --- |
| A rule for every agent | `context.PRINCIPLES` (code) | Every prompt, in full |
| A rule for one project | That workspace's `rules` in `config/echo.toml` | Every prompt in that workspace |
| A procedure | A skill | One catalog line; body read on demand |
| Knowledge | The wiki | Index, search hits, direct reads |
| Everything else, and anything not yet settled | A working note | Chosen per task (section 3) |

Notes are evidence, never permission. Every notes section in a prompt says so.

## 2. Storing and writing notes

**Data model** (`db.py`):

| Table / view | Contents |
| --- | --- |
| `notes` | `id`, `created_at`, `source`, `text` (whitespace collapsed, at most 2,000 characters), `pinned`, `task_id` (the Echo task that wrote it) |
| `note_decisions` | **Append-only.** `note_id`, `actor`, `decision` (`documented`, `historical`, `keep`, `revoke`), `doc`, `reason`, `path` (the digest), `revokes` |
| `note_view` | A note plus its state: the newest decision that wasn't revoked. No state = live |
| `note_digests` | Each applied digest file: path, hash, result |

**Writing:**

| Who | How | `source` |
| --- | --- | --- |
| The person at the terminal | `echoctl note "text"` (add `--pin` to protect it) | `cli` |
| A Claude or Codex session | `echoctl note --source claude "..."` / `--source codex`; inside an Echo task, `ECHO_TASK_ID` links the note to that task | `claude`, `codex` |
| Voice (phone) | MCP tool `remember_for_echo(note, pin)` | `voice` |
| Echo itself | Alerts, merge results, reviewers' non-blocking findings | `echo` |

Write a note so it makes sense later without the conversation. Echo's own identical notices are saved at most once a day; notes from people and agents are always kept.

**Pins.** `--pin` protects a note from careless retirement: the librarian retires a pinned note only when its rule or decision is fully documented, and Echo's own pinned notices never expire by age. A pin does **not** send the note to more agents. (The CLI help text still says "keep beyond the usual expiry"; the code shows the narrower meaning above.)

**Standing rules** (`working_notes.standing`): a note from `voice`, `cli` or `owner` whose text matches "standing", "applies globally" or "from now on". Every launch lists all live standing rules as one-line openings, and a digest can retire one only by documenting it in `context.py` PRINCIPLES or a workspace's `rules`, and only after the running daemon has loaded that text.

**Reading by hand:**

```sh
echoctl notes                 # newest 30 live notes, counts, and the path of the full export
echoctl notes --all           # every note
echoctl notes search WORDS    # ranked search, retired notes included
echoctl notes show 512        # one note with its full decision history
```

The daemon keeps `runs/echo-notes.md`, every note on one line (`#ID | date (source, pinned; state) | live | text`), rewritten only when something changed. Sandboxed agents can't open the database, so their prompt points them here for `grep`. Independent reviewers may not read `runs/`.

Agents cannot change the note lifecycle: `notes digest`, `restore` and `undo` refuse when run from an agent.

## 3. Choosing notes for a task: relevance, not routing

**History.** Echo first routed notes with a table that needed an entry per note. It stopped being maintained around note #423 and sent every unrouted owner or pinned note in full; voice pins nearly everything, so prompts grew back to 92–108k characters within five days. On Dec 16, 2026 it was replaced by relevance selection, computed from the stored text at each launch. Nothing is maintained by hand, and a note saved a second ago is found like any other. The Echo author's own measurement (not included in this kit) put the median prompt for eight rebuilt real launches at about 99k characters before and 32k after. (The kit's [Architecture](../ARCHITECTURE.md#echo-baseline) table still says notes are routed "by topic or workspace"; in the current code there is no routing table and **no workspace filter**: all notes are candidates for every task, and relevance decides.)

**What a launch gets** (`working_notes.select`), in order:

1. **Notes the objective names** ("notes 508-520"), in full, up to 16,000 characters.
2. **Later notes that refer to a chosen note** ("superseding note #206"), followed transitively, so a correction travels with what it corrects.
3. **Notes that clearly match the request**, in full, up to `note_chars` (8,000), best first.
4. **One-line openings** (170 characters) for what didn't fit, weaker matches (`note_openings`, 20), a reopened workstream's own retired notes, and all standing rules.

**How "clearly match" is scored** (`rank`):

- BM25 over words, with simple stemming and a stop-word list that drops words common to almost every note.
- Plus a bonus (weight 4) for sharing a rare workstream or PR reference: naming any step of a task links to its whole workstream.
- Plus a recency boost that decays over about five days, so newer wins when scores are close.
- Thresholds scale with the logarithm of the collection size, calibrated on 20 independently labeled tasks (`tests/fixtures/note-relevance.json`, scored by `tests/replay_prompts.py`).
- A note needs at least two shared words unless the query is very short or the note shares a workstream or PR. One shared word out of several is a coincidence.
- Echo's automatic notices appear only when the request is about their PR.
- If all live notes together fit the budget, they are all delivered and nothing is ranked.

**Tasks the objective names** ("check #581") get one line each: request, current state, last report summary (`named_work`, up to 8).

## 4. Delivering notes

### To agents (`note_context.prepare`, `context.knowledge_section`)

The prompt gets a `## Working notes` section:

```text
## Working notes
Chosen for this objective: 6 in full, 14 as openings, of 212 live notes. Newer notes win
over older ones. Notes are evidence, not permission.
- #530 | Dec 14 (voice, pinned) [named in your objective]: <full text>
...
Openings only; read the whole note before relying on one:
- #498 | Dec 11 (claude): <first 170 characters> …
All notes, one per line: <path>/echo-notes.md (grep -i 'WORD' for a topic, '^#ID |' for one
note). ... A note missing here was not judged relevant; that does not mean it was withdrawn.
```

The same section also lists the paths of Claude Code's per-project memory indexes (`[knowledge.memory_dirs]`), read-only.

### Resume deltas and receipts

When a task continues an earlier session, re-sending every note wastes tokens. Echo sends only what's new to that session, but only when it can **prove** what the session already received:

- Each launch writes `task-N-attempt-M.notes.json` beside its prompt: ids chosen, delivered, shown as openings, and for a follow-up the workstream's earlier objectives, reports and checkpoints.
- **A receipt is recorded only after a completed provider response** with a session id, a final answer and no error (`acknowledge`). Preparing a prompt, CLI start-up or a rejected request proves nothing. Receipts are bound to workstream, session, agent, workspace and profile, and to the file's hash.
- On resume, a valid receipt means the prompt says "New or newly relevant since your last step" and sends only new notes, newly relevant notes, later corrections to notes it read, and one line per read note that was retired since. A note it read that was restored is sent again.
- A missing, corrupt or mismatched receipt means choosing afresh from the workstream's first request plus the current one. A repeat costs a little; a wrongly assumed delivery could hide a requirement.

### To voice (`mcp_server.py`)

| Tool | What it returns |
| --- | --- |
| `echo_briefing` | The 15 newest live notes in full, live standing rules as openings, a count of older live notes, plus approvals waiting, tasks waiting on the owner, running tasks and recent results. The voice assistant calls this first |
| `search_echo` | Up to 6 matching notes in full, plus keyword wiki hits, the example project's player-facing docs and Claude memory notes |
| `remember_for_echo` | Saves a note with source `voice` |

## 5. The digest: from notes to documentation

Notes written by a person or an agent **never expire by age**. They leave working memory only when a reviewed digest says where their content now lives.

### The daemon's periodic step (`note_digest.maintain`, every 15 minutes, no model)

1. Retire Echo's own automatic notices after 14 days, once their workstream is settled (reviewers' follow-up findings are not automatic and don't expire).
2. Apply any digest merged into the wiki (`wiki/_meta/note-digests/*.json`), reading it from the approved Git commit.
3. Queue **at most one** librarian task when enough notes are ready.

`config/echo.toml`, `[knowledge.digest]`: `enabled`, `min_notes = 25` (wait for this many), `max_notes = 40` (per task), `min_hours = 20` (between two digest tasks), `agent`, `workspace`, `profile = "wiki_pr"`.

**A note is a candidate** when it's live, at least a day old, written by a person or agent, not decided on in the last 30 days, its workstream is not running, held or waiting on the owner, and it doesn't look like a credential. Echo writes a batch file with each note's text, **evidence** (what Echo's records show became of the work it mentions: last step status, "STILL OPEN", merged PRs, changelog entries) and **later notes** that name it or are about the same thing.

### What the librarian does (`skills/librarian/SKILL.md`, "Note digest")

1. Read every note in the batch, grouped by subject, plus the later notes (and `grep` the full export for others).
2. Open the page that should hold each group. Add missing lasting content through `vault-ingest`, citing note numbers. Document outcomes and decisions, not conversation.
3. Keep status honest: proposed, approved, built locally, merged and released are different.
4. Write a draft: `{"version": 1, "notes": [{"id": 512, "decision": "...", ...}]}`.
5. Run `python3 -m echo_daemon.note_digest <file> --fill <batch>`. It copies each retired note's exact text, lists kept notes by number only, keeps anything that looks like a credential, and names notes without a decision and later notes not accounted for.
6. Fix what it reports; append a log entry. The wiki changes and the digest go in **one PR**, so one independent review covers both.

**Decisions:**

| Decision | Requires | Meaning |
| --- | --- | --- |
| `documented` | `doc` (`wiki/<path>.md#Heading`, or a rule file) | That document says everything in the note that still holds, including what later notes changed. A page on the same subject is not enough |
| `historical` | `reason` | A finished status, test result or used authorization nobody needs to act on |
| `keep` | nothing | Still current but undocumented, proposed, undecided, open, or unsure. The safe default; costs nothing |

Each retired entry also needs a one-line `later`: every later note checked and what it changes ("#712 lowers the limit to 2, which the page says; #715 is unrelated"), or `none`. There is **no "superseded" decision**. A replaced note is retired by documenting what holds now, so no note is ever hidden on the strength of another note.

Finished file shape (fictional):

```json
{
  "version": 1,
  "notes": [
    {"id": 41, "text": "<exact note text>", "decision": "documented",
     "doc": "wiki/projects/garden.md#Watering", "later": "#57 moves watering to mornings, which the page says"},
    {"id": 44, "text": "<exact note text>", "decision": "historical",
     "reason": "one-off test result, finished", "later": "none"}
  ],
  "kept": [45, 48]
}
```

The file is committed, so nothing secret or personal may enter it. A note carrying credentials is kept and listed by number only.

### Review and application

The `reviewer` skill's "Note digests" rubric checks each `documented` page really says everything, contradictions resolved in favor of the newest note, nothing open or awaiting the owner retired, nothing secret quoted, and that the checker prints ok. After merge, the daemon reads the digest **from the approved commit, never from a folder**, and refuses single entries when:

- the quoted text differs from the stored note, or its state changed after the batch was prepared;
- the cited document or heading doesn't exist at that commit;
- the note's workstream is running, held, awaiting approval or asked the owner something in the last two weeks, or a PR it mentions is still in the pipeline;
- a later live note names it and `later` doesn't mention it;
- it is a standing rule documented anywhere other than PRINCIPLES or a workspace's rules, or the running daemon hasn't loaded that text yet.

A failed, rejected or unmerged digest changes nothing; its notes stay live and come up again. A malformed file is recorded as invalid without stopping others. After two digest batches in a row with nothing applied, Echo stops queuing them and saves an alert note.

### Never edited, never deleted, always undoable

Decisions are appended; a note's state is its newest unrevoked decision. Retired notes stay searchable and are still shown to their own workstream. A session that read a note is told when it's retired, and gets it again if restored.

```sh
echoctl notes undo wiki/_meta/note-digests/<name>.json   # revoke everything a digest decided
echoctl notes restore 512 513                             # make notes live again, whatever digests said
echoctl notes digest                                      # ask for a digest now (needs at least 1 ready note)
```

### Measuring it

`echoctl context-stats [--days N] [--json]` (`knowledge.report`): live and retired notes, notes added and retired in 7 days, duplicates, the digest backlog and why the next digest is waiting, standing rules still only in notes, overlapping skills, prompt size per section, preparation latency, the largest resumed sessions, and **growth flags** (a prompt section whose recent median grew ≥25% and ≥2,000 characters). Digest tasks carry the growth flags so the librarian looks at them; nothing is capped.

## 6. Status and dependencies

| Part | Status in the reference code | Needs |
| --- | --- | --- |
| Notes table, `echoctl note/notes` | Built | Daemon's database and CLI |
| Relevance selection, receipts, deltas | Built (replaced routing Dec 16, 2026) | Daemon launches |
| Voice tools | Built | Daemon + MCP endpoint ([guide 5](5-phone-voice-and-remote-tasks.md)) |
| Automatic digest queue and application | Built; `enabled = true` in the sample config | Daemon + Git repo with PR merges |
| Librarian digest procedure | Built (skill section) | Runs only inside a digest task |
| Patch-notes drafts in digest tasks | Built; specific to the example project's release files | Optional `[releases]` config; drop when porting |

## 7. The simple version without the daemon

The core ideas work with one file and a habit.

**`notes.md`** at the vault root (outside `wiki/`, so search doesn't index it):

```markdown
# Working notes

Newest first. Never edit or delete a note; add a new note that corrects it.
Format: - #ID | YYYY-MM-DD | who | text
A note is live unless the Decisions section retires it.

## Standing rules (always read)
- #3 | 2030-05-01 | me | From now on, cite the source line for every date.

## Open questions
- #7 | 2030-05-04 | me | Is there an entry fee for the May workshop? Ask the organizer.

## Notes
- #9 | 2030-05-04 | assistant | Note #6 is wrong: doors open at 18:00, not 18:30.
- #6 | 2030-05-03 | assistant | Doors open at 18:30 (from a phone call).

## Decisions (append-only; the newest line about a note wins)
- 2030-05-10 | #6 documented in wiki/topics/workshop.md#Times | later: #9 corrects the time, which the page says
- 2030-05-10 | #9 documented in wiki/topics/workshop.md#Times | later: none
```

**Rules for the assistant** (add them to the vault's rules file):

1. At the start of a session, read the standing rules, then `grep` (or read) `notes.md` for the topic at hand. Name the notes you relied on.
2. When the person or you settle something not yet in the wiki, append a note. Corrections name the note they correct ("Note #6 is wrong").
3. Notes are evidence, not permission.

**The manual digest** (once the list feels long; the person says "digest my notes"):

1. Pick notes older than a day whose matter is settled.
2. For each, follow every later note that names it. Decide: documented (write the lasting content into the wiki page through `vault-ingest`, then name the page and heading), historical (say why), or keep (when unsure).
3. Show the person the proposed wiki edits and a table of decisions before saving. Better still, have a different assistant check that each named page really says everything the note says.
4. After approval, save the wiki edits, then append one line per decided note to the Decisions section (`documented in <page>#<heading>` or `historical (<why>)`, plus `later:`). Kept notes need no line. The notes themselves stay as written. Append a `## [DATE] lint | note digest` log entry listing the note numbers.
5. Undo: append `#6 restored` to Decisions and a log line. The newest line wins, so the note is live again.

This keeps Echo's three properties: notes are never lost, a note is retired only once its content is somewhere permanent, and a second look happens before retirement.
