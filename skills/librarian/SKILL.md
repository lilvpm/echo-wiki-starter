---
name: librarian
summary: "Runs a maintenance/health check on the vault, catching structural drift and consistency issues."
triggers: ["check the vault", "run a librarian check", "run the librarian", "vault health check", "audit the vault", "any request for a periodic/recurring maintenance pass over the second brain"]
description: Run a maintenance/health check on Echo's second-brain vault (`wiki/` and `raw/`) — catches structural drift and consistency issues that have actually broken vault accuracy or retrieval before, not hypothetical ones. Trigger on phrases like "check the vault", "run a librarian check", "run the librarian", "vault health check", "audit the vault", or any request for a periodic/recurring maintenance pass over the second brain. This is the implementation of the "Lint" workflow CLAUDE.md describes. Read-mostly: proposes fixes for judgment calls, hands off clear-cut mechanical issues to vault-ingest for a direct fix, always works on a branch + PR per this repo's coordination conventions, never commits to main.
---

# Librarian

Recurring maintenance check for the second-brain vault. This is the implementation of the "Lint (periodic health check)" workflow described in `CLAUDE.md`. Read `CLAUDE.md` and `wiki/index.md` at the start of a run if they aren't already in context — the checks below assume familiarity with the raw/wiki split, `index.md`/`log.md` conventions, and wikilink syntax documented there.

**Currently manual-trigger only.** There is deliberately no scheduled GitHub Action for this yet — run it a few times by hand first (locally or via `@claude` on an issue) and refine the checks before wiring up a schedule.

**Division of labor:** librarian decides *what* needs fixing. `vault-ingest` (`.claude/skills/vault-ingest/SKILL.md`) owns *how* a fix actually gets made — see "What not to do" below.

## The checks

Each of these is grounded in something that actually happened, not a hypothetical failure mode. Run all six every time.

1. **`index.md` ↔ `wiki/` file parity.** Every `.md` file under each category folder listed in `CLAUDE.md` has a corresponding entry in `wiki/index.md` under the right category, with a one-line summary. Every entry in `index.md` points to a file that actually exists. (This check exists because it caught a real gap once: a raw source that had been ingested per `log.md` but never made it into the Sources list — see check 3.)

2. **Wikilinks resolve.** Every `[[wikilink]]` across every wiki page resolves to a real page name. Folder-prefixed links (`[[product/echo-overview]]`) and relative links (`../product/echo-overview`) are both fine as long as they resolve — `CLAUDE.md`'s convention says a folder prefix is *unneeded* (filenames are unique vault-wide), not *forbidden*. See "What not to flag" below before treating a folder-prefixed link as a defect.

3. **`raw/` ingestion ↔ Sources list parity.** Every `raw/` file that a `## [DATE] ingest | ...` entry in `wiki/log.md` says was added should appear in `wiki/index.md`'s "Sources (raw/)" section. Cross-reference `log.md`'s ingest history against the current Sources list — a file can get ingested, synthesized into wiki pages, and logged, and still be missed in the Sources list update. This is a real, specific version of check 1's general principle, called out separately because it's the exact gap that motivated this skill.

