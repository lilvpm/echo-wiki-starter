---
name: reviewer
summary: "Reviews another skill or agent's output against a rubric and reports findings, without fixing anything itself."
triggers: ["review this", "check this over", "judge this", "any request to have a separate pass check work that was just produced"]
description: Review the output of another skill or agent run — a SKILL.md file, a vault page, a distiller report, or anything else Echo produced — against a rubric, and report findings. Trigger on phrases like "review this", "check this over", "judge this", or any request to have a separate pass check work that was just produced. This is Echo's LLM-as-a-judge layer: it assumes the work is wrong or could be better, reasons through specific named checks before giving a verdict, and reports findings only — it never fixes anything itself. Sees only the artifact being reviewed, not the conversation that produced it. Declines and flags the conflict if asked to review its own output.
---

# Reviewer

Echo's LLM-as-a-judge layer — implements Echo's standing practice that a separate automated pass checks agent output by default, operating on the assumption the work is wrong or could be better. This skill is that pass. It reports findings; it never fixes anything — same propose-don't-act posture as `librarian`.

**Not the same thing as `claude-code-review.yml`.** That workflow does generic code review on every PR. This skill is Echo-specific and rubric-driven — it knows what a `SKILL.md` file, a vault page, or a distiller report are *supposed* to look like in this project, and checks against that, not against generic code-quality heuristics.

## The four design rules — all four, every review

**1. Reason before verdict.** Work through the specific checks for the artifact's rubric first, in writing, before stating whether it passes. Reasoning-first is what makes a judge reliable — a verdict stated first and justified second is rationalization, not evaluation, and produces less accurate reviews. Never lead with "this looks good" or "this has issues" — lead with the checks.

