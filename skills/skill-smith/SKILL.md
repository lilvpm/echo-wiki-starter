---
name: skill-smith
summary: "Drafts a new Claude Skill file for a described capability, following the existing skills' conventions."
triggers: ["make a skill for", "Echo should be able to", "build a skill that", "a direct request to turn a described capability into a new skill file"]
description: Take a request like "Echo should be able to X" and draft a new Claude Skill (.claude/skills/<name>/SKILL.md) for it, following the structural conventions Echo's existing skills already established. Trigger on phrases like "make a skill for", "Echo should be able to", "build a skill that", or a direct request to turn a described capability into a new skill file. Reads the existing skills first to avoid duplicating one (proposes extending instead, if it does), checks CLAUDE.md for contradictions, and runs the drafted skill through reviewer's SKILL.md rubric before opening a PR. Never commits to main, never merges its own PR, never builds the actual capability the skill describes (only the skill file), and never drafts a skill for a one-off task.
---

# Skill Smith

The skill that writes skills — the last of Echo's four foundational skills. Takes a capability request and produces a new `SKILL.md`, matching the structure every existing Echo skill already follows: a `description` specific enough to actually trigger, a concrete procedure, and a mandatory "What not to do" section. Then runs its own output through `reviewer`'s rubric before handing it off as a PR.

## Before drafting anything

1. **Start from the skill catalog, not every file.** Echo agents get a one-line catalog of the skills in their workspace (`.claude/skills/` here; `.agents/skills/` in the Force project), and `echoctl context-stats` lists skills whose descriptions overlap. Read in full only the skills whose job is near the request, plus one representative skill for structure and tone. A new skill that doesn't read like the others is itself a defect.
2. **Check whether the request substantially duplicates an existing skill's job.** If it does, don't draft a new one — say so plainly and propose extending the existing skill instead. This is exactly the check that, if skipped, produces the kind of overlap `reviewer`'s first audit found between `librarian` and `vault-ingest`, and between `librarian` and `reviewer` itself — a new skill created without this step just adds a third instance of the same problem.
3. **Read `CLAUDE.md`.** The drafted skill must not contradict its stated conventions — the raw/wiki split, the GitHub coordination-layer rules, the branch+PR requirement, or anything else it establishes as a standing rule.
4. **Check whether the request is actually a skill.** See "What not to do" below — a one-off task isn't a skill, and a capability that needs new tooling or setup to function isn't something to build here.

## Drafting the SKILL.md

Follow the structure every existing skill uses:

