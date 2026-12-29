---
name: idea-sprouter
summary: "Files distiller-flagged or directly-named ideas as GitHub issues, labeled by kind and area, nested under an existing project when one clearly fits."
triggers: ["file these ideas", "sprout these", "turn these into issues", "a request to convert distiller output or a list of ideas into real GitHub issues", "an approved conversation-distiller report (bucket 4)"]
description: Take items from conversation-distiller's bucket 4 (NEW IDEAS) — or an idea named directly — and file them as GitHub issues. Trigger on phrases like "file these ideas", "sprout these", "turn these into issues", a request to convert distiller output or a list of ideas into real GitHub issues, or automatically once the user approves a conversation-distiller report (its New Ideas bucket hands off here). Counterpart to vault-ingest: conversation-distiller sorts, vault-ingest handles what's knowledge (writes to the vault), idea-sprouter handles what's pending work (writes to the issue tracker). Every filed issue gets a kind label (project/task/idea, reflecting the item's own scope) and an area label (ui/vault/skills/marketing/infra). Checks for an existing open project issue it clearly belongs under and nests it there via GitHub's native sub-issues, asking first when it's not clear-cut. Checks for duplicates before filing, doesn't file vague or unactionable ideas, doesn't start any work, and doesn't editorialize the user's own words into a rewritten summary.
---

# Idea Sprouter

Counterpart to `vault-ingest`. `conversation-distiller` sorts a session or brain-dump into buckets; `vault-ingest` handles buckets 1-3 (decisions, agent decisions, facts — knowledge) by writing to the vault; this skill handles bucket 4 (new ideas — pending work) by filing GitHub issues. Filing is the entire job — no branches, no implementation, not even a small one.

**Two ways in:** invoked directly by the user (the triggers above), or automatically by `conversation-distiller` immediately after the user approves a distillation report — its bucket 4 (New Ideas) hands off here item by item once approved. The procedure and every guardrail below are identical either way: an idea too vague to act on still doesn't get filed, regardless of which path triggered this run.

## Input

Bucket 4 items from an approved `conversation-distiller` report (the common case now that approval triggers this automatically), or an idea the user names directly ("file this as an issue: ...").

## Before filing anything: is it concrete enough?

An idea needs to be concrete enough that a future session could act on it without further clarification.

- **Not filable:** "Echo should be smarter." Nothing to act on.
- **Filable:** "Extract the report generator's chart code into a reusable module Echo can call."

If an idea is too vague to file as stated, don't force it into an issue and don't silently drop it either — say so, and either ask what the concrete ask actually is or leave it out of the filed set with the reason stated in the report.

## Labels — every filed issue gets both

**Kind** — exactly one, reflecting the item's *own* scope, not the fact that it came from bucket 4. Bucket 4 just means "worth doing, off-topic here"; it says nothing about how big the work actually is. Don't default to `idea` out of habit — a bucket-4 item can just as easily be a `task` or a `project` once you look at what it's actually asking for.