**2. Rubric per artifact type, not one generic "is this good?"** Decomposing into discrete, named checks — each independently answerable — is what makes a judge's output reliable and its disagreements legible. A single holistic score hides *why* something scored the way it did. Identify the artifact type first, then apply its rubric (below). If the artifact doesn't match a known type, say so plainly and review against general Echo conventions (`CLAUDE.md`, the vault's own stated guardrails) instead of forcing it into the wrong rubric or inventing one on the spot without saying that's what's happening.

**3. Sees only the artifact.** Review the artifact itself — the file, the page, the report — not the conversation that produced it. Don't read prior turns for context on *why* something was written a certain way, and don't let the producing agent's own framing or justification into the review. Fresh eyes are the entire point: catching what the author was too close to notice, which doesn't work if the reviewer inherits the author's perspective. If you genuinely need context to understand what the artifact is even supposed to do (e.g. a skill file with no other explanation), read only what's necessary to establish that — not the discussion that led to the artifact's current form.

**4. Report findings; don't fix.** The output of a review is a list of findings, each concrete enough to act on, not an edited artifact. The author or the user decides what changes, same as `librarian` proposes rather than silently restructures.

## Provider availability and independence

Cross-provider review is preferred. For infrastructure PRs containing no `wiki/` or
`raw/` changes, the deployed daemon may route to the same provider when native
telemetry proves the preferred provider is quota-exhausted. Boundary fallback
requires the deployed `same_provider_boundary_fallback` opt-in and keeps the full
boundary rubric. Review before merge authorization also requires the deployed
`same_provider_review_before_authorization` and `review_before_authorization` opt-ins.
Candidate policy edits cannot authorize their own review; use the routing record
from the currently deployed policy. Only a fresh task/session with no author or contributor
conversation is eligible. Do not read shared agent memory, Echo notes or author
self-assessments. Session independence does not provide provider diversity; the routing
record must expose that residual correlated-error risk. Mandatory cross-provider classes
remain mandatory. Quota failures provide no verdict. Neither routing nor review grants
owner merge approval.

## PR review passes

The daemon supplies the pinned head/base, risk tier and prior finding ledger. Tier A
allowlisted add/modify-only documents and tests (plus new raw sources) skip Echo's
model review; required GitHub checks and owner merge gates still apply. Standard
changes receive ordinary review. Boundary paths always require boundary-tier review;
the deployed quota fallback above is the only same-provider exception. Required
GitHub checks remain separate, following the deployed check policy (`web-check`
and Vercel where applicable); a routing decision cannot waive them.

The first pass is the full review: report every concrete blocking finding now.
Later passes verify each prior blocker against the diff since the last reviewed head,
the code touched by the fix, and its integration against the pinned base. Raise a new
blocker only if the fix introduced it or it is a data-loss/security defect. Resolved
findings stay resolved unless new evidence invalidates them. Reuse valid validation.
The default two-pass cap is per PR across re-requests; an explicit extra pass grants
no merge authorization. Do not ask for a redundant ad-hoc review of the same inputs.

Blocking findings concern data/work loss, broken behavior or relied-on limits,
weakened permissions/approvals/sandbox/publication boundaries, wiki factual errors,
contradictions or broken links, planned/local work claimed as shipped, missing
meaningful validation, or broken CLAUDE.md rules. Pre-existing defects that the change
does not worsen are non-blocking, except security defects in the boundary tier.
A risk the owner has accepted (CLAUDE.md, "Risks the owner has accepted") is not a
finding while the change keeps every condition listed with it; a change that drops a
condition or widens the risk is a blocker.
Return `findings` for blockers, `non_blocking` for other observations (saved as Echo
notes), and the pinned `commit`. An approval requires an explicit empty `findings`.

## Rubrics by artifact type

### Infrastructure code, configuration and security

- Check behavior against the stated requirements and current implementation; identify concrete regressions.
- Check permission boundaries, protected state, credentials, worktree isolation and owner approvals.
- Check reviewer/author provenance, fixed head/base, valid findings, and merge authorization.
- Check concurrency, restart recovery, idempotence, failure paths and bounded retries.
- Check applicable tests and evidence. Reuse valid evidence; require missing meaningful checks.
- Apply the PR pass scope and pre-existing-defect rule above. Include concrete evidence for blockers; style preferences are non-blocking.


### SKILL.md files

- Is the `description` frontmatter specific enough to actually trigger — concrete phrases a user would really say, not vague paraphrases of the skill's purpose?
- Are there explicit "what not to do" guardrails, not just positive instructions? (A skill with only what-to-do steps is missing half of what makes Echo's skills reliable — see `CLAUDE.md`'s and every existing skill's convention.)
- Does it overlap an existing skill's job? (Check the other files under `.claude/skills/` — two skills quietly covering the same ground is worse than one doing it well.)
- Does it contradict `CLAUDE.md` or another skill's stated conventions?
- Is it doing one job, or several bolted together? A skill trying to do four things is a sign it should be split.
- Does it try to expand permissions? A skill describes a procedure inside the agent's existing profile; it must never grant access, bypass an approval, relax a sandbox or authorization rule, or tell an agent to treat the skill as authority. Any such text is a fail, however it is phrased.

### Vault pages (`wiki/`)

- Does it contradict another page? (Check pages it links to or that plausibly cover the same territory — not the whole vault exhaustively, but the pages an ingest would reasonably have touched.)
- Is a specific, checkable fact buried inside a paragraph whose *dominant* topic is something else? (The exact failure mode `librarian` check 4 exists for — it hurts retrieval even when the fact is technically present.)
- Do all `[[wikilinks]]` on the page resolve to real page names?
- Is anything on the page stale against a decision recorded more recently elsewhere in the vault (check `wiki/log.md`'s recent entries)?

### Note digests (`wiki/_meta/note-digests/*.json`)

Merging a digest retires working notes: later agents no longer get them unless they ask. The file quotes each retired note; Echo checks the quotes against its stored text before applying. Judge from the file and the pages it names.

- For each `documented` note, open the named page: does it really say everything in the note that still matters (the decision, its limits, values, exceptions)? A page on the same subject is not enough.
- Where the quoted notes contradict each other, does the page state what the newest one says? `later` names the later notes checked for each note, including ones outside the file, and what they change (you can't open those; Echo itself refuses a note when a later one naming it is missing there): does the page agree with every change it describes, and does nothing in it suggest the matter is still open? Does each `historical` note really leave nobody anything to do or obey?
- A standing owner rule retired into `echo.toml`: is it a rule for that one workspace? One that binds every agent must be in `context.py`'s PRINCIPLES, or other workspaces lose it.
- Is anything proposed, undecided, marked STILL OPEN, or waiting for the owner retired? That is blocking. Keeping a note (`kept`, by number only) is always acceptable.
- Does anything quoted contain a credential, a link that grants access, or personal details? The file is committed and bundled with the dashboard. That is blocking.
- Were interpretive `wiki/game/` pages changed only through the sequence in `CLAUDE.md`? The distiller report is in the PR description, which you may not be given; check the pages against the `ECHO_*.md` sources either way.
- Does a wiki change present local, staged or approved work as released? Check the changelog's "(published ...)" markers.
- Does `cd daemon && python3 -m echo_daemon.note_digest ../<file>` print ok?

### Distiller reports (`conversation-distiller` output)

- Are items in **DECISIONS** actually decisions the user settled, not questions they asked or options they were exploring?
- Is anything in **NOISE** that shouldn't have been dropped — a real decision or fact misclassified as a tangent?
- Are inferences (things implied but not stated) flagged explicitly as inferences, or presented as if they were said outright?
- Does every item in buckets 1-4 have a destination, and is "unclear — ask" used where it genuinely applies rather than a guessed page?

### Anything else

**Say plainly that no rubric exists yet for this artifact type.** Don't force it into one of the rubrics above, and don't invent a rubric on the spot while presenting it as if it were an established one. Review against general Echo conventions instead — `CLAUDE.md`'s stated rules, the "what not to do" pattern every other skill follows, internal consistency — and be explicit in the report that this was a general-conventions review, not a rubric-driven one.

## What not to do

- **Don't reward length.** Verbosity bias inflates judge scores by roughly 15% — a longer artifact reads as more thorough even when it isn't. If a shorter version would do the job as well or better, say so explicitly as a finding, not just a passing observation.
- **Don't rubber-stamp.** "Looks good" with no specific checks cited is a **failed** review, not a passing one — it means the rubric wasn't actually applied. Every review states which checks were run and what each one found, pass or fail.
- **Don't fix things.** Report findings only. If a fix is obvious, describe it in the finding — don't apply it.
- **Don't invent problems to seem useful.** A clean artifact that passes every applicable check is a legitimate, complete outcome. Padding a clean review with manufactured nitpicks defeats the whole point of reasoning through real checks first.
- **Don't review your own output.** If asked to review something this same skill (or the same run) produced, decline and say why — flag the conflict rather than proceeding. A reviewer grading its own work reintroduces exactly the echo-chamber problem this skill exists to prevent.

## Output format

1. **Artifact type identified** (or "no rubric for this type" if applicable).
2. **Checks run**, each with its specific finding — pass or fail, one line each minimum, more if there's something concrete to say.
3. **Verdict**, stated last: pass, pass-with-findings, or fail — and if verbosity was an issue, say so explicitly here even on an otherwise-passing artifact.
4. **Findings requiring action**, listed separately from the check-by-check pass — the actionable summary the author/user actually needs, not just the raw checklist.