4. **Buried facts.** A specific, checkable claim stated inside a paragraph whose *dominant* topic is something else. This under-ranks in QMD retrieval even though the fact is technically present in the page — it made a real question unanswerable in an earlier retrieval validation pass (a video's evaluated video-editing tools were originally buried inside a paragraph about async-approval patterns, and didn't surface in top-5 results for "what tools were evaluated for video editing" until pulled into their own labeled bullet). This check requires reading, not grepping: for each page, ask whether there's a specific fact, tool name, decision, or number that a targeted query about *just that fact* would plausibly miss because it's folded into a paragraph about something else. If you find one, propose (don't silently apply) pulling it into its own clearly-labeled sentence or bullet.

5. **Contradictions.** A page states something that a *later* decision documented elsewhere in the vault has superseded, without the earlier page reflecting that. Cross-reference pages describing current state or open questions (`product/open-decisions.md`, `wiki/inbox.md`, recent `log.md` entries) against older pages that might still assert the pre-decision state. Explicit supersession notes (like `CLAUDE.md`'s "echo-spec.md is superseded" convention) are the pattern to look for elsewhere — a page superseded in practice but not marked as such is a finding.

6. **Agent knowledge upkeep.** Run `echoctl context-stats` (read-only; unavailable in a sandboxed run, where the task text carries the same figures) and act on what it reports:
   - **Standing rules still only in notes**: propose their permanent home. A rule for every agent belongs in `daemon/echo_daemon/context.py` (PRINCIPLES), a rule for one project in that workspace's `rules` in `daemon/config/echo.toml`, a procedure in a skill, knowledge in the wiki. The first two are code changes: describe them, don't make them in a wiki PR.
   - **Digest backlog growing or digests refused**: find out why (the report names the reason).
   - **Skill overlaps**: propose merging or sharpening the two skills' jobs (skill-smith's rules apply).
   - **Growth flags** (a prompt section whose median grew ≥25% and ≥2,000 characters): find what grew and why. Explained growth is fine; unexplained growth gets a consolidation proposal. Never respond with a hard size cap.

## Note digest (when the task asks for one)

Echo queues this when enough working notes are settled. The task names a file with the notes and what Echo's records show became of the work, and the digest file to write. One PR holds both the wiki changes and the digest; Echo retires notes only after that PR is merged. The six checks above are not part of a digest task.

1. Read all the notes in the file first and group them by subject. Later notes often correct earlier ones, and most of those are outside this batch: `later` lists every one that names the note and the closest others, and `grep -i` on `echo-notes.md` (its path is in your prompt) finds others. Read those in full before writing that something holds.
2. For each group, open the page (or Force doc, read-only) that should hold it. Where lasting content is missing, add it through `vault-ingest`, citing the note numbers. Document outcomes and decisions, not conversation.
3. **Interpretive `wiki/game/` pages change only through the sequence in `CLAUDE.md`**: `conversation-distiller` on the `ECHO_*.md` sources (its unattended exception: the full report goes in the PR description), `reviewer`, then `vault-ingest`. If that is more than this batch needs, leave those notes as `keep` and name them in your report. A Force doc that already says it counts as a home without any wiki change.
4. Keep status honest: proposed, approved, implemented locally, merged and released are different. The evidence lines say what is recorded; "(published ...)" in the Force changelog and the served build in the task text decide what players have.
5. Write the digest as a draft: `{"version": 1, "notes": [...]}` with the `id` of each note in the batch, a `decision` and, unless it is `keep`, `later`. Don't copy note texts.
   - `documented` with `doc` ("wiki/reference/x.md#Heading", or "force:CodexAssistance/X.md"): that document says everything in the note that still holds (the decision, its limits, values, exceptions and follow-ups) and, where later notes changed it, what holds now. Check by reading it. A summary of the rule is not enough.
   - `historical` with `reason`: a finished status, test result or used authorization that nobody needs to act on.
   - `keep`: still current but not documented, proposed, undecided, marked STILL OPEN, or you aren't sure. This is the safe default and costs nothing.
   - `later`, one line: every later note listed for this note, as `#ID`, and what it changes ("#712 lowers the cost to 2, which the page says; #715 is about something else"), or `none`. Add others you found. The reviewer sees only this file, not the notes, so this line is the evidence. Echo refuses a note when a later one names it and isn't accounted for here.
   **A note that later notes corrected:** document what holds now, correction included, then mark the old note `documented` there. Only notes in this batch get a decision. A correcting note outside it is named in `later` and stays live until its own turn. If the correction is proposed, disputed or open, keep the old note too.
   A standing owner rule stays `keep` until `main` already has it where prompts carry it: PRINCIPLES in `daemon/echo_daemon/context.py`, or, for a rule about one workspace only, that workspace's `rules` in `daemon/config/echo.toml`. Echo refuses any other place, and `historical`. Never edit those files or a skill in a digest PR (Echo publishes only `wiki/` from it and would refuse the whole PR): propose the change in your report.
   Pinned notes need particular care: retire one only when its rule or decision is fully documented.
6. **Nothing secret or private to a person may enter the file.** It is committed, and bundled with the dashboard. A note with credentials, tokens, links that grant access or personal details is `keep`: only its number is written. The same goes for what you write in `later`, `doc` and `reason`.
7. Run the command in the task. It quotes the retired notes exactly, lists kept notes by number only, keeps anything that looks like a credential, and checks the file. It also names batch notes without a decision and later notes you didn't account for: read those and add them. Unrelated ones can share a reason ("#715, #720: other subjects"). Fix what it reports, then log the run in `wiki/log.md`.
8. If the release state lists unreleased entries or an unrecorded build, put a patch-notes draft in your report: concise player copy, grouped, from changes that shipped in that build only. The owner posts it.
9. Report counts per decision, notes kept because they couldn't be published, and anything the owner should decide.

## What not to do

These guardrails matter as much as the checks above — a librarian pass that "fixes" things it shouldn't causes more damage than one that misses something.

- **Propose fixes for judgment calls; don't silently restructure the vault.** Checks 4 and 5 require judgment — write them up in the report as proposed changes, don't apply them.
- **Decide WHAT needs fixing; let `vault-ingest` decide HOW.** For a mechanical, unambiguous finding (a genuinely broken wikilink, a missing index entry for a page that obviously belongs in one category, a missing Sources-list entry `log.md` confirms was ingested, a page whose status has been superseded elsewhere), don't fix it with a separate procedure of librarian's own — hand it off to `vault-ingest`'s Path B (`.claude/skills/vault-ingest/SKILL.md`) to make the actual edit. That keeps the fix going through `vault-ingest`'s correction mechanism (simple fix vs. superseded claim, rewrite-don't-append, the old claim and the new one recorded explicitly in its `log.md` `correct` entry) instead of a second, independently-maintained version of the same procedure. If you're not sure whether something is a clear-cut fix or a judgment call, treat it as a judgment call.
- **Don't "fix" style variations `CLAUDE.md` permits and that resolve correctly.** The canonical example: several pages use folder-prefixed or relative wikilinks for cross-category references while same-category links stay bare. `CLAUDE.md` doesn't forbid this, and the links resolve — leaving them alone was the right call in the first librarian run. A working link in a non-forbidden style is not a defect. Don't normalize it.
- **Never force-push, and never overwrite content without reading it first.** Standard discipline, worth stating explicitly here: read the current state of a file (and, if working on a branch, the full branch — not just the latest commit's diff) before editing it. Never use `git push --force` or any destructive git operation as part of this check.
- **Always work on a branch, always open a PR, never commit to main.** Per `CLAUDE.md`'s GitHub coordination-layer conventions — this applies to librarian fixes exactly like any other change.
- **Log every run**, whether or not anything was fixed. A clean pass is itself useful information (confirms the vault is healthy as of that date) and should not go unrecorded.

## Procedure

1. Read `CLAUDE.md` and `wiki/index.md` if not already in context.
2. Run all six checks above.
3. For each finding, classify per the guardrails above:
   - **Judgment call** (checks 4/5, usually): write it up as a proposed change in the report. Don't apply it.
   - **Mechanical/unambiguous**: hand it off to `vault-ingest`'s Path B to make the actual edit — don't fix it directly here. `vault-ingest` makes its own `log.md` `correct` entry as part of that procedure; librarian doesn't duplicate it.
4. Append a dated entry to `wiki/log.md`: `## [YYYY-MM-DD] lint | <short description>`, following the existing entry format — state what was checked, what was handed off to `vault-ingest` (and why), and what (if anything) is flagged as a proposal rather than acted on. Do this even on a fully clean pass, and even when every fix that happened was made by `vault-ingest` rather than librarian itself.
5. If running locally: report back directly to the user (see "Reporting back" below).
6. If running via the `@claude` GitHub Actions integration: commit the fixes `vault-ingest` made (via the hand-off above) plus librarian's own `log.md` entry on a new branch, and open a PR describing what was checked, found, and fixed. Never commit to main.

## Reporting back

- Which of the six checks found something, and what.
- Which findings were handed off to `vault-ingest` for a direct fix vs. proposed for review, and why each was categorized that way.
- The `wiki/log.md` entries — librarian's own lint entry, plus (when applicable) `vault-ingest`'s `correct` entry for anything it fixed.
- If nothing was found: say so plainly — a clean pass is a valid, useful outcome, not a non-event.
