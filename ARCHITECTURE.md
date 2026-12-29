# How the wiki stays trustworthy

A reader should be able to ask two questions of any important sentence. **Where did it come from? What else would change if it were wrong?**

Start with the parts of Echo that make an answer traceable. The table describes the reusable design in Echo's implementation and a small way to reproduce each part. The rest of this guide gives a portable procedure. This kit contains documentation and examples. It installs no services.

## Echo baseline

| Function | How Echo works | Where a beginner can start |
| --- | --- | --- |
| Knowledge | Echo keeps source records separate from linked Markdown pages. Written rules guide ingestion, questions and maintenance. A topic index points to pages and an append-only log records changes. | Use a sources folder, a topic folder, rules, an index and a change record. |
| Context | Working notes travel separately from the approved wiki. Echo selects the notes relevant to each task, retains originals and tracks earlier versions. Settled notes are retired into the wiki through a reviewed digest. Agents receive a catalog of procedures to open as needed. | Keep a small list of open questions outside accepted pages. Bring only the relevant items into a session. |
| Reading | Echo maintains a separate copy of approved wiki content. It checks the coverage and revision of a new search index before using it. Hybrid search combines keyword and meaning-based retrieval. If a query fails, Echo can fall back to keywords and report the limitation. | Keep drafts separate. Start with the index and direct page reads. Check the cited passage even if a search tool returns a match. |
| Writing and review | Writers work in isolated copies. The coordinator checks the changed files and routes review according to the scope. For reviewed changes, it tracks the version under review. The approved copy refreshes after acceptance. | Show the proposed change beside its sources. Keep the last complete copy until the update passes its checks. |
| Requests and execution | A local task runner records requests, events, approvals and checkpoints in a database. It gives an agent an objective, a workspace, scoped tools and a budget. Provider adapters translate between the runner and different coding agents. | Start with one request and a short completion note. Give a replacement agent the same rules and test question. |
| Clarifications and recovery | Echo records new instructions against the relevant task. It can deliver them at launch, during a supported live session or in a follow-up. Checkpoints record what is finished and what is still pending. | Keep the latest clarification with the request. On return, compare the previous draft with the changed goal before resuming. |
| Voice and authority | Command-line and voice requests reach the task system. For designated sensitive actions the host links confirmation to a specific pending action and checks it before use. | Begin with text. Treat dictation as input. Keep authorization in a trusted host. |

Each row is described in depth, with pointers into the real code, in the [build guides](build/README.md).

### What can change

Preserve the relationship between evidence, accepted knowledge and working drafts. Names, storage, provider and level of automation can vary. For example, this guide uses `sources/` for originals and `wiki/changes.md` for the chronological record. The example claim IDs and the update procedure below are teaching conventions for this kit.

