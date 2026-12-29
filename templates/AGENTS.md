<!-- TEMPLATE: copy to the vault root beside CLAUDE.md. Replace {{...}}, then delete this comment. -->

# {{VAULT_NAME}}: for Codex and other agents

`CLAUDE.md` in this folder is the schema for every agent working here, whichever model or tool is reading. Read it first and follow it exactly: the layers (`raw/`, `wiki/`, the schema), the workflows, the page rules and the approval rules. This file only points there and adds what non-Claude tools don't find on their own.

- **Skills** live in `.claude/skills/<name>/SKILL.md`. When a task names a skill or matches its description, open the file and follow it.
- **Changes:** {{"never commit to `main`; every change goes through a branch (`<type>/<short-description>`) and a pull request. Agents never merge their own pull requests." / "show a preview and save only after the owner says yes."}}
- **The owner's decisions stay the owner's:** {{e.g. merging anything outside `wiki/`, changing CLAUDE.md or skills, anything that spends money or leaves this computer}}. Ask; don't do them yourself.
- {{OPTIONAL: Working notes: read and append to `notes.md` as CLAUDE.md describes.}}
