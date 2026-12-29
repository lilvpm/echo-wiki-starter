# Echo Wiki Starter

Turn a small pile of notes into a handbook you can question, correct and carry to a different assistant. Each answer should let you open the exact passage it came from. When a plan changes, the assistant can find the other pages that need a second look.

That wiki is the heart of **Echo**, one person's AI operating system. Around it Echo has skills (reusable procedures such as a librarian that health-checks the wiki), working notes that carry decisions between sessions, a local task runner that launches coding agents, and a phone connection for asking questions and starting tasks by voice. This kit explains all of it, with the real code as reference, so **your AI can set up as much of Echo as you want, or walk you through it step by step.** You don't need to be technical. Start small; each part works without the ones after it.

**Try it without sharing a single personal note.** The fictional Lantern Club has moved rooms. Can an assistant find the new room without forgetting when the doors open?

## First five minutes

1. Open [Start here](START_HERE.md). Give an assistant the starter files as read-only reference, or paste the prompt and the short demo in [Setup](SETUP_GUIDE.md#try-it-in-chat).
2. Say **“Show me the club demo in chat. Make no changes.”** To follow the answer yourself, open the [fictional club index](example/wiki/index.md) and follow the links from Arrival to the source cards.
3. Ask **“Where should I go, when do the doors open, and is there a fee?”** Open its sources. The right answer includes one thing the assistant cannot know.
4. If the demo helps, say **“Help me set up my own folder.”** Keep that folder separate from this starter. You can stop after any question.

## How setup adapts to you

Your coding agent starts from [Echo's architecture](ARCHITECTURE.md#echo-baseline). After learning what you need, it uses permitted public browsing to check current improvements to Andrej Karpathy's LLM Wiki approach. It shows which ideas have credible, independent support, what fits your goals and what it would leave out. Your private material stays out of searches. If you prefer to stay offline, you can use the baseline and revisit the comparison later.

## Choose a path

| I want to… | Open |
| --- | --- |
| Have an assistant guide me | [Master prompt](START_HERE.md) |
| Pick what happens automatically | [Short interview](INTERVIEW.md) |
| Set up on my device or switch assistants | [Setup guide](SETUP_GUIDE.md) |
| See an update ripple through the wiki | [Test drive and checks](TEST_DRIVE.md) |
| Understand the design or add a task runner | [Architecture](ARCHITECTURE.md) |
| See how the agent checks current options or investigates a gap | [Research guide](RESEARCH_GUIDE.md) |
| Build more of Echo: skills, working notes, a task runner, phone and voice, Windows, offline | [Build guides](build/README.md) |
| Read the real code behind Echo's task runner and phone endpoint | [Reference implementation](reference/README.md) |

## What's in the kit

| Folder | Contents |
| --- | --- |
| Top level | The beginner guides above, ending in a private notebook you can question |
| [`example/`](example/wiki/index.md), [`later/`](later/) | Four fictional source cards and a finished example wiki for practice |
| [`build/`](build/README.md) | Guides to each part of Echo, written so another AI can rebuild it |
| [`skills/`](skills/) | Echo's seven skills, ready to adapt |
| [`templates/`](templates/) | A rules file for your own wiki and a pointer file for other coding agents |
| [`reference/`](reference/README.md) | A snapshot of Echo's task-runner and phone-endpoint code (Python, written for macOS) |

Nothing here installs itself or runs on its own. The beginner exercise works by hand. The reference code is for reading and adapting, and it was written for one person's Mac. Using your own assistant may involve fees or sending text to a provider. Start with only the fictional cards if you're unsure.

**What is left out:** the author's own wiki content, accounts, addresses and secrets. Echo's real wiki is private; only its structure and rules are described here.

Keep the starter reusable. Personal sources, answers, access choices, logs and backups belong in a separate private workspace. Before any public release of the kit, require independent privacy and security review of the exact proposed release and explicit approval from whoever owns that copy.

## License

MIT. See [`LICENSE`](LICENSE). You may copy, change and share everything here, including the code and skills, as long as the license notice stays with it. It comes with no warranty.
