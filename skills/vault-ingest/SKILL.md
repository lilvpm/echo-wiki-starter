---
name: vault-ingest
summary: "Adds new material to the vault or corrects something already in it, through a reviewed PR that Echo re-indexes on merge."
triggers: ["add this to the vault", "add this to the second brain", "update the second brain with this", "ingest this", "a request to fix/correct/update something already in wiki/", "an approved conversation-distiller report (buckets 1-3)"]
description: Add new material to Echo's second-brain vault (`wiki/`) or correct something already in it, and confirm it will become searchable (Echo re-indexes the approved wiki after merge). Trigger on phrases like "add this to the vault", "add this to the second brain", "update the second brain with this", "ingest this", a request to fix/correct/update something already in wiki/, or automatically once the user approves a conversation-distiller report (its Decisions/Agent Decisions/Facts-Context buckets hand off here). Handles two distinct paths — new raw source material vs. a direct wiki-page correction — and always ends by confirming the search path.
---

# Vault Ingest

Repeatable procedure for adding to or correcting the second-brain vault, so the exact steps don't need to be re-derived (or remembered) every time. Full vault conventions live in the vault's `CLAUDE.md` — this skill is the procedural wrapper around them, not a replacement. Read `CLAUDE.md` and `wiki/index.md` at the start of a run if they aren't already in context.

**Two ways in:** invoked directly by the user (the triggers above), or automatically by `conversation-distiller` (`.claude/skills/conversation-distiller/SKILL.md`) immediately after the user approves a distillation report (or, for an unattended `game/` re-ingest in an Echo task, after the distiller puts its report in the PR description; the PR's independent review is then the approval) — its buckets 1-3 (Decisions, Agent Decisions, Facts/Context) hand off here item by item once approved. The procedure and every guardrail below are identical either way: an ambiguous destination still gets a stop-and-ask, not a guess, regardless of which path triggered this run.

There are two paths. Figure out which one applies before doing anything:

- **Path A — New material**: the user is giving you genuinely new source content (a link, a doc, a paste, a decision that was just made, findings from something just done) that isn't already reflected in the vault.
- **Path B — Correction**: something already in `wiki/` is wrong, outdated, or poorly organized (e.g. a fact buried in the wrong page, a stale claim, a broken link), and the user wants it fixed directly. No new `raw/` material involved.

If it's ambiguous which path applies, ask rather than guess — same standing rule as the rest of this vault (see `CLAUDE.md`'s "not covered here" guidance). Before doing anything under either path, check "What not to do" below — the secrets guardrail in particular applies before the first write.

## Path A — New material

1. **Save the raw material as a new file in `raw/`.** Never edit an existing `raw/` file — new material is always a new addition, per Karpathy's pattern (`raw/` is immutable). Pick a clear, descriptive filename consistent with the existing ones in `raw/` (kebab-case or matching the source's natural name).
2. **Read the new material fully**, then read `wiki/index.md` to identify which existing category/page(s) it's relevant to.
3. **Synthesize, don't append.** Decide, with real judgment:
   - Does this extend an existing atomic wiki page? Edit that page — integrate the new information into the prose, update any claims it supersedes, don't just tack raw text onto the end.
   - Does it not fit any existing page? Create a new atomic page in the right category folder (`game/`, `reference/`, `product/`, `marketing-research/`, or `tooling-research/`; check `wiki/index.md` for the current list), following the existing conventions: kebab-case filename, YAML frontmatter (`tags`, `created`, `sources`), one concept per page, `[[wikilinks]]` to related pages.
   - Does it not fit any existing *category* either? Flag this to the user rather than inventing a fourth category silently — same standing instruction as the original vault build.
   - Genuinely unsure which of two-or-more *existing* pages it belongs on, or whether it should extend a page vs. become a new one? See "What not to do" below rather than picking.
   - A single piece of new material can touch multiple pages (e.g. it might update a synthesis/cross-cutting page *and* get its own atomic page). Update all of them.
4. **Update `wiki/index.md`** if a new page was created — add it under the right category with a one-line summary, matching the existing entries' style.
5. **Append a dated entry to `wiki/log.md`**: `## [YYYY-MM-DD] ingest | <short description>`, followed by a sentence or two on what was added and which pages were touched. Match the existing log entries' format.
6. **Re-index** (see "Re-indexing" below).
7. **Report back** (see "Reporting back" below).

