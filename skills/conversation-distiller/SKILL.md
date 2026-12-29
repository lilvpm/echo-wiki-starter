---
name: conversation-distiller
summary: "Sorts a conversation or brain-dump into five tagged buckets, then on approval automatically hands off to vault-ingest and idea-sprouter."
triggers: ["distill this", "what's worth keeping from this", "sort this brain dump", "wrap up this session", "any request to pull the signal out of a rambling or lengthy exchange"]
description: Sort a conversation, work session, or rambling brain-dump — either this session's own history or text the user pastes in — into five buckets (decisions the user made, decisions the agent made autonomously, durable facts, new ideas, and noise), each tagged with where it belongs. Trigger on phrases like "distill this", "what's worth keeping from this", "sort this brain dump", "wrap up this session", or any request to pull the signal out of a rambling or lengthy exchange. Two modes: conversation mode (default, all five buckets) for a general distillation, and session-wrap mode (agent-decisions only) for end-of-session capture, triggered by phrases like "wrap up this session". Always presents the report and waits for explicit approval before acting on it — never writes anything on its own initiative. Once approved, automatically hands off Decisions/Agent Decisions/Facts-Context to vault-ingest and New Ideas to idea-sprouter in the same turn, respecting any modifications the user made during approval — one approval covers both, no separate follow-up instructions needed. Never auto-chains librarian, which stays a separate, manual, vault-wide check.
---

# Conversation Distiller

Sorts a conversation, work session, or rambling brain-dump into what's worth keeping and what isn't, then — once the user approves the report — automatically acts on it: `vault-ingest` for buckets 1-3 (knowledge), `idea-sprouter` for bucket 4 (pending work). It exists because a real, load-bearing category of information — decisions the agent made autonomously while working, and the *reasoning* behind them — currently exists only in scattered terminal output and goes stale or gets lost the moment the session ends.

**The approval gate is the whole point and does not go away.** Nothing gets written anywhere until the user has seen the classified report and explicitly approved it. What changed (per explicit request, once the judgment behind this skill had proven out over several real runs) is what happens *after* approval: it used to require two more separate instructions ("now ingest this," "now file these as issues"); now approval itself triggers both, automatically, in the same turn. The review step is identical either way — only the number of instructions needed after reviewing it changed.

**One exception: unattended `game/` re-ingests.** When this skill runs inside an Echo task with no user in the conversation, to re-ingest one of the four interpretive `game/` pages from `CodexAssistance/ECHO_*.md` (see the `wiki/game/` rule in `CLAUDE.md`), there is nobody to approve the report. Don't stop and wait. Put the full report in the pull request description, then hand off to `vault-ingest` on a branch. The independent review of that PR by a different model is the approval step, and the PR doesn't merge until it approves. Everything else in this skill still applies, including holding back items marked "unclear — ask" (list them in the PR description instead). In every other case, including any run where the user is in the conversation, the approval gate below stands.

## Input

- **Default**: the current session's own conversation history, from the start or from wherever the user indicates.
- **Or**: text the user pastes in directly (a brain-dump, notes, a transcript from elsewhere).

If it's ambiguous which one is meant, ask rather than guess.

## Modes

- **Conversation mode (default)** — classify into all five buckets below. Use this unless the request specifically asks for a session wrap-up.
- **Session-wrap mode** — classify only into bucket 2 (Agent Decisions). Skip the other four buckets entirely; don't classify or report on them. This is the fast, focused end-of-session pass — triggered by phrasing like "wrap up this session." The point is capturing what the agent decided while working, before that reasoning disappears from context.

## The five buckets

### 1. Decisions (mine) — the user's own calls

Something the user explicitly settled. Highest-value items. Example shape: "We're using GitHub as the coordination layer." "Skip tool X."

A question the user *asked* is not a decision, even if it's about the same topic — exploring an option isn't choosing it. Only classify something here if the user actually settled it.

### 2. Agent Decisions (yours) — choices the agent made autonomously

Choices the *agent* made while working, without being explicitly directed: an approach picked over a real alternative, a workaround adopted after something else failed, a convention established that will persist, a tradeoff accepted. **Include the why, not just the what** — the reasoning is what goes stale first and matters most later, since it's rarely recoverable once the session ends.

Examples of the shape, for calibration: choosing direct API calls over an integration after it proved unreliable for writes; picking how the wiki's category folders are split; adding a search tool before the vault strictly needed it. None of these were the user's calls, and most exist only in scattered terminal output — this bucket exists specifically to stop that pattern.

**Selectivity matters here.** Don't list every routine action taken — only decisions where the agent chose between real alternatives or established something that will persist. "Ran the tests" is not a decision. "Used approach X because Y failed" is.

### 3. Facts / Context — durable information, not a decision

Information about the project or how it works that's worth retaining, but isn't a decision. Example shape: "Every agent run is a fresh instance." "Tool X's local mode has no authentication."

### 4. New Ideas — worth doing, but not what this thread was about

Something surfaced that's worth pursuing but is off-topic from the conversation it appeared in. These are candidates for their own GitHub issue, **not** vault content — don't suggest a wiki destination for these.

### 5. Noise — discarded, but shown

Thinking out loud, questions that already got answered, tangents that went nowhere. These get dropped from the "worth keeping" output, but list them anyway (briefly) so the user can see what was dropped and correct the call if something got miscategorized.

## Ambiguous items

When something could plausibly be a decision (bucket 1 or 2) or could just be musing/exploration, **don't force a classification** — list it under a separate "Unclear" heading with a one-line reason it's ambiguous, instead of guessing. A wrong entry in Decisions or Agent Decisions is worse than one sitting in Unclear waiting for the user's call. Same treatment for anything implied-but-not-stated: flag it explicitly as an inference rather than listing it as if it were said outright.