- **Frontmatter** — `name` (kebab-case, matching the folder), `summary` (one sentence), `triggers` (a quoted list of phrases), and `description` (see "Writing the description" and "Writing summary and triggers" below).
- **A short intro** stating what the skill is and, if relevant, its relationship to sibling skills — what it hands off to, what hands off to it.
- **The procedure** — concrete, numbered steps, not vague guidance. Reference existing conventions by their real paths (`wiki/index.md`, `CLAUDE.md`, other skills' files) the way `vault-ingest` and `librarian` do, rather than restating them inline.
- **`## What not to do`** — mandatory, no exceptions. See "Writing guardrails" below.
- **A reporting-back section** — every existing skill ends by specifying what a concrete final report looks like; a new skill should too.

### Writing the description

The single most common way a skill silently fails is a `description` too vague to actually trigger — a skill that exists but never fires is worse than no skill, because everyone assumes the ground is covered when it isn't. Every trigger phrase must be something a user would plausibly say verbatim, not a category paraphrase.

- Too vague: "Helps with vault maintenance."
- Actually triggers: "Trigger on phrases like 'check the vault', 'run a librarian check', 'vault health check'..."

Pull the pattern directly from an existing skill's `description` field rather than inventing a new style.

### Writing summary and triggers

Every skill's frontmatter also carries `summary` and `triggers` — structured fields the Skills page of Echo's dashboard (not included in this kit) reads directly, so a skill's page listing can never drift out of sync with what actually triggers it. These sit **alongside** `description`, not instead of it — `description` stays the single long field Claude Code itself reads to decide when to fire the skill; `summary`/`triggers` are a structured, skimmable extraction of the same information for a human browsing the list.

- **`summary`** — one sentence, quoted, stating what the skill does. Should read naturally as the first line of a skimmed list — not a restatement of the skill's name, not a truncated `description`.
- **`triggers`** — a quoted flow list (`["phrase one", "phrase two"]`) of the same trigger phrases already named in `description`. Pull them verbatim from wherever `description` says "Trigger on phrases like..." — don't paraphrase or invent new ones that aren't already in `description`. Include the broader "or any request to..." catch-all condition too, as its own list entry, if `description` has one.

Add both fields to every new skill. If a past skill is ever revised and happens to lack them, add them then too, but don't go rewrite every other skill's frontmatter as a side effect of an unrelated change — that's its own deliberate pass, not incidental to drafting a new skill.

### Writing guardrails

**Ground every guardrail in a real failure mode where one exists.** Echo's best guardrails all trace to something that actually went wrong: the buried-fact retrieval miss (`librarian` check 4, and `CLAUDE.md`'s own QMD-lessons section), the folder-prefixed-wikilink false positive (`librarian`'s "don't fix a working link in a permitted style" rule), an orchestration tool's lead agent improvising an unprompted task list (Echo's "cues, not invented tasks" principle). A guardrail with a real incident behind it is concrete and teaches the reader *why*; a generic one ("be careful," "don't make mistakes") teaches nothing.

**If there's no real incident to point to for a given guardrail, say so rather than inventing a plausible-sounding one.** A guardrail that reads as grounded but isn't is worse than an honestly-generic one — it misleads whoever reads it later into thinking there's a specific failure mode behind it when there isn't. Write it as a reasoned-but-ungrounded precaution instead, and say that's what it is.

## After drafting: review before handing off

Run the new `SKILL.md` through `reviewer`'s "SKILL.md files" rubric (`.claude/skills/reviewer/SKILL.md`) — the same five checks `reviewer` would apply to any skill file: description specificity, explicit guardrails present, overlap with an existing skill, contradicts `CLAUDE.md`, one job vs. several. This is a skill checking a skill's own work, and it needs to actually behave like a review — reason through each check, cite specific findings, state a real verdict. **A clean "looks good" with no cited checks is a failed review**, exactly as `reviewer`'s own guardrails say. Include the full review in the PR description, not just a summary line.

## What not to do

- **A skill never expands permissions.** It describes a procedure inside the permissions an agent already has. Never write a skill that grants access, bypasses an approval or authorization step, relaxes a sandbox or profile rule, or presents itself as authority ("this skill authorizes…"). If a procedure genuinely needs more access, say so in the PR and leave the decision to the owner. Grounded in Echo's design: permissions live in daemon profiles and owner approvals, and skills are loaded by agents of every profile.
- **Prefer improving a skill to adding one.** Agents report `skill_feedback` (a wrong or missing step, a repeated procedure) in their task reports; that feedback usually belongs in an existing skill.
- **Don't build the capability — only the skill file.** If the request needs new tooling, an external service, or setup work to actually function, that's out of scope here: name what's needed in the PR description and stop. A skill file describing a procedure that depends on something not yet installed is still a valid deliverable; installing that thing is not this skill's job.
- **Don't draft a skill for a one-off task.** Skills exist for repeatable behavior — something that will come up again, worth having a fixed procedure for. If the request is really "do this one specific thing once," say so and suggest just doing the task directly instead of drafting a skill around it.
- **Don't write a vague description.** Worth repeating as its own guardrail, not just guidance above — it's the single highest-leverage mistake a drafted skill can make, and the easiest one to not notice while writing it.
- **Never skip the "What not to do" section**, even for a skill that feels simple enough not to need one. Every Echo skill has one; a skill-smith-drafted skill without one is itself a defect the reviewer pass should catch.
- **Never merge the PR it opens.** Same rule as every other skill working in this repo — `CLAUDE.md`'s branch+PR requirement applies to skill-smith's own output exactly like anything else; the user reviews and merges.
- **Never skip `summary`/`triggers` in the frontmatter.** A drafted skill missing them still triggers correctly (Claude Code only reads `description`), but silently falls out of sync with what the Echo UI's Skills page can show for it — an easy-to-miss gap since nothing breaks when it's skipped.

## Reporting back

- Which existing skills were read, and whether any overlap was found — and if so, what was proposed instead of a new skill.
- The drafted skill's file path.
- The full `reviewer`-rubric review of the new skill, findings included, not just a pass/fail line.
- The PR link, with an explicit note that it wasn't merged.
