# Echo Wiki Starter

Turn a small pile of notes into a handbook you can question, correct and carry to a different assistant. Each answer should let you open the exact passage it came from. When a plan changes, the assistant can find the other pages that need a second look.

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

This is a documentation kit. It contains plain Markdown, including four fictional source cards and a finished example wiki showing its state after the first two cards. It installs nothing and includes no assistant, account, search service, microphone connection or scheduler. You can do the exercise by hand. Using your own assistant may involve fees or sending text to a provider. Start with only the fictional cards if you're unsure.

Keep the starter reusable. Personal sources, answers, access choices, logs and backups belong in a separate private workspace. Before any public release of the kit, require independent privacy and security review of the exact proposed release and explicit approval from whoever owns that copy.