## Path B — Correction

1. **Identify the specific wiki page(s)** that need fixing. If unclear which page, check `wiki/index.md` first. Still unclear? See "What not to do" below rather than guessing.
2. **Decide which kind of correction this is** — the two need different handling:
   - **Simple fix** — a typo, a broken link, a misattribution, a small factual error. Fix it in place; nothing more to think about.
   - **Superseded claim** — the page describes a state or verdict that has since changed (e.g. a page still reading "next up, not yet hands-on tested" when that evaluation actually happened and concluded). See "What not to do" below for the rewrite-don't-append rule this requires.
3. **Make the edit directly** in the existing page(s) — fix the content, don't route it through `raw/` (there's no new source material here).
4. **Append a dated entry to `wiki/log.md`**: `## [YYYY-MM-DD] correct | <short description>`.
   - Simple fix: describe what was wrong and what changed, as usual.
   - Superseded claim: **explicitly record the supersession** — state what the old claim was and what replaced it. Once the page is rewritten it no longer shows the old claim, so this log entry is what keeps that history visible — the same principle behind striking through resolved items in `open-questions.md` rather than deleting them, applied here since an in-page strikethrough doesn't fit naturally into prose pages the way it does a list.
5. **Re-index** (see "Re-indexing" below).
6. **Report back** (see "Reporting back" below).

## What not to do

- **Never write secrets into the vault — flag them instead.** Before writing anything to `raw/` or editing `wiki/`, scan the incoming material for credentials, tokens, API keys, or file paths that likely contain them. If you find one: never write it into `raw/`, `wiki/`, or `log.md` — usually it's fine to note that an unresolved secrets-hygiene item exists and roughly where, without reproducing the credential value itself. Surface it as a hygiene item in the report instead (see "Reporting back" below) — say what was found in general terms and where, so the user can act on it directly; don't silently drop it either. Don't let it block the rest of the ingest — continue synthesizing or correcting anything else in the same material that isn't secret-bearing. Concrete example this exists for: a third-party app secret pasted into a plaintext file, surfaced during the first `conversation-distiller` run.

- **Don't guess an ambiguous destination — stop and ask.** This covers more than Path A's "doesn't fit any existing category" case — it also covers being unsure between two or more *existing* pages, or between extending an existing page vs. creating a new one within a category that clearly does fit. If a real "could go on page A, could go on page B, might warrant its own page" situation comes up, say so and ask, rather than picking a structure the user would have to unwind later. This is the same standing instruction that shaped how the vault's category structure was decided in the first place — stopping to ask, not assuming.

- **Don't append a superseded claim alongside the old one — rewrite it.** (Path B only.) When a page describes a state or verdict that has since changed, rewrite the stale assertion directly rather than appending the new information next to the old. A page asserting both the old and new state is worse than a page that's merely stale: it reads as unresolved rather than wrong.

## Re-indexing (both paths, always)

Don't re-index by hand. Echo searches the **approved** wiki: the daemon keeps its own checkout of
`origin/main` (the `echo-wiki` QMD collection points there), refreshes it every 2 minutes and
re-indexes after a merge, with health checks and retries (`daemon/README.md`, "What agents know").
Your change becomes searchable once its PR merges.

- A manual `qmd update`/`qmd embed` indexes that mirror, not your branch, and can race the daemon's
  own indexing. (Older versions of this skill said to run them from the vault's root folder; that
  stopped being right when the mirror was introduced.)
- To confirm, after merge: `echoctl wiki-refresh` forces the refresh, and `echoctl wiki <query>`
  (or the `search_echo` tool) should return the page. If search reports itself degraded, say so in
  the report rather than retrying the index yourself.

## Reporting back

Always end with a short, concrete summary — this is how the user sanity-checks the change, the same way the initial vault build was validated:

- Which `raw/` file was added (Path A only).
- Which `wiki/` page(s) were created vs. edited, one line each on what changed — and for a Path B supersession, name the old claim and the new one explicitly, not just "updated."
- Whether `index.md` was updated.
- The `log.md` entry that was added.
- Any secrets-hygiene item flagged and not filed (see "What not to do" above) — what was found in general terms, where, and that it was deliberately left out of the vault.
- Whether the change is merged and searchable yet (or that it becomes searchable once its PR merges), and any degraded search health Echo reported.

Don't just say "added it" — name the actual pages, the way the original vault build's completion report did.