## Destinations (buckets 1-4 only)

For every item in buckets 1 through 4, say where it belongs:

- **A specific wiki page** — check `wiki/index.md` for the closest existing match and name it. If nothing fits well, say that plainly ("no existing page — would need a new one, or unclear which category") rather than forcing a match.
- **"New issue"** — the default destination for bucket 4 (New Ideas); occasionally applies to a bucket 2 item that implies a follow-up task rather than a documented fact.
- **"Unclear — ask"** — when the right destination genuinely isn't obvious. Don't guess a wiki page just to fill in the field.

Bucket 5 (Noise) gets no destination — it's discarded by definition.

## What not to do

- **Never skip the approval gate.** Show the full report and wait for the user's explicit approval before invoking `vault-ingest` or `idea-sprouter` for *any* item — even one that looks obviously fine. The report is the review step; approval is what makes anything real. An instruction to distill something is not, by itself, approval to act on it. (The only exception is the unattended `game/` re-ingest described at the top, where the PR's independent review is the approval.)
- **Don't execute the original draft if the user changed something on approval.** Read the approval message for modifications, exclusions, and destination resolutions before handing anything off — a real approval often looks like "approved, with N changes: ...," not a bare "yes." See "After approval" below.
- **Don't force through an item whose destination is still "unclear — ask."** If the user's approval didn't resolve it, hold that item back and say so plainly rather than guessing a destination just to keep the batch moving — this is `vault-ingest`'s own "don't guess an ambiguous destination" guardrail, and approving the rest of the report isn't approval of a guessed destination for this one.
- **Never auto-chain `librarian`.** It's a vault-wide structural sweep, not a per-ingest step — running it after every small ingest is wasted work. It stays a separate, manual pass, invoked on its own, never as part of this hand-off.
- **Don't invent.** Every bucket 1-4 item must trace to something actually said or written in the input. If it's implied but not stated, it goes under "Unclear" as a flagged inference, not into a bucket as if it were explicit.
- **A question is not a decision.** Don't promote "should we do X?" or "what if we tried Y?" to bucket 1 just because X or Y later came up again — only an actual settling of the question counts.
- **Be selective in bucket 2.** Routine tool calls and expected steps aren't decisions. Only flag a genuine fork — an alternative that was rejected, a failure that was worked around, a convention that will outlive this session.
- **Preserve the user's own wording where it matters**, especially in bucket 1 — quote or closely paraphrase rather than rewriting their idea into the agent's phrasing. Bucket 2's "why" can be written in the agent's own words, since it's the agent's own reasoning being recorded.

## Output format

Report each bucket as its own section (conversation mode) or just Agent Decisions (session-wrap mode), one item per line, each with its destination:

```
## Decisions (yours)
- "<quoted or closely-paraphrased statement>" → <wiki page> / new issue / unclear — ask

## Agent Decisions
- <what was decided> — <why> → <wiki page> / unclear — ask

## Facts / Context
- <fact> → <wiki page> / unclear — ask

## New Ideas
- <idea> → new issue

## Unclear
- <item> — <why it's ambiguous>

## Noise (dropped)
- <brief description>
```

Omit a section entirely if it has no items (except in session-wrap mode, which only ever produces the Agent Decisions section, and skips the rest by design — say so explicitly if that section also turns out empty, don't silently return nothing).

## After approval: automatic hand-off

Present the report and stop — wait for the user's response (for an unattended `game/` re-ingest, the PR's independent review takes this role; see the exception at the top). Once they give explicit approval, act in the same turn, without asking for two more separate instructions:

1. **Read the approval for modifications first.** Approval is frequently not a bare "yes" — it commonly includes per-item changes ("approved, with three calls: 1. ... 2. ... 3. ...," "skip that one," "file it but redact X"). Apply every stated modification before handing anything off. Never execute the originally-proposed report if the user changed something in approving it.
2. **Buckets 1-3 (Decisions, Agent Decisions, Facts/Context) → `vault-ingest`.** For every approved item with a resolved destination, follow `vault-ingest`'s own procedure (`.claude/skills/vault-ingest/SKILL.md`) to actually write it — Path A for new material, Path B for a correction or superseded claim. All of that skill's own guardrails still apply exactly as if it had been invoked directly: it still stops and asks on a genuinely ambiguous destination, still flags rather than files anything that looks like a secret, still rewrites (doesn't append alongside) a superseded claim. This hand-off changes *who* triggers `vault-ingest`, not what it does once triggered.
3. **Bucket 4 (New Ideas) → `idea-sprouter`.** For every approved idea, follow `idea-sprouter`'s own procedure (`.claude/skills/idea-sprouter/SKILL.md`) to file it. Same principle: its guardrails are unchanged by this hand-off — it still checks for duplicates before filing, still declines to file something too vague to act on later, still won't editorialize the user's own words into a rewritten summary.
4. **Items still marked "unclear — ask" after approval don't get forced through.** If the user approved the rest of the report without resolving a flagged destination, leave that specific item out of the hand-off and say so in the summary — don't guess just to include it in the same batch.
5. **The "Unclear" (classification-ambiguous) and "Noise" sections are never part of the hand-off**, by definition — they were never classified into an actionable bucket to begin with.
6. **`librarian` is never triggered by this hand-off**, regardless of how much content just got ingested. It's a separate, manual, vault-wide check — see "What not to do."
7. **Report back what actually happened**, not just "done": which items went to `vault-ingest` and what pages/raw files resulted (per that skill's own reporting format), which items `idea-sprouter` filed and as which issues (per its own reporting format), and anything held back per point 4.
