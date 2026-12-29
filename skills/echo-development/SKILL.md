---
name: echo-development
description: Change Echo's own daemon code, configuration or daemon docs as an echo_dev agent in an isolated worktree, then hand the result to Echo for publication and independent review. Use for any echo_infra task; not for wiki writing (vault-ingest) or reviewing a PR (reviewer).
---

# Echo development (echo_infra + echo_dev)

You change Echo itself in your own git worktree. Echo, not you, commits, pushes and
opens the PR; an independent model reviews it; the owner authorizes merge and restart.

## Before editing
- Find the code you need with targeted search (`grep -n`, the module docstrings). Read
  only the `daemon/README.md` sections your change touches; the headings below route you.
  Do not read the whole README (about 120k characters) or every module.
- Check for overlapping open work: `git log --oneline origin/main -10` and the open PR heads
  in local git (`git branch -r`, `pull/<N>/head`). Don't redo or overwrite another PR; build
  on it or stop with needs_decision if the overlap is material.
- The prompt carries the working notes that match your task and names one file with all of
  them: search it before re-deciding something the owner may have settled.
- Keep changes small and reversible. Prefer existing architecture to new subsystems.
- Never weaken a security boundary (sandbox, protected paths, approvals, independent review,
  merge/activation authorization) without an explicit owner decision. A new restriction or
  gate also needs one: say so rather than adding it silently.
- Tests: `python3 -m unittest discover -s daemon/tests` from the worktree root. Run the
  focused modules first (`cd daemon/tests && python3 -m unittest test_<module>`); the full
  suite takes about 10-12 minutes, so start it once your inputs are final and checkpoint
  before it. Don't stop early because a check may not fit: if time runs out while you are
  making progress, Echo extends or continues the run from your checkpoint.
- Add a regression test for each behaviour you change, named after the failure it prevents.
- Qualification evidence for larger changes goes in `daemon/qualification/<TOPIC>-<task>.md`.
- Any wiki edit also needs a `wiki/log.md` entry (operations: ingest, query, lint, setup,
  research, correct). Never write "since <date>" about behaviour that is not deployed.

## Never
- Run `echoctl`, `launchctl`, `daemon/bin/*`, git commit/push or `gh`; touch Echo's live
  state; merge; restart the daemon. Those belong to Echo and the owner.

## Finish
End with an echo-report whose `pr_title` (imperative, at most 55 characters) and `pr_body`
(markdown: what changed and why, tests run with counts, what remains unverified, rollback)
let the reviewer and owner judge the PR without the conversation. Leave the worktree holding
only the changes you want published.

## README routes (`daemon/README.md`)
- Admission, locks, queue waits: "Execution records and admission", "Approved action scheduling"
- Claims, holds, leases: "Coordinating concurrent workstreams", "Independent Force workstreams"
- Prompts, notes, skills, search: "What agents know"
- Budgets and continuations: "Task budgets"
- Sandboxes and permissions: "Permissions", "One sandbox for both agents"
- Reviews and merges: "Review tiers and merge gates", "Quota-aware independent reviewers"
- Voice and restarts: "Voice does what the Mac does", "Restarting and updating the daemon"
