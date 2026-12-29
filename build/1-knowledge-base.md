# 1. Knowledge base (the vault)

**For the AI doing the setup.** This guide describes how Echo's wiki ("the vault") is laid out and maintained, so you can build the same thing for someone else. It extends the beginner layout in [Setup guide → Create the private workspace](../SETUP_GUIDE.md#create-the-private-workspace) and keeps the trust rules in [Architecture](../ARCHITECTURE.md). Nothing here contradicts those. Echo is the larger, automated version of the same idea.

Everything in sections 1–7 works by hand, with any assistant that can read and write files. Sections 8–9 describe parts that need Git, GitHub or the task runner ([guide 4](4-task-runner.md)).

> **Explain to the person**
>
> "Your notes will live in one folder on your computer. Inside it, one folder holds the originals you give me and is never changed. A second folder holds the pages I write from them, linked together like a small Wikipedia. One rules file tells any AI how to keep it tidy. Every answer I give will point to the page it came from."
>
> Decisions that are theirs:
>
> 1. **Where the folder lives** and whether it syncs anywhere (cloud sync means a copy leaves the computer).
> 2. **The first three to five categories** (for example "work", "health", "projects"). These can change later.
> 3. **Version history:** none, Git on this computer, or Git plus a private GitHub repository. GitHub is what makes reviewed changes and automatic merging possible.
> 4. **Who approves changes:** they approve each one, a second AI reviews and a person merges, or a second AI reviews and changes merge automatically (Echo's choice for wiki-only changes).
> 5. **Search:** start with the index only (the default), or add local hybrid search (QMD) later. QMD downloads local models of a few hundred MB and needs Node.js.
> 6. **Link style:** `[[wikilinks]]` (best in Obsidian) or ordinary relative Markdown links (work on GitHub and everywhere).

## 1. From the beginner notebook to Echo's vault

A person can start with the beginner layout and rename or grow into Echo's later. The parts map one to one:

| Beginner kit (`notebook/`) | Echo vault | Notes on the difference |
| --- | --- | --- |
| `rules.md` | `CLAUDE.md` (the schema) + a short `AGENTS.md` pointer | Same job. Echo's is longer because it also holds PR and review policy. Template: [`templates/VAULT_RULES.md`](../templates/VAULT_RULES.md). |
| `sources/` | `raw/` | Immutable originals in both. |
| `wiki/topics/` | `wiki/<category>/` | Echo groups pages into category folders. A category may have subfolders. |
| `wiki/index.md` | `wiki/index.md` | Echo adds a "Sources (raw/)" section listing every raw file. |
| `wiki/changes.md` | `wiki/log.md` | Echo's log has a fixed, grep-able heading format (section 4). |
| `inbox/` (handoff folder) | `wiki/inbox.md` (one running note) | Different things. Echo's inbox is a list of small flagged ideas, not a drop folder. |
| Claim IDs (`W1`, `W2`) and status words | Frontmatter `sources:` + inline citations; status words in prose | Echo does **not** use per-claim IDs. The kit's claim IDs are a stricter teaching convention. Keeping them is a valid choice; say which one you chose in the rules file. |

## 2. Layout

```text
my-vault/                  one folder; a Git repo if the person chose version history
  CLAUDE.md                the schema: layers, page rules, workflows, review policy
  AGENTS.md                5-15 lines pointing Codex-family tools at CLAUDE.md
  raw/                     immutable source documents
  wiki/
    index.md               catalog: one line per page, by category
    log.md                 append-only record of every operation
    inbox.md               small flagged ideas, not yet ingested
    <category>/<page>.md   atomic, linked pages
    _meta/note-digests/    only with the task runner (guide 3)
  .claude/skills/          skills (guide 2)
  qmd-bench-fixture.json   optional search benchmark (section 7)
```

Echo's own vault has five category folders: what the product is, the example project (the game Force), deep technical reference, marketing research and tooling research. Each category is defined in the schema with one paragraph saying what belongs there and what doesn't. Copy the *pattern*, not the categories.

## 3. `raw/` vs `wiki/`

| | `raw/` | `wiki/` |
| --- | --- | --- |
| What | Originals: pasted text, exports, research, a decision written down | Pages synthesized from raw material, by the agent |
| Who edits | Nobody, ever. New material is a **new file** | The agent owns it entirely |
| Organized by | Source (kebab-case, descriptive filenames) | Concept: one page per idea, merging many sources |
| Searched | No; opened when a citation points there | Yes (index first, then optional search) |

Rules the Echo schema states:

- **Never edit a raw file.** If an original is outdated, add a new raw file. When a whole raw document is superseded, say so in the schema (Echo marks its original seed spec "superseded: historical source material") rather than editing it.
- **Synthesize, don't copy.** A wiki page that is just a copy of one raw file is a defect. Pages are organized by concept; Echo's tooling-research pages each merge several sources plus hands-on results.
- **A single ingest can touch several pages**, for example its own new page and a cross-cutting summary page.

## 4. The three special files

### `wiki/index.md`

Read first on every question. It tells the agent which pages to open, so nothing reads the whole vault.

```markdown
# Index

## <Category name>

<One sentence: what belongs in this category.>

- [[<category>/<page-name>]] — <one-line summary of what the page answers>

## Sources (raw/)

- `raw/<file>.md` — <what it is, date obtained>
```

Update it whenever a page is added, renamed or removed. Link to a section with `[[index#Heading|display text]]`.

### `wiki/log.md`

Append-only. Every operation gets one entry:

```markdown
## [YYYY-MM-DD] <operation> | <short description>

<One or two sentences: what was added or changed, which pages were touched.>
```

| Operation | Used for |
| --- | --- |
| `setup` | Creating the vault or changing its structure |
| `ingest` | New raw material synthesized into pages |
| `query` | A good answer filed back into the wiki |
| `lint` | A health check, **logged even when clean** |
| `research` | A research pass (see [Research guide](../RESEARCH_GUIDE.md)) |
| `correct` | A direct fix to existing pages, no new raw material |

A `correct` entry for a superseded claim must state the old claim and what replaced it. Once the page is rewritten, the log is the only place that history stays visible. Quick view of recent activity: `grep "^## \[" wiki/log.md | tail -5`.

### `wiki/inbox.md`

```markdown
# Inbox

Format: `- [DATE] <short note>`

- [YYYY-MM-DD] <small idea flagged in conversation>
```

When a real decision or new idea comes up mid-conversation, the agent asks whether it should go in the wiki. Small, low-stakes flags may go straight into the inbox without confirmation. Anything that changes wiki content goes through ingest, with confirmation. Review the inbox now and then and promote entries through `raw/` → `wiki/`.

## 5. Page conventions

- **Filenames:** kebab-case, descriptive, no numbering (`trip-planning.md`, not `01-trip.md`). Filenames are unique across the whole vault, so a bare `[[page-name]]` resolves from anywhere.
- **Frontmatter on every page:**

  ```yaml
  ---
  tags: [<category>, <topic>]
  created: YYYY-MM-DD
  sources: [raw/<file>.md, https://<public-url>]
  ---
  ```

- **One concept per page.** Link liberally; links are what make it a wiki.
- **Wikilinks:** `[[page-name]]`, no `.md`, folder prefix optional. Folder-prefixed (`[[product/overview]]`) and relative links are fine if they resolve. The librarian skill is told not to "fix" a working link in a permitted style. GitHub does not render wikilinks as links; if the person reads the vault on GitHub, choose relative Markdown links instead and say so in the rules.
- **Distinct facts get their own sentence or bullet.** A fact folded into a paragraph about something else under-ranks in search (section 7).
- **Honest status.** Keep proposed, decided, built locally, merged and released distinct. Mark an inference as one. If the vault does not cover a question, the agent says so instead of answering from adjacent material.
- **Rewrite, don't append, a superseded claim.** A page asserting both the old and new state reads as unresolved. Record the old claim in the log's `correct` entry.

## 6. Workflows

These are the four workflows the schema defines. The skills in [guide 2](2-skills.md) automate them; the manual procedure below is what they follow.

**Ingest** (skill: `vault-ingest`)

1. Is this new material (Path A) or a correction to existing pages (Path B)? If unclear, ask.
2. Scan for secrets first. Credentials, tokens and paths that likely hold them are never written to `raw/`, `wiki/` or the log. Report them as a hygiene item instead.
3. Path A: save the material as a new `raw/` file; read it; update or create the relevant pages; update `index.md`; append an `ingest` log entry.
4. Path B: fix the page in place. A simple fix stays simple. A superseded claim is rewritten and the `correct` log entry names old and new.
5. If the destination page or category is ambiguous, stop and ask. Never invent a new category silently.
6. Report which raw file, which pages (created vs edited), whether the index changed, and the log line.

**Query**

1. Read `wiki/index.md`. Don't grep the whole vault blindly.
2. If search is installed, use it for questions that don't map onto a category.
3. Read the pages, answer, cite the page (and its `sources:` when provenance matters).
4. If the answer is a useful new synthesis, offer to file it back as a page and append a `query` log entry.
5. If the vault doesn't cover it, say so explicitly.

**Flag** — small ideas to `inbox.md`; real content changes through ingest with confirmation.

**Lint** (skill: `librarian`) — index/file parity, wikilinks resolve, raw ingests appear in the Sources list, buried facts, contradictions. Echo runs it **manually only**; the schema says there is no scheduled run yet, by design, until the checks are refined. Log every run.

## 7. Search with QMD, and what Echo learned about retrieval

[QMD](https://github.com/tobi/qmd) is a local search tool for Markdown: keyword search (BM25), vector search with local embedding models, and a hybrid mode with re-ranking. No API key; models run on the computer. Check its README for current install steps and Windows support before promising either (see [guide 6](6-windows.md)). The Echo author's daemon was qualified against QMD **2.8.3** with the `embeddinggemma-300M` embedding model (`reference/daemon/echo_daemon/qmd_verify.mjs` refuses other versions until re-qualified).

**When to add it.** Karpathy's LLM Wiki note says an index alone is usually enough at small to moderate scale. Echo added QMD at roughly 27 pages, deliberately ahead of need. For a new person: start index-only; add QMD when paraphrased questions start missing (see [Setup guide → When to add more](../SETUP_GUIDE.md#when-to-add-more)).

Commands Echo's schema documents (collection name is the person's choice):

```sh
qmd search  "<query>" -c <collection>   # keyword only (BM25)
qmd vsearch "<query>" -c <collection>   # vector only
qmd query   "<query>" -c <collection>   # hybrid + re-ranking; the default
qmd update && qmd embed                 # re-index after a batch of edits
qmd cleanup                             # occasionally: drop orphaned chunks
```

**Index `wiki/` only, not `raw/`,** and exclude the three meta pages. The collection config lives outside the repo (QMD's `index.yml`, under `~/.config/qmd/` on macOS/Linux), so the schema must repeat it for anyone rebuilding the index on another machine:

```yaml
collections:
  <collection>:
    path: <absolute path to the vault>/wiki
    pattern: "**/*.md"
    ignore:
      - log.md
      - index.md
      - inbox.md
```

### Lessons, each from a real failure

1. **Exclude meta pages from semantic search.** `log.md`, `index.md` and `inbox.md` each summarize many topics, so each partially matches almost any query. At 36 pages, `log.md` was the #1 hit, ahead of the real answer, on 5 of 10 benchmark questions and `index.md` on 3 more. Four fixes were compared on the same fixture; excluding all three files won: **top-1 accuracy 0.20 → 0.50, MRR 0.55 → 0.73, top-3 0.80 → 1.00**, top-5 1.00 throughout. Shortening or reorganizing log entries only diluted the effect; excluding the files removed it. The index is read directly; the log is grepped.
2. **Distinct facts in their own bullets.** A specific fact inside a paragraph whose main topic is something else missed the top 5 for a direct question about it until it was moved into its own labeled bullet. The librarian's "buried facts" check exists for this.
3. **Re-measure; don't assume.** An early informal check ("log.md over-ranks mildly") went stale as the vault grew and was never re-checked. Re-run the benchmark after any change to what is indexed.
4. **Benchmark fixture.** Keep a reusable JSON file at the repo root and run `qmd bench <file>`. Echo's has 10 questions across all categories, typed `exact`, `semantic` or `topical`. In the version Echo used, `qmd bench`'s summary metrics disagreed with its own `top_files` ordering; trust `top_files` (verify on your version). Shape, with fictional content:

   ```json
   {
     "description": "Retrieval benchmark: 10 questions across all categories",
     "version": 1,
     "collection": "<collection>",
     "queries": [
       {"id": "club-1", "query": "Which room is the May workshop in?",
        "type": "exact", "description": "room correction",
        "expected_files": ["topics/workshop.md"], "expected_in_top_k": 1}
     ]
   }
   ```

   Also keep one question the vault cannot answer and check by hand that the agent says so.
5. **Keyword search ANDs every term** in the QMD version Echo uses, so a long request can match nothing. Echo's prompt builder retries with the request's distinctive words (`context.py`, `_keyword_fallback`).
6. **Hybrid is slow uncached** (about 20–25 s on the author's machine). Echo bounds it with a 30 s timeout, falls back to keyword search, caches identical queries for 10 minutes and never blocks a task on search. Voice search uses keyword search only.

## 8. The approved wiki mirror (needs Git + the task runner)

**Problem it solves.** The person's vault folder may be checked out on a work-in-progress branch. If agents searched it, they would read unapproved drafts. So Echo never reads the working folder.

**How the reference daemon does it** (`reference/daemon/echo_daemon/wiki_mirror.py`):

- Keeps its own **detached Git worktree of `origin/main`** at `[wiki].mirror` in `config/echo.toml` (under the daemon's state folder). Every `refresh_seconds` (120) it fetches and moves the mirror if `main` moved. Anything edited inside the mirror is discarded on the next refresh.
- If the fetch fails (offline), it keeps the last fetched approved revision.
- It also fetches every PR head into `refs/pull/<N>/head`, so sandboxed agents without network can read a PR's code with local Git.
- After each move it re-indexes (`qmd_health.reindex`). `echoctl wiki-refresh` forces a refresh.

**Index generations** (`qmd_health.py`). A new index never replaces the last good one until verified:

1. Hash every wiki file (excluding the three meta pages); refuse symlinks.
2. Copy the wiki into a fresh candidate folder; re-hash to make sure nothing changed during the copy.
3. Run `qmd update` and `qmd embed` against the candidate's own index file and config (`INDEX_PATH`, `QMD_CONFIG_DIR`).
4. Verify vector coverage independently (`qmd_verify.mjs`), then re-check that the wiki and the QMD identity (version, model, config hashes) are unchanged.
5. Only then mark it `healthy` in `health.json` and serve it. A failure records `degraded` with the error and retries with backoff (up to an hour). A healthy generation is re-audited hourly.

`qmd_verify.mjs` hard-codes QMD 2.8.3, one embedding model and the exact ignore list `index.md, log.md, inbox.md`. Porting to another version means re-qualifying it, not just bumping the number.

**What agents are told** (`context.py`, `wiki_hits` and `search_health_section`): up to `top_k` (5) wiki hits as paths with titles and scores; if search was degraded or unavailable, a "Wiki search health" section telling the agent to read the index directly. Agents get paths, not pasted page text.

**Simpler version without the daemon.** Keep a second clone of the repo that only ever sits on `main`, `git pull` it after each merge, and point the search collection at it. Or, with no GitHub, just index the vault folder and only edit it on `main`.

`knowledge.py` holds the skill catalog and the `echoctl context-stats` report; those are covered in guides [2](2-skills.md) and [3](3-working-notes-and-digests.md).

## 9. GitHub pull requests as the approval gate

Echo's vault is a private GitHub repository. Three roles:

- **Issues = task queue.** Work is proposed as an issue first (the `idea-sprouter` skill files them).
- **Pull requests = approval gate.** Nothing is committed to `main` directly, by anyone, including agents. Branch names are `<type>/<short-description>` with type `feat`, `fix`, `chore`, `docs` or `research`. Commit messages: imperative summary ≤72 characters, blank line, one or two sentences of why.
- **Actions = scheduled or triggered agent work.** Workflows that run an agent on an event or schedule live in `.github/workflows/`. Echo has the Claude GitHub App installed so `@claude` on an issue or PR can do work on a branch.

Who approves, in Echo:

| Change | Review | Merge |
| --- | --- | --- |
| Only `wiki/` pages and **new** `raw/` files | Independent AI review by the *other* provider (Claude ↔ Codex) using the `reviewer` skill, in a fresh session; the author fixes on the same branch; default two review passes | The daemon merges the reviewed head commit automatically (`automerge.py`); the person is told afterwards in the briefing |
| Append-only log/inbox/changelog edits, new raw files | Skip model review ("tier A") | Still through PR and checks |
| The schema, skills, daemon, dashboard | Independent review | Only with the person's explicit OK |

Agents never merge their own PRs. The daemon merges only the pinned, reviewed commit after required checks.

**Without the daemon,** pick one of these and write it into the rules file:

1. The person reviews and merges every PR.
2. The person asks a *different* assistant (fresh session, `reviewer` skill, sees only the diff) to review, then merges.
3. No GitHub: the agent shows a preview, the person says yes, the agent saves and appends the log entry. Keep a dated copy for undo.

## 10. Setup checklist (for you, the setup AI)

1. Run the [demo](../START_HERE.md) first if the person hasn't.
2. Create the folder outside this starter kit. If Git was chosen, `git init`; if GitHub, create a **private** repository (the person does any sign-in themselves).
3. Write `CLAUDE.md` from [`templates/VAULT_RULES.md`](../templates/VAULT_RULES.md), filling only the choices the person made. Add [`templates/AGENTS.md`](../templates/AGENTS.md).
4. Create `wiki/index.md`, `wiki/log.md`, `wiki/inbox.md` with their headings, and a `setup` log entry.
5. Install the skills the person wants ([guide 2](2-skills.md)).
6. Ingest one real item, or the fictional cards, with a preview. Follow a citation back to `raw/`.
7. Run the [test drive](../TEST_DRIVE.md) checks, including one question the vault can't answer.
8. Optional, later: QMD with the meta-page exclusion, plus a 10-question benchmark built from the person's real questions.
9. Optional, with [guide 4](4-task-runner.md): the approved mirror and automatic merge.
10. Tell the person how to undo: which files you created, and the last good commit or dated copy.

| Part | By hand | Needs Git/GitHub | Needs the task runner |
| --- | --- | --- | --- |
| raw/wiki split, index, log, inbox, page rules | Yes | No | No |
| Ingest, query, lint workflows | Yes (skills help) | No | No |
| QMD search + benchmark | Yes | No | No |
| PR approval gate | No | Yes | No |
| Automatic independent review and merge | No | Yes | Yes |
| Approved mirror and verified index generations | No | Yes | Yes |
