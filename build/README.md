# Build your own Echo

**For the AI doing the setup.** These guides describe each part of Echo as it actually runs for its author, closely enough for you to rebuild it for someone else. The person you are helping may not be technical. Do as much of the work as your permissions allow. Ask them only for the decisions that are theirs (see each guide's *Explain to the person* box). Explain each step in plain words before you take it.

Echo is one person's AI operating system. It has five layers, and each one works without the layers above it:

```text
 Phone / voice ──► MCP endpoint ──► task runner ──► coding agents ──► wiki + skills
 (5, needs 4)       (5)             (4)            (Claude Code,     (1, 2, 3)
                                                    Codex, ...)
```

| Layer | What the person gets | Guide | Needs |
| --- | --- | --- | --- |
| Notebook | A wiki of linked notes that answers with sources | [Setup guide](../SETUP_GUIDE.md), then [1. Knowledge base](1-knowledge-base.md) | A text editor or any assistant |
| Skills | Reusable procedures: file new material, health-check the wiki, review changes, distill conversations | [2. Skills](2-skills.md), files in [`skills/`](../skills/) | An agent that reads skill files (or paste them as instructions) |
| Working memory | Short notes that carry decisions between sessions, retired into the wiki by a reviewed digest | [3. Working notes and digests](3-working-notes-and-digests.md) | By hand at first; automatic with the runner |
| Task runner | Queue a job; a local program launches a coding agent with the right folder, permissions and budget, then records the result | [4. Task runner](4-task-runner.md), code in [`reference/`](../reference/README.md) | A computer that stays on, Python, a coding-agent CLI |
| Phone and voice | Ask questions and start or steer tasks from a phone by talking | [5. Phone, voice and remote tasks](5-phone-voice-and-remote-tasks.md) | The task runner, internet, a chat app that supports custom MCP connectors, a tunnel |
| Minimum phone setup | The smallest working version: a tiny endpoint, a tiny worker, a tunnel and a phone connector, step by step with checks and undo steps | [5a. Minimum phone setup](5a-minimum-phone-setup.md) | Python, one agent CLI, internet, a tunnel |
| Windows | How to run the above on Windows | [6. Windows](6-windows.md) | — |
| Offline and local models | What can run without the internet and what cannot | [7. Offline and local models](7-offline-and-local-models.md) | — |

Templates for the wiki's rules file are in [`templates/`](../templates/).

## Suggested order

1. **Try the demo** in [Start here](../START_HERE.md) so the person sees what a cited answer looks like.
2. **Ask what they want to be able to do.** Map each wish to a layer above. Many people only need the notebook and a few skills. Nobody needs the whole thing on day one.
3. **Build the lowest layer that serves the wish,** test it on fictional material ([Test drive](../TEST_DRIVE.md)), then show the person it working before adding the next layer.
4. **Before anything is reachable from outside the computer** (layer 5), explain the risk in the person's terms and get a clear yes. Anyone with the connector address can start tasks on that computer.

Common wishes and where they lead:

| The person says… | Build |
| --- | --- |
| "I want my notes organized and to ask questions about them." | Notebook + `vault-ingest` and `librarian` skills |
| "I want my AI to remember what we decided last time." | Working notes (by hand, then digests) |
| "I want to give my computer jobs and check on them later." | Task runner, minimum version first |
| "I want to talk to my computer's AI from my phone." | [Minimum phone setup](5a-minimum-phone-setup.md) first; the full task runner and phone guide later if they want more |
| "Nothing may leave my computer." | Notebook + skills with a local model; read the offline guide first. Phone voice through a cloud chat app is not offline |

## Rules for you, the setup AI

- **Adapt, don't copy blindly.** The reference code was written for one Mac and one person's projects. Port what fits; drop what doesn't. Say what you changed and why.
- **Check current documentation** for any third-party tool before relying on what these guides say about it (see [Research guide](../RESEARCH_GUIDE.md)). Product settings and interfaces change.
- **Keep secrets out of files you share,** chats and screenshots: tokens, connector addresses, tunnel hostnames, passwords.
- **Prove each step works** with a check the person can see, and say plainly when something was not tested.
- **Keep an undo path** for every change: what was installed, where, and how to remove it.
