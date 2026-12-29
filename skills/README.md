# Echo's skills

These are the seven skills Echo's agents use, as the author runs them, with personal details removed. A skill is a written procedure an agent opens when a request matches its description. [2. Skills](../build/2-skills.md) explains each one, how they hand work to each other, and how to install them for Claude Code, Codex or a chat-only assistant.

| Skill | Job |
| --- | --- |
| [`vault-ingest`](vault-ingest/SKILL.md) | Add new material to the wiki or correct a page, then confirm it is searchable |
| [`librarian`](librarian/SKILL.md) | Health-check the wiki for drift, broken links and gaps; write the working-notes digest |
| [`conversation-distiller`](conversation-distiller/SKILL.md) | Turn a long conversation into decisions, facts and ideas for approval |
| [`idea-sprouter`](idea-sprouter/SKILL.md) | File a loose idea as a well-formed issue, or leave it in the inbox |
| [`reviewer`](reviewer/SKILL.md) | Independently review another agent's change before it merges |
| [`skill-smith`](skill-smith/SKILL.md) | Write or revise a skill so it matches the others |
| [`echo-development`](echo-development/SKILL.md) | Change Echo's own daemon code in an isolated copy, for review |

**Adapt before use.** They refer to the author's own setup in places:

- **Force** is the author's Unity game. The `game/` wiki pages, the `ECHO_*.md` project documents, `force:` document ids, the "(published ...)" changelog markers and player patch notes belong to that project's workflow. Delete them or replace them with your own project's equivalents.
- File paths such as `wiki/`, `raw/`, `CLAUDE.md` and `daemon/` assume the vault layout in [1. Knowledge base](../build/1-knowledge-base.md) and the daemon in [`reference/`](../reference/README.md).
- `summary` and `triggers` in the frontmatter feed a dashboard that is not included. Claude Code reads only `name` and `description`.