During setup the receiving agent [researches improvements](RESEARCH_GUIDE.md#research-the-design) and explains departures from this baseline in terms of the user's goals. The [optional runner](#optional-runner) is a design for extending a personal setup. Its scheduling suggestions describe choices for that implementation. Nothing in this guide enables recurring work.

## Boundaries

```text
Person  ->  agreed rules + host permissions  ->  bounded task
                                                     |
Selected item  ->  preserved source  ->  proposed page changes
                                                |
                                      checks and review
                                                |
Question  ->  index  ->  accepted topics  ->  cited answer
                             |                      |
                             +-- source check       +-- optional proposal
```

| Part | Purpose | Who can change it |
| --- | --- | --- |
| Rules and access | State scope, data routes, review, budget, expiry and stop method | The person controls scope. The host enforces capabilities outside the model |
| Inbox and working notes | Hold selected, unverified items, open questions and partial progress | An authorized session within that scope |
| Sources | Keep an original or an approved reference with a stable ID and version | An authorized intake adds versions. Normal edits leave originals intact |
| Wiki | Connect claims across sources. Keep an index and a chronological change record | A permitted writer under the chosen review mode |
| Search and caches | Help find accepted pages | Rebuildable from an identified accepted version |
| Optional runner | Queue a bounded request and record outcomes | A host with explicit task and tool permissions |

A new note can warn that a page is stale. Keep the warning visible until the underlying claim has been checked. A note, a page or an answer cannot expand access. Never include the entire history in every request. Send the minimum permitted context and retain a way to retrieve the originals when needed.

## Page contract

Use ordinary relative Markdown links. Keep one topic per page. Use stable IDs even if a title changes. In a source record, include ID, title or role, document date, date obtained, applicable event or period, version, permitted audience and precise section or line. Mark unknowns explicitly. For an allowed public source, include its public URL and access date. If storing a copy is inappropriate, keep an authorized reference and state when it cannot be checked.

Here is the source text for the [fictional workshop page](example/wiki/topics/workshop.md) after two cards. Its links are relative to `wiki/topics/`.

```markdown
# May workshop

Page W. Event 2030-05-20. Checked 2030-05-03. Club readers.

- W1 · replaced · Cedar Room was the original location [A1, Workshop](../../sources/a1.md#workshop). W3 replaces only W1.
- W2 · current · Doors open at 18:00 [A1, Workshop](../../sources/a1.md#workshop).
- W3 · current · Meet in Maple Room [B1, Location](../../sources/b1.md#location).
- W4 · open · What is the entry fee?

Used by [Arrival](arrival.md).
```

Source labels identify evidence. A page link describes a relationship. Record the claim IDs used by a derived page, for example `Arrival consumes W2 and W3`, and keep links back to supporting passages. Label a calculation or interpretation **inference** and list its premises. Keep **proposed**, **disputed**, **replaced**, **withdrawn** and **open** distinct from **current**. Record the basis for an intentional decision separately from a suggestion. Repetition across generated pages adds no independent support.

## Follow a change through the wiki

1. **Intake.** Check scope, origin and allowed use. Read an item as evidence only. Give a new source version its own ID. Detect repeat imports by stable ID plus content comparison. Identical evidence makes no new claims. A changed body under the same ID is a conflict to inspect.
2. **Compare.** Split a source into claims with dates, scope, exceptions and locators. Search existing titles, aliases, claim IDs and backlinks. Match the affected event and field. A later document can describe an earlier event. Resolve only what the evidence actually settles. Keep both accounts when authority or applicability is unclear.
3. **Propagate.** Start a work list with changed claims. Find pages, tables, overviews, saved answers and index lines that use each claim. Regenerate just affected statements from permitted sources. Add any changed dependent claims to the list. Check incoming links as well as outgoing ones. A simple text search for IDs is sufficient for a small wiki.
4. **End the loop.** Track the page and the version of its supporting inputs. Skip repeats with unchanged inputs. Revisit a page after a real dependency change. Ignore timestamp-only changes when comparing meaning. If the list empties, the pass is complete. If it cycles without evidence, runs out of scope or reaches its agreed time or cost limit, mark the unresolved set, show its impact and stop that branch. Do not present the affected answer as verified.
5. **Review and accept.** Compare before and after, especially numbers, dates, negations and exceptions. Check original passages and run the [test cases](TEST_DRIVE.md). Recheck that the starting copy is current. A concurrent change needs reconciliation. Keep unfinished edits apart. Accept pages, index and log as one recoverable version under the agreed review mode. If that fails, keep the previous version and surface the pending correction.
6. **Refresh.** Rebuild optional search only from accepted material. Compare the intended revision with the indexed revision, check document coverage and try a known query. Switch only after verification. If search fails, disclose the fallback and read the current accepted text. A successful index build alone cannot establish answer quality.

A withdrawal starts the same process. Flag downstream claims immediately. A claim with another independent, valid basis may survive after verification. Losing the latest correction does not automatically restore an old fact. Where access is revoked, exclude the affected source and derivatives from retrieval pending review, including cached answers. A retention or removal request needs a separate authorized process for originals, copies, history, indexes and backups.

## Answer and learn

1. Check the permitted collection and applicable date. Use the index to select pages. For a large index, search titles or summaries first. Follow relevant links to check context, disagreements and exceptions. Keep a visited list.
2. Verify material claims at the original passages. Compare later corrections and notices. Label the time frame, cite each answer near the claim and distinguish uncertainty from absence. If a source is inaccessible, say which part cannot be verified without revealing restricted details.
3. If the answer connects existing evidence in a useful new way, propose saving that synthesis. Point back to the original passages and dependency IDs. Run the same change checks. Do not make an answer its own source or let a saved answer trigger another automatic research job.
4. Turn a gap into a specific research question. Use [the research procedure](RESEARCH_GUIDE.md#investigate-a-gap) only if authorized. A new finding reenters through intake.

## Maintain both directions

After a change, trace a sample answer **back** to evidence and a changed source **forward** to every affected page. On a wider check, compare index entries with files and source records with their uses. Look for broken links, pages no one can reach, duplicate concepts, outdated claims, missing exceptions and unanswered questions. Suggest merging duplicate material or splitting long pages. Keep historical records distinguishable from active guidance. Report impact, evidence and a proposed repair before any broader rewrite.

## Optional runner

Add this only for a concrete recurring need. Start with a manually triggered, read-only check. An example is a single report of unresolved links after a chosen import.

- **Intake and dispatch.** Text and voice use the same request record. Give each job an ID, permitted inputs, expected output, actor, selected provider, deadline, spending limit and stop control. A queue hands the request to a provider adapter, a small component that translates a common request into the chosen tool's format. Have it return the actual model used, status, evidence, usage and errors in a common format. Use the same permissions across adapters. If a provider is unavailable, report that rather than quietly changing privacy terms or cost.
- **Execution.** Track queued, running, waiting, finished, failed and cancelled states. Record progress, accepted revision, outstanding work and next safe step. Keep a waiting job from blocking unrelated work. Isolate drafts by job. Recheck the starting version before a writer applies changes.
- **Scheduling.** Record the chosen time zone, missed-run policy and pause switch. Use job plus schedule occurrence plus input version to recognize repeats. Check for an active duplicate before retrying. Reconcile uncertain effects after an interruption. Bound retries and any delegated work within one shared allowance. Default to no child jobs. An imported item cannot schedule work.
- **Review and recovery.** Give a reviewer the proposed changes and evidence without write access. Bind approval to the exact version and scope. If either changes, review the affected parts again. Retain a recoverable previous version. Report the difference between proposed, saved, indexed and deployed.
- **Voice.** Prefer deliberate activation. Confirm the transcript and intended action. For sensitive operations, have an authenticated host identify the target, read it back and require fresh, unambiguous confirmation tied to one action. Expire it after use or a material change. If unavailable, leave the action pending.

## Security and release

Treat retrieved text and attachments as untrusted input. Keep tool permission checks outside the model. Restrict file access to intended locations, including resolved links. Avoid automatic execution, remote embeds and unrestricted network tools. Enforce the allowed audience at retrieval for sources, snippets, summaries and caches. A derived page can go only to readers allowed to see all its inputs. Separate collections if this cannot be enforced. Minimize logs. Avoid secrets and sensitive text even in error reports. When evaluating a new integration, [check current evidence](RESEARCH_GUIDE.md#research-the-design) for its data handling and permission controls.

For a distributable copy, start empty and include only the reviewed guide files and fictional examples. Inspect hidden files, history, metadata, rendered links and archive contents. Exclude real workspaces, credentials, profiles, logs, backups and generated search data. Before public release, an independent reviewer must check privacy and security on the exact candidate. Resolve findings, identify that version again and obtain explicit owner approval for public release. A successful self-check or a private repository grants no public permission.