- **`project`** — a standalone effort of its own, likely to grow sub-issues (a whole pipeline, a whole feature).
- **`task`** — small and concrete, ready to pick up as-is.
- **`idea`** — worth doing, but not yet scoped enough to be a task — the "not concrete enough yet" end of the filable range (still meets the concreteness bar below; "concrete but not sized/sequenced" is `idea`, "not concrete at all" isn't filed).

**Area** — one or more of `ui`, `vault`, `skills`, `marketing`, `infra`, matching the actual subject matter. Most issues need only one; apply more than one only when the item genuinely spans areas, not by default.

If a kind or area label doesn't exist on the repo yet, create it first (`gh label create <name> --description "..." --color <hex>`) rather than filing unlabeled and fixing it later — same fallback as the original `idea` label always had.

## Parent detection — nest under an existing project when one clearly fits

Before filing, check open issues labeled `project` (`gh issue list --label project --state open`) for one this idea is genuinely a component of — the same "Build the dashboard holds Chat backend" shape of containment, not a topical resemblance.

- **Clearly a sub-component of an existing open project:** file it, then set the relationship via GitHub's native sub-issues (GraphQL `addSubIssue`, parent issue ID → new issue ID) — don't just mention it in prose. State this plainly in the report; this is a fixed, mechanical hand-off, not a judgment call requiring a pre-approval pause, the same way a clear duplicate gets commented on without asking first.
- **Plausible but not obviously containment** (related topic, unclear whether it's genuinely part of that project or just adjacent to it): ask before deciding, rather than guessing either way.
- **Nothing fits:** file top-level. **Never invent a parent that doesn't correspond to a real, already-existing project issue** — a standalone idea stays standalone.

## Check for duplicates first

Before creating a new issue, search existing issues for something substantially similar:

```sh
gh issue list --search "<keywords>" --state all
```

- **Clear duplicate or near-duplicate:** add a comment to that issue instead of opening a new one — reference where the new mention came from (session/date) rather than creating clutter. Note in the report that this happened and why.
- **Related but meaningfully different** (a variant, a narrower scope, a real follow-up): file as a new issue, but reference the related one in the body.
- **Nothing similar:** file fresh.

## What a filed issue contains

- **Title** — specific enough to understand months later with no other context. Name the actual thing, not "improve X."
- **The idea itself, in the user's own words where possible.** Don't rewrite it into a generic summary — preserve the phrasing that carries intent, the same "preserve wording where it matters" principle `conversation-distiller` applies to its own DECISIONS bucket.
- **Source** — which conversation or session it came from, so a trail exists back to the original context (e.g. "surfaced during the [topic] session, [date]," or a direct reference to the distiller report it was pulled from).
- **Constraints or reasoning** given alongside the idea, if any — a scope boundary, why it matters, a stated dependency. Don't invent these if none were given; an issue with no stated constraints just doesn't have that section.
- **One kind label and at least one area label** — see "Labels" above.
- **A "Parent" line** naming the containing project, only if "Parent detection" above found one.

## What not to do

- **Don't file everything.** Vague, unactionable ideas don't become issues — see "Before filing anything" above. A backlog full of "Echo should be smarter"-shaped issues is worse than a smaller list of real ones.
- **Check for duplicates every time**, not just when something looks familiar. Skipping this is how the tracker clutters.
- **Don't start the work.** Filing is the whole job. No branches, no implementation, no PRs. If an idea looks small enough to just do, that's still not this skill's call — file it and let the user decide.
- **Don't editorialize.** If an idea needs interpretation to make sense as a standalone issue, say so explicitly — in the issue body or to the user before filing — rather than guessing at what was meant and writing the guess up as if it were stated outright.
- **Don't file vault content.** Knowledge — decisions, facts, architecture conclusions — goes through `vault-ingest`, not here. If something in the input looks like it belongs in the vault rather than the issue tracker, say so and point at the right skill rather than filing it as an issue or silently dropping it.
- **When unsure whether something is an idea or just musing, ask rather than filing.** A cluttered issue list is worse than a missed idea that gets re-raised later.
- **Don't default the kind label to `idea` just because that's this skill's namesake.** Read what the item actually asks for — a scoped, ready-to-pick-up item is `task`; a whole multi-part effort is `project`. Mislabeling everything `idea` defeats the point of having three kinds.
- **Never invent a parent project that doesn't already exist as a real, open issue.** A plausible-sounding container is worse than no container — see "Parent detection" above.

## Procedure

1. Identify the candidate ideas — bucket 4 items from a distiller report, or ideas named directly.
2. For each: check concreteness. File it, ask for clarification, or leave it out with a stated reason.
3. For each concrete idea: search for duplicates (see above). Comment on an existing issue, or proceed to file new.
4. For each new issue: check for a containing project (see "Parent detection" above).
5. Decide the kind and area label(s) (see "Labels" above), creating any that don't yet exist on the repo.
6. Write the title and body per "What a filed issue contains," apply the labels, and set the parent relationship if one was found.
7. Report back (see "Reporting back" below).

## Reporting back

Always end with a concrete list — issue numbers and links, not just "filed the ideas":

- New issues filed, each with its number/link, a one-line restatement of what it is, its kind/area labels, and its parent if it was nested under one.
- Existing issues commented on instead, each with its number/link and why it was judged a duplicate or near-duplicate.
- Ideas left unfiled, each with the specific reason (too vague, looked like vault content, needed clarification that wasn't available).
- Anywhere a possible parent was plausible but not clear-cut enough to nest automatically — say so and ask, don't silently pick.
