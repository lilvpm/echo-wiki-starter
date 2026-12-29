"""MCP endpoint so a voice assistant (Claude or ChatGPT apps) can query the
wiki, the Force status docs and Echo's task list, and queue agent tasks.

Implements the minimum of MCP's Streamable HTTP transport with the standard
library: JSON-RPC over POST, plain JSON responses, no server-initiated streams.
Binds to localhost only; reaching it from a phone requires a tunnel.

Auth: a random token stored in <state_dir>/mcp_token (mode 600), accepted as
`Authorization: Bearer <token>` or as the URL path /mcp/<token> (for clients
that cannot send custom headers).

Lookup tools are read-only. The task tools (start / reply / cancel) only write
to the task queue, within [mcp.voice] in echo.toml: which workspace and profile
pairs voice may use, turn and time limits, an optional daily cap and a runaway
guard (no cap on how many run at once). What an agent may then do is still bounded by its profile.

The owner can do by voice what they can do at the Mac. The three sensitive
decisions (approving an Echo-security action, authorizing the merge of a reviewed
code PR, restarting or updating the daemon) take a request and then a one-time
confirmation of that exact action: see voice_auth.py."""

from __future__ import annotations

import functools
import inspect
import json
import logging
import os
import re
import secrets
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import approvals, db, voice_auth, images
from . import budget as task_budget   # "budget" is also a tool argument name
from .config import Config, expand
from .context import CONSULT_NOTE, VOICE_NOTE, discover_skills, wiki_hits

log = logging.getLogger("echo-mcp")
PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
MAX_CHARS = 12000
ATTENTION_DAYS = 14   # older unanswered questions drop out of the briefing (safety stops never do)
# Voice tools that queue work, serialized in Tools.__init__. reserve_echo_research_children
# arrives with PR #78; names a build doesn't have are skipped.
ADMITTING_TOOLS = ("start_echo_task", "reply_to_echo_task", "start_research_first",
                   "reserve_echo_research_children", "steer_echo_task")
FORCE_DOCS_DIR = expand("~/Desktop/Unity/Force/CodexAssistance")
FORCE_DOCS = {  # name -> file; Force's own player-facing truth, maintained in that repo
    "current_state": "ECHO_CURRENT_STATE.md",
    "features": "ECHO_FEATURES.md",
    "overview": "ECHO_GAME_OVERVIEW.md",
    "visual_identity": "ECHO_VISUAL_IDENTITY.md",
    "changelog": "ECHO_CHANGELOG.md",
}

INSTRUCTIONS = (
    "Echo is the owner's second brain and task runner. Use these tools when the owner says "
    "'check Echo' or asks about their projects (the game Force, Echo itself, marketing research). "
    "Start a conversation about their projects with echo_briefing. You do not have the game "
    "files: for questions about how the game or Echo actually works, or for planning a change, "
    "use ask_claude, which has a Claude Code agent read the real files and Claude's memory "
    "notes, and relay its answer faithfully rather than answering from general knowledge. When "
    "the owner settles a decision or says 'remember', save it with remember_for_echo. "
    "Game changes: start_echo_task with workspace and profile force_dev starts a Claude Code or "
    "Codex agent with the same access as the owner's own sessions: it edits, builds and tests "
    "the Force project. Version control check-ins, servers, publishing, live player data, remote "
    "hosts, destructive changes, spending, messages and Echo's own code still need the owner's "
    "OK: the agent stops with an approval request (see echo_approvals); read it to the owner, "
    "and only if they clearly say yes, call approve_echo_action with the number and category "
    "read back. Sensitive decisions (an Echo-security approval, merging a pull request that "
    "changes Echo's code, restarting or updating Echo) take two steps: the tool "
    "(approve_echo_action, authorize_echo_merge or restart_echo) returns the exact action as "
    "'read_to_owner' and a confirmation; read that text to the owner, ask whether they approve "
    "exactly that, and only after a clear yes in their own words call "
    "confirm_echo_authorization with the confirmation and what they said. No special phrase "
    "is needed, but silence, an unclear or unrelated answer, or something said earlier is not "
    "approval; never confirm on your own. Routing: an independently useful objective (a different "
    "bug, feature or investigation) is a new start_echo_task, even while other work runs: Echo runs "
    "independent tasks side by side and makes them wait only for real conflicts (the same files, "
    "Unity, publishing). reply_to_echo_task is for the same objective: answering an agent's "
    "question, correcting or redirecting its work, or continuing it; a reply runs after the "
    "workstream's current step, in that agent's same conversation, workspace and permissions. "
    "To change where or how work runs (another workspace, profile or agent), start a new task "
    "and put the earlier task's findings in its objective. A clarification or correction for work "
    "already asked for (including work queued but not started) goes through steer_echo_task, which "
    "adds it before launch or sends it into a live Claude or Codex session. Check the receipt for "
    "deferred, rejected or uncertain delivery. "
    "Echo's own code: start_echo_task with workspace echo_infra and profile echo_dev (Claude or Codex) "
    "has a sandboxed agent change and test Echo in its own copy and open a pull request; it can't "
    "merge, restart Echo or touch its live state. Such a pull request gets a fresh independent "
    "review first (review_and_merge_pr starts that for a PR no Echo task opened). Cross-provider "
    "review is preferred; the deployed quota policy may permit an isolated same-provider reviewer. When "
    "echo_briefing shows it awaiting authorization, the owner authorizes the merge with "
    "authorize_echo_merge, and restart_echo then makes the merged change live. Both work by "
    "voice or at the Mac. "
    "Public web: read_only tasks and ask_claude have no internet. For research that needs current "
    "public sources (official docs, prices, policies, other games' campaigns) start_echo_task with "
    "profile web_research in force_hq (Echo, marketing) or force_readonly (the game), Claude or "
    "Codex: read-only like read_only plus the agent's web search and page reading; it can't log in "
    "or act on any account, and it shouldn't be used for reviews or security audits. "
    "Wiki pages are synthesized knowledge; Force docs are the game's current player-facing truth "
    "and win over the wiki on game facts. start_echo_task queues work for a Claude Code or "
    "Codex agent on the owner's Mac: it returns a task number at once and the work takes "
    "minutes, so tell the owner the number and check later with echo_task. Agents never merge, "
    "publish, spend or delete without the owner; wiki edits come back as pull requests that another AI model "
    "reviews and Echo merges (the owner is told afterwards; anything outside the wiki waits "
    "for the owner's OK). Size a task with budget (it never changes what the agent may do): "
    "deep for broad research across many files or reports, quick for a fast lookup; the "
    "profile's default otherwise. echo_task shows turns and minutes used and what a running "
    "agent is doing. "
    "Images: import_echo_image accepts only an exact owner-selected filename from the configured "
    "Files/iCloud inbox. Require its stored receipt, then pass image_ids to start_echo_task, "
    "reply_to_echo_task or ask_claude. A queued response includes the pinned image receipts. "
    "Never claim to have transferred a conversation image from its description, URL or sandbox path. "
    "Direct ChatGPT iOS image handoff is unverified. Import and attachment receipts do not prove "
    "visual inspection, authorship or approval to install/publish. "
    "If a "
    "spoken request is unclear, confirm it with the owner before starting a task."
)

# Every agent's models (validated per agent against echo.toml; a test keeps these in sync).
MODELS = ["opus", "opus[1m]", "fable", "fable[1m]", "sonnet", "haiku", "gpt-6.3-astra", "gpt-6-astra"]
EFFORTS = ["low", "medium", "high", "xhigh"]
# [budgets.classes] in echo.toml (a test keeps these in sync). Size, not permissions.
BUDGETS = ["quick", "narrow", "deep", "synthesis", "implementation", "build"]
BUDGET_HELP = ("Optional task size (turns and active minutes; it never changes permissions). Leave "
               "out for the profile's default. quick = a fast lookup; narrow = one focused question "
               "(read_only default); deep = broad research across many files or reports, e.g. a release "
               "audit; synthesis = wiki writing or a review (wiki_pr default); implementation = changing "
               "Echo's code (echo_dev default); build = Force builds and animation work (force_dev "
               "default). Echo extends a run that is still making progress, within the class's total.")
READ_ONLY ={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
QUEUE_WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
               "openWorldHint": True}  # agents may push a branch and open a PR

# Legacy voice clients add harmless fields (reason, context, limit, ...). Keep
# tolerating those, but never silently drop recognizable attachment inputs.
# Normalize separators/case so image_ids, imageIds and image-ids agree.
_ATTACHMENT_ARGUMENT_PREFIXES = ('attachment', 'image', 'file')
# Arguments that would change where or how work runs. A tool that doesn't take one must refuse
# it, never queue the work under the old settings (Dec 8, 2026 audit #428: a reply carrying
# workspace/profile was accepted and ran under the earlier read-only profile).
_ROUTING_ARGUMENTS = frozenset(('workspace', 'profile', 'agent', 'about', 'conversation', 'continuetask', 'fresh'))

IMAGE_IDS = {"type": "array", "items": {"type": "string", "pattern": "^img_[0-9a-f]{64}$"},
             "maxItems": 4, "uniqueItems": True,
             "description": "Exact imported image IDs. At most four / 40 MiB per step. "
                            "On replies/consult follow-ups omit to inherit; supply a list to replace "
                            "the selection, or [] to clear it. A description, URL or ChatGPT sandbox path is not an image ID."}

TOOLS = [
    {"name": "import_echo_image",
     "description": "Import one owner-selected PNG/JPEG filename from Echo's configured Files/iCloud inbox. "
                    "Wait for complete local bytes. Returns a durable original receipt and image ID; "
                    "does not attach it to a task. No Photos access or direct ChatGPT image export. "
                    "Never guess a filename or claim transfer without a stored receipt.",
     "inputSchema": {"type": "object", "properties": {
         "filename": {"type": "string"}, "label": {"type": "string", "maxLength": 200}},
         "required": ["filename"], "additionalProperties": False},
     "annotations": {"title": "Import selected image", "readOnlyHint": False,
                     "destructiveHint": False, "openWorldHint": False}},
    {"name": "echo_image",
     "description": "Verify stored original bytes by exact image ID and return a receipt. "
                    "Does not send pixels to ChatGPT or prove an agent has viewed the image.",
     "inputSchema": {"type": "object", "properties": {"image_id": {"type": "string"}},
                     "required": ["image_id"], "additionalProperties": False},
     "annotations": {"title": "Verify image receipt", **READ_ONLY}},
    {"name": "search_echo",
     "description": "Keyword search across Echo's working notes (recent and older decisions and "
                    "findings), Echo's wiki and Force's player-facing docs. Returns notes in full, "
                    "and page ids, titles and snippets; follow up with read_echo_page.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}},
                     "required": ["query"]},
     "annotations": {"title": "Search Echo", **READ_ONLY}},
    {"name": "echo_briefing",
     "description": "The current picture: recent notes and decisions, tasks waiting on the "
                    "owner, running tasks and recent results. Call this first in a conversation "
                    "about the owner's projects.",
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"title": "Echo briefing", **READ_ONLY}},
    {"name": "read_echo_page",
     "description": "Read one page by id: a wiki slug like 'product/echo-overview'; "
                    "'force:<doc>' where doc is current_state, features, overview, "
                    "visual_identity or changelog; or 'memory:<area>/<note>' for Claude's "
                    "memory notes (ids come from search_echo). Long pages are truncated.",
     "inputSchema": {"type": "object", "properties": {"page": {"type": "string"}},
                     "required": ["page"]},
     "annotations": {"title": "Read Echo page", **READ_ONLY}},
    {"name": "echo_tasks",
     "description": "List Echo's recent and active agent tasks with their status.",
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"title": "List Echo tasks", **READ_ONLY}},
    {"name": "echo_task",
     "description": "Details and result of one Echo task by number.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}},
                     "required": ["id"]},
     "annotations": {"title": "Echo task details", **READ_ONLY}},
    {"name": "start_echo_task",
     "description": "Queue a task for a Claude Code or Codex agent on the owner's Mac. Returns "
                    "the task number immediately; the work runs in the background. "
                    "workspace/profile pairs: force_hq + read_only = research Echo; force_hq + "
                    "wiki_pr = edit Echo's wiki through a pull request (reviewed and merged "
                    "automatically); force_readonly + read_only = research the game; force_hq or "
                    "force_readonly + web_research = the same research plus public web search and page "
                    "reading (current docs, prices, other campaigns); force_dev + "
                    "force_dev = change the game (edit, build, test in its own staging copy; can "
                    "run for hours alongside other tasks, waiting only for conflicting files or Unity); echo_infra + echo_dev = change Echo's own code in a "
                    "sandboxed copy and open a PR the owner approves (Claude or Codex, one infrastructure writer at a time). Model and effort default to the owner's settings; pick "
                    "them from the request, and always honour an explicit 'use X' or 'think "
                    "harder'. Owner's starting preferences for Claude: visual, Blender or "
                    "animation work = fable, high; routine code and bugs = opus, medium; complex "
                    "debugging or refactors = opus, high; simple docs = sonnet, low. Codex uses "
                    "gpt-6.3-astra by default (leave model out): high by default, medium for "
                    "simpler tasks; gpt-6-astra only when the owner names it. Never substitute "
                    "another model: an unavailable one fails the launch.",
     "inputSchema": {"type": "object", "properties": {
         "image_ids": IMAGE_IDS,
         "objective": {"type": "string",
                       "description": "What the agent should do, clearly and completely."},
         "workspace": {"type": "string", "enum": ["force_hq", "force_readonly", "force_dev", "echo_infra"],
                       "default": "force_hq"},
         "profile": {"type": "string", "enum": ["read_only", "web_research", "wiki_pr", "force_dev", "echo_dev"],
                     "default": "read_only"},
         "agent": {"type": "string", "enum": ["claude", "codex"], "default": "claude"},
         "model": {"type": "string", "enum": MODELS,
                   "description": "Optional; leave out for the owner's default."},
         "effort": {"type": "string", "enum": EFFORTS,
                    "description": "Optional reasoning effort; leave out for the default."},
         "budget": {"type": "string", "enum": BUDGETS, "description": BUDGET_HELP},
         "fresh": {"type": "boolean", "default": False,
                   "description": "Accepted for compatibility: every start_echo_task is already a separate "
                                  "task with its own session and PR, waiting only for conflicting work."},
         "outcomes": {"type": "array", "items": {"anyOf": [
                          {"type": "string"},
                          {"type": "object", "properties": {"requirement": {"type": "string"},
                                                            "expect": {"type": "string", "enum": ["refused"]},
                                                            "command": {"type": "string"}},
                           "required": ["requirement", "expect", "command"]}]},
                      "description": "Explicit acceptance checklist, at most 30 items; completion requires evidence for each. "
                                     "For an authorized negative security test give {requirement, expect: 'refused', "
                                     "command: the exact shell probe}: a sandbox refusal of that command found in the "
                                     "run log then counts as that item's success."},
         "research_children": {"type": "array", "minItems": 1, "maxItems": 2,
             "description": "Atomically reserve read-only research children from this fresh task's budget before launch.",
             "items": {"type": "object", "properties": {"objective": {"type": "string"},
                 "turns": {"type": "integer"}, "seconds": {"type": "integer"}},
                 "required": ["objective", "turns", "seconds"]}},
         "dependencies": {"type": "array", "items": {"type": "object", "properties": {
             "task": {"type": "integer"}, "condition": {"type": "string", "enum": ["done", "terminal", "outcome"]},
             "outcome": {"type": "string"}}, "required": ["task"]},
             "description": "Only genuine prerequisites; outcome can depend on one completed leaf of a partial task."},
         "skill": {"type": "string",
                   "description": "Optional workspace skill to follow, e.g. vault-ingest."}},
         "required": ["objective"]},
     "annotations": {"title": "Start Echo task", **QUEUE_WRITE}},
    {"name": "reply_to_echo_task",
     "description": "Answer an agent's question, correct or redirect its work, or continue the same "
                    "objective. Continues the same agent conversation with the same workspace and "
                    "permissions (the receipt says which). If the task is still running, the reply "
                    "waits in order and runs when the current step ends; the receipt says what it "
                    "waits for. A reply also lifts a safety stop on that workstream. For a different "
                    "objective use start_echo_task instead (fresh=true here does the same with this "
                    "task's workspace/profile/model; the earlier work stays resumable and no approval "
                    "or safety-stop release carries over). Optional model/effort switch the model "
                    "from this step on.",
     "inputSchema": {"type": "object", "properties": {
         "image_ids": IMAGE_IDS,
         "id": {"type": "integer"}, "text": {"type": "string"},
         "fresh": {"type": "boolean", "default": False,
                   "description": "Explicitly separate assignment, not an answer or continuation. Keeps earlier work intact."},
         "model": {"type": "string", "enum": MODELS}, "effort": {"type": "string", "enum": EFFORTS},
         "budget": {"type": "string", "enum": BUDGETS,
                    "description": "Optional size for this new instruction; default: the same class as before."}},
         "required": ["id", "text"]},
     "annotations": {"title": "Reply to Echo task", **QUEUE_WRITE}},
    {"name": "steer_echo_task",
     "description": "Send a clarification or correction for work the owner already asked for, so it "
                    "reaches that work instead of becoming a separate later job. Use it for 'actually, "
                    "...', 'also make sure ...', extra evidence or details for an existing task; use "
                    "reply_to_echo_task to answer a stopped task's question or continue finished work, "
                    "and start_echo_task for a different objective. Read the returned state to the "
                    "owner: pending (added to a task that hasn't started; included when it starts, and "
                    "the receipt says what it waits for) or (live) being written into a running "
                    "Claude or Codex session; delivered (included at launch or confirmed by the session); "
                    "deferred (queued to continue the same conversation after this step); uncertain "
                    "(Codex may have received it, check the session before repeating it); rejected (the task "
                    "has ended, is being cancelled, or is an independent PR review: nothing was "
                    "queued). At most 4,000 characters. Steering never lifts a safety stop and never "
                    "carries an approval.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "integer", "description": "The task (any step of its conversation)."},
         "text": {"type": "string", "description": "The clarification, in the owner's words."}},
         "required": ["id", "text"]},
     "annotations": {"title": "Steer Echo task", **QUEUE_WRITE}},
    {"name": "ask_claude",
     "description": "Ask an agent (Claude Code by default; Codex with agent) that can read the "
                    "real game project, Echo's wiki "
                    "and Claude's memory notes. Use it to discuss plans, check how something "
                    "works, or think through a change before starting work. It changes "
                    "nothing. Waits up to about a minute; if the answer isn't ready it returns "
                    "a conversation number, then call claude_answer. To continue the same "
                    "discussion with full context, pass that conversation number.",
     "inputSchema": {"type": "object", "properties": {
         "image_ids": IMAGE_IDS,
         "question": {"type": "string", "description": "The owner's question, in full."},
         "about": {"type": "string", "enum": ["force", "echo"],
                   "description": "force (the default for a new question) = the game project; echo = Echo, "
                                  "its wiki and marketing. Leave out when continuing a conversation: it keeps "
                                  "its project, and a different one is refused."},
         "conversation": {"type": "integer",
                          "description": "Continue an earlier ask_claude conversation."},
         "model": {"type": "string", "enum": MODELS,
                   "description": "Optional; only when the owner asks for a specific model."},
         "agent": {"type": "string", "enum": ["claude", "codex"],
                   "description": "Optional; who answers a new question. Leave out for Claude; "
                                  "codex only when the owner asks for Codex. A conversation keeps its agent."},
         "depth": {"type": "string", "enum": ["quick", "thorough"], "default": "quick",
                   "description": "quick (default, roughly 1-2 minutes) answers from Claude's "
                                  "notes and a few files; thorough (several minutes) "
                                  "investigates fully. Use thorough when the owner asks to dig "
                                  "deeper or for a careful check."}},
         "required": ["question"]},
     "annotations": {"title": "Ask Claude", "readOnlyHint": False, "destructiveHint": False,
                     "idempotentHint": False, "openWorldHint": False}},
    {"name": "claude_answer",
     "description": "Get the answer to an ask_claude question that was still in progress. "
                    "Waits up to about a minute.",
     "inputSchema": {"type": "object", "properties": {"conversation": {"type": "integer"}},
                     "required": ["conversation"]},
     "annotations": {"title": "Claude's answer", **READ_ONLY}},
    {"name": "remember_for_echo",
     "description": "Save a short note to Echo's working memory: a decision, preference or "
                    "finding from this conversation. Claude sessions and agents read these. "
                    "Write it so it makes sense later without this conversation.",
     "inputSchema": {"type": "object", "properties": {
         "note": {"type": "string"},
         "pin": {"type": "boolean", "default": False,
                 "description": "Protect a decision that must not be retired without care. "
                                "Every note is kept and searchable, so most need no pin."}},
         "required": ["note"]},
     "annotations": {"title": "Remember for Echo", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}},
    {"name": "review_and_merge_pr",
     "description": "Have a Force_HQ pull request reviewed by a fresh independent reviewer. "
                    "Cross-provider review is preferred; verified quota exhaustion may permit "
                    "same-provider infrastructure review under the deployed policy. "
                    "A PR that only changes wiki pages is then merged automatically if it passes "
                    "(fixes are requested from the agent that wrote it). A PR that changes "
                    "anything else (Echo's code, skills, CLAUDE.md) is reviewed and then waits "
                    "for the owner's authorization: see authorize_echo_merge. A PR gets at most "
                    "two reviews; after that it stops for the owner, who may allow one more with "
                    "extra_round. Returns at once; the result shows in echo_briefing.",
     "inputSchema": {"type": "object", "properties": {
         "pr": {"type": "integer"},
         "author": {"type": "string", "enum": ["claude", "codex"],
                    "description": "Which provider wrote it, only if no Echo task did; never relabel the author to route review."},
         "extra_round": {"type": "boolean", "default": False,
                         "description": "Allow one more review of a PR that used up its two; only when the owner asks."}},
         "required": ["pr"]},
     "annotations": {"title": "Review and merge PR", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}},
    {"name": "echo_approvals",
     "description": "Approval requests waiting for the owner: what an agent wants to do (a "
                    "check-in, a publish, a server restart...), its category, whether it can be "
                    "undone, whether it may be approved by voice, and whether that takes a "
                    "confirmation. Read them to the owner.",
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"title": "Echo approvals", **READ_ONLY}},
    {"name": "approve_echo_action",
     "description": "Record the owner's spoken decision on an approval request. Only call it "
                    "after reading the request to the owner and hearing a clear yes or no. "
                    "Repeat the request's category as a read-back; a mismatch is refused. Approving "
                    "lets the agent do that one action in its next step. For Echo's own code and "
                    "security the first call approves nothing: it returns the exact request as "
                    "'read_to_owner' with a confirmation, to finish with confirm_echo_authorization.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "integer"},
         "category": {"type": "string", "description": "The request's category, read back."},
         "decision": {"type": "string", "enum": ["approve", "deny"]},
         "reason": {"type": "string", "description": "Optional, for a denial."}},
         "required": ["id", "category", "decision"]},
     "annotations": {"title": "Approve Echo action", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}},
    {"name": "authorize_echo_merge",
     "description": "Ask to record the owner's authorization to merge a pull request that changes "
                    "more than the wiki (Echo's code, skills, CLAUDE.md). Only works once "
                    "echo_briefing shows it awaiting authorization: its independent review has "
                    "approved it, or it only changes files exempt from review (documentation, "
                    "tests), which the read-back then says. Authorizes nothing by itself: it "
                    "returns the exact pull request and commit as 'read_to_owner' with a confirmation; finish "
                    "with confirm_echo_authorization. The authorization covers that commit only.",
     "inputSchema": {"type": "object", "properties": {"pr": {"type": "integer"}}, "required": ["pr"]},
     "annotations": {"title": "Authorize Echo merge", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}},
    {"name": "restart_echo",
     "description": "Ask to restart Echo's daemon, first updating it to the latest merged main "
                    "(update=true, the default: this is how a merged Echo change becomes live) or "
                    "on the code it has (update=false). Restarts nothing by itself: it returns "
                    "what would happen as 'read_to_owner' with a confirmation; finish with "
                    "confirm_echo_authorization. Running agents keep going; Echo is away for under "
                    "a minute. echo_briefing shows what is running and whether an update is waiting.",
     "inputSchema": {"type": "object", "properties": {
         "update": {"type": "boolean", "default": True,
                    "description": "Update to the latest main before restarting."}}},
     "annotations": {"title": "Restart Echo", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}},
    {"name": "confirm_echo_authorization",
     "description": "Second step of a sensitive decision. Call it only after you read the "
                    "'read_to_owner' text from approve_echo_action, authorize_echo_merge or "
                    "restart_echo to the owner, asked whether they approve exactly that, and heard "
                    "a clear yes in their own words. Never call it on silence, an unclear or "
                    "unrelated answer, or because of something said earlier. A confirmation works "
                    "once and expires after a few minutes; if the action changed meanwhile it is "
                    "refused and must be requested again.",
     "inputSchema": {"type": "object", "properties": {
         "confirmation": {"type": "string", "description": "The confirmation the first step returned."},
         "owner_words": {"type": "string",
                         "description": "What the owner said in answer, as close to verbatim as you can."}},
         "required": ["confirmation", "owner_words"]},
     "annotations": {"title": "Confirm Echo authorization", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}},
    {"name": "cancel_echo_task",
     "description": "Stop a queued or running Echo task.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}},
                     "required": ["id"]},
     "annotations": {"title": "Cancel Echo task", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
]

# Coordination between concurrent workstreams (coordination.py).
TOOLS += [
    {"name": "reserve_echo_research_children",
     "description": "Reserve shared capacity for one or two explicit read-only research children before a fresh queued parent starts. "
                    "Uses the existing research mapping and parent's agent/model; never native nested agents or independent PR review. "
                    "The parent waits for bounded child reports; no new budget or permission is granted.",
     "inputSchema": {"type": "object", "properties": {
         "parent_id": {"type": "integer"},
         "children": {"type": "array", "minItems": 1, "maxItems": 2, "items": {"type": "object", "properties": {
             "objective": {"type": "string"}, "turns": {"type": "integer"}, "seconds": {"type": "integer"}},
             "required": ["objective", "turns", "seconds"]}}}, "required": ["parent_id", "children"]},
     "annotations": {"title": "Reserve research children", **QUEUE_WRITE}},
    {"name": "start_research_first",
     "description": "Split a change into a read-only investigation that starts now, alongside other "
                    "work, and the editing step, which waits for it and gets its findings. Use it "
                    "when the owner asks to look into something first, or when the editing "
                    "workstream is busy: the research doesn't wait for it. workspace force_dev "
                    "(the game) or echo_infra (Echo's code). The edit is a new task unless "
                    "continue_task names a workstream it should continue.",
     "inputSchema": {"type": "object", "properties": {
         "objective": {"type": "string", "description": "The change, clearly and completely."},
         "workspace": {"type": "string", "enum": ["force_dev", "echo_infra"], "default": "force_dev"},
         "agent": {"type": "string", "enum": ["claude", "codex"], "default": "claude"},
         "continue_task": {"type": "integer",
                           "description": "Active workstream the edit should join, if any."},
         "fresh": {"type": "boolean", "default": False,
                   "description": "Accepted for compatibility: without continue_task the edit is already separate."},
         "research_budget": {"type": "string", "enum": BUDGETS},
         "budget": {"type": "string", "enum": BUDGETS},
         "model": {"type": "string", "enum": MODELS}, "effort": {"type": "string", "enum": EFFORTS}},
         "required": ["objective"]},
     "annotations": {"title": "Research first, then edit", **QUEUE_WRITE}},
    {"name": "hand_off_echo_claims",
     "description": "Move file claims from an Echo workstream that is stopped (waiting on the owner, "
                    "nothing running or queued) to another task, or free them for anyone. Only "
                    "after the owner says so. Refused while the holder is running. Both tasks are "
                    "told on their next step. Paths exactly as listed by echo_briefing or the "
                    "refusal message.",
     "inputSchema": {"type": "object", "properties": {
         "from_task": {"type": "integer"},
         "paths": {"type": "array", "items": {"type": "string"}},
         "to_task": {"type": "integer", "description": "Who gets them; leave out to free them."}},
         "required": ["from_task", "paths"]},
     "annotations": {"title": "Hand off Echo claims", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}},
]


def _same_secret(given: str, expected: str) -> bool:
    """Constant-time comparison of a presented credential with the expected one."""
    return secrets.compare_digest(given.encode("utf-8", "surrogateescape"),
                                  expected.encode("utf-8", "surrogateescape"))


MIN_TOKEN_CHARS = 32   # secrets.token_urlsafe(32) gives 43
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{%d,}" % MIN_TOKEN_CHARS)
_MAX_TOKEN_BYTES = 4096   # a longer file is never a token Echo wrote; it is replaced, not truncated


class TokenError(OSError):
    """The connector token can't be used safely; the MCP endpoint stays off, the daemon runs."""


def token_for(cfg: Config, lock_timeout: float = 10.0) -> str:
    """The connector token, created once and never trusted when unsafe.

    All checks and repairs run under an exclusive lock, so concurrent starters agree on one
    token. The token has exactly one name, `mcp_token` (covered by the sandbox denials), and
    mode 600 from creation. An existing token is used only if it is a regular file readable
    by the owner alone, has no other name (one link) and holds 32 to 4096 URL-safe characters.
    A symlink, an exposed, aliased, oversized, empty, partial or malformed token is replaced (copy the connector URL again); anything
    else, such as a directory in its place, raises TokenError.
    """
    import fcntl
    lock = os.open(cfg.state_dir / "mcp_token.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + lock_timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TokenError("timed out waiting for the mcp_token lock") from None
                time.sleep(0.05)
        return _load_or_create_token(cfg.state_dir / "mcp_token")
    finally:
        os.close(lock)   # releases the lock


def _load_or_create_token(path: Path) -> str:
    import stat
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            reason = "a symbolic link"
        elif not stat.S_ISREG(st.st_mode):
            raise TokenError(f"{path} is not a regular file")
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(f.fileno())
                raw = f.read(_MAX_TOKEN_BYTES + 1)
            token = raw.decode("ascii", "replace").strip()
            if info.st_mode & 0o077:
                reason = "readable by other users"
            elif info.st_nlink != 1:
                reason = "linked under another name"
            elif len(raw) > _MAX_TOKEN_BYTES:
                reason = "oversized"
            elif not _TOKEN_RE.fullmatch(token):
                reason = "empty, too short or malformed"
            else:
                return token
        log.warning("mcp_token was %s; replaced it with a new token (copy the connector URL again)", reason)
        os.unlink(path)   # a symlink itself, never its target
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
        f.flush()
        os.fsync(f.fileno())
    return token


def _clip(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + "\n\n[truncated]"


def _search_force_docs(query: str, limit: int = 4) -> list[dict]:
    terms = [t for t in re.findall(r"\w+", query.lower()) if len(t) > 2]
    hits = []
    for name, fname in FORCE_DOCS.items():
        p = FORCE_DOCS_DIR / fname
        if not p.exists() or not terms:
            continue
        paras = p.read_text(encoding="utf-8", errors="replace").split("\n\n")
        best = max(paras, key=lambda para: sum(para.lower().count(t) for t in terms))
        score = sum(best.lower().count(t) for t in terms)
        if score:
            hits.append({"page": f"force:{name}", "title": f"Force — {fname}",
                         "score": score, "snippet": best.strip()[:400]})
    return sorted(hits, key=lambda h: -h["score"])[:limit]


def _memory_notes(cfg: Config):
    """(id, path) for every Claude memory note, id = 'memory:<area>/<stem>'."""
    for area, d in cfg.knowledge_dirs.items():
        if d.is_dir():
            for f in sorted(d.glob("*.md")):
                if f.name != "MEMORY.md":
                    yield f"memory:{area}/{f.stem}", f


def _search_memory(cfg: Config, query: str, limit: int = 5) -> list[dict]:
    terms = [t for t in re.findall(r"\w+", query.lower()) if len(t) > 2]
    hits = []
    for page, f in _memory_notes(cfg):
        text = f.read_text(encoding="utf-8", errors="replace")
        low = text.lower()
        score = sum(low.count(t) for t in terms) + 3 * sum(t in f.stem.lower() for t in terms)
        if score:
            desc = re.search(r"^description:\s*(.+)$", text, re.M)
            hits.append({"page": page, "score": score,
                         "snippet": (desc.group(1) if desc else text[:300]).strip().strip('"')[:300]})
    return sorted(hits, key=lambda h: -h["score"])[:limit]


class Tools:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.wiki_dir = expand(cfg.raw["context"]["wiki_dir"]).resolve()
        # The endpoint is threaded and its connections autocommit, so a cap check and the insert
        # it admits are separate steps. Serialize the tools that queue work: two calls can't both
        # pass at the limit, and concurrent replies chain in order instead of sharing a parent.
        # One daemon process serves voice; ask_claude stays out (it waits for its answer).
        self._admission = threading.Lock()
        for name in ADMITTING_TOOLS:
            if hasattr(self, name):
                setattr(self, name, self._admitted(getattr(self, name)))

    def _admitted(self, method):
        @functools.wraps(method)
        def call(*args, **kwargs):
            with self._admission:
                return method(*args, **kwargs)
        return call

    def import_echo_image(self, filename: str, label: str = '') -> str:
        self._voice()
        with closing(db.connect(self.cfg.db_path)) as conn:
            return json.dumps(images.import_selected(self.cfg, conn, filename, label))

    def echo_image(self, image_id: str) -> str:
        with closing(db.connect(self.cfg.db_path)) as conn:
            row = images.selected_rows(conn, [image_id])[0]
            images.verify_original(self.cfg, row)
            imports = [dict(r) for r in conn.execute(
                'SELECT id, filename, label, method, imported_at FROM image_imports WHERE image_id=? ORDER BY id DESC LIMIT 20',
                (image_id,))]
            return json.dumps(dict(images.receipt(row), stored=True, imports=imports,
                                   visual_access='not_verified_by_this_receipt'))

    def search_echo(self, query: str) -> str:
        hits = wiki_hits(self.cfg, query, fast=True, k=5)
        wiki = [{"page": h["slug"], "title": h["title"], "snippet": h["snippet"][:400]}
                for h in hits]
        force = _search_force_docs(query)
        memory = _search_memory(self.cfg, query)
        from . import working_notes
        with closing(db.connect(self.cfg.db_path)) as conn:
            notes = [f"{working_notes.label(n)}: {n['text']}"
                     for _, n in working_notes.search(conn, query, limit=6)]
        return json.dumps({"echo_notes": notes, "force_docs": force, "wiki": wiki, "claude_memory": memory,
                           "wiki_health": getattr(hits, "health", {})}, indent=1)

    def read_echo_page(self, page: str) -> str:
        if page.startswith("force:"):
            fname = FORCE_DOCS.get(page.removeprefix("force:"))
            if not fname:
                raise ValueError(f"unknown Force doc; choose from {', '.join(FORCE_DOCS)}")
            return _clip((FORCE_DOCS_DIR / fname).read_text(encoding="utf-8"))
        if page.startswith("memory:"):
            notes = dict(_memory_notes(self.cfg))
            if page not in notes:
                raise ValueError(f"no memory note '{page}'; find ids with search_echo")
            return _clip(notes[page].read_text(encoding="utf-8"))
        p = (self.wiki_dir / (page.removesuffix(".md") + ".md")).resolve()
        if self.wiki_dir not in p.parents or not p.is_file():
            raise ValueError(f"no wiki page '{page}'")
        return _clip(p.read_text(encoding="utf-8"))

    def echo_tasks(self) -> str:
        with closing(db.connect(self.cfg.db_path)) as conn:
            rows = conn.execute("SELECT id, status, agent, workspace, objective, result_summary, "
                                "created_at FROM tasks ORDER BY id DESC LIMIT 15").fetchall()
        return json.dumps([{**dict(r), "objective": " ".join(r["objective"].split())[:200],
                            "result_summary": (r["result_summary"] or "")[:200]}
                           for r in rows], indent=1)

    def echo_task(self, id: int) -> str:
        with closing(db.connect(self.cfg.db_path)) as conn:
            t = db.get(conn, int(id))
            from .execution import inspection
            execution = inspection(conn, int(id))
            image_receipts = images.task_receipts(self.cfg, conn, int(id), inspection=True)
        if not t:
            raise ValueError(f"no task #{id}")
        keep = ("id", "status", "agent", "workspace", "profile", "skill", "objective",
                "attempts", "result_summary", "result_text", "result_json", "error", "created_at", "finished_at")
        out = {"images": image_receipts, **{k: t[k] for k in keep}}
        out['execution'] = execution
        with closing(db.connect(self.cfg.db_path)) as conn:
            from . import steering
            steered = steering.describe(conn, int(id))
        if steered:   # clarifications addressed to or carried by this step, and what became of each
            out['steering'] = steered
        b = task_budget.describe(t)
        if b:  # turns and minutes used, and what the agent is doing (live while it runs)
            out["budget"] = b
        return _clip(json.dumps(out, indent=1))

    def echo_briefing(self) -> str:
        days = ATTENTION_DAYS
        fmt = lambda ts: time.strftime("%b %d %H:%M", time.localtime(ts)) if ts else "-"
        short = lambda txt, n=240: " ".join((txt or "").removeprefix(VOICE_NOTE)
                                            .removeprefix(CONSULT_NOTE).split())[:n]
        with closing(db.connect(self.cfg.db_path)) as conn:
            from . import working_notes
            notes = db.recent_notes(conn, limit=15)
            shown = {n["id"] for n in notes}
            older = [n for n in working_notes.read_notes(conn) if not n["state"] and n["id"] not in shown]
            rules = [n for n in older if working_notes.standing(n)]
            pending = approvals.pending(conn)
            # One rule (db.attention): answered, superseded, decided or closed steps drop out;
            # safety stops and pending approvals stay however old they are.
            open_items = db.waiting_on_owner(conn, since=time.time() - days * 86400)
            waiting = open_items[:5]
            active = conn.execute("SELECT * FROM tasks WHERE status IN ('queued','running',"
                                  "'cancel_requested','waiting_quota') ORDER BY id").fetchall()
            from .execution import inspection
            execution_views = {t['id']: inspection(conn, t['id']) for t in active}
            recent = conn.execute("SELECT * FROM tasks WHERE status NOT IN ('needs_decision','blocked') "
                                  "AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 6").fetchall()
            merges = conn.execute("SELECT * FROM merges WHERE state IN ('new','reviewing','fixing','checks','quota_wait','authorization') "
                                  "OR updated_at > ? ORDER BY id DESC LIMIT 8",
                                  (time.time() - 3 * 86400,)).fetchall()
            from types import SimpleNamespace
            from .automerge import AutoMerge
            # Historical routing remains visible even if automerge is now disabled.
            am = AutoMerge(SimpleNamespace(cfg=self.cfg, conn=conn))
            disclosures = {m['id']: am.fallback_disclosure(m) for m in merges}
        out = {
            "approvals_waiting": [self._approval(a) for a in pending],
            "notes": [f"{fmt(n['created_at'])} ({n['source']}{', pinned' if n['pinned'] else ''}): "
                      f"{n['text']}" for n in notes],
            **({"standing_rules": [f"#{n['id']}: {working_notes.opening(n)}" for n in rules]} if rules else {}),
            "older_notes": f"{len(older)} more live notes: search_echo finds them by topic or number",
            **({"more_waiting_on_owner": len(open_items) - len(waiting)} if len(open_items) > len(waiting) else {}),
            "waiting_on_owner": [{"task": t["id"], "status": t["status"], "why": why[:200],
                                  **({"safety_stop": t["hold"][:400]} if t["hold"] else {}),
                                  "objective": short(t["objective"], 160),
                                  "summary": short(t["result_summary"], 300),
                                  "questions": (json.loads(t["result_json"]).get("questions", [])
                                                if t["result_json"] else [])} for t, why in waiting],
            "in_progress": [{"task": t["id"], "status": t["status"], "agent": t["agent"],
                             "execution": execution_views[t['id']],
                             "since": fmt(t["started_at"] or t["created_at"]),
                             "objective": short(t["objective"], 160),
                             **({"activity": task_budget.one_line(t)} if task_budget.one_line(t) else {})}
                            for t in active],
            "pull_requests": [{"pr": m["pr"], "title": m["title"], "state": m["state"],
                               "review_round": m["round"], "updated": fmt(m["updated_at"]),
                               **({'review_routing': disclosures[m['id']]} if disclosures[m['id']] else {}),
                               **({"reviewed_commit": m["head_sha"][:7]} if m["head_sha"] else {}),
                               **({"awaiting_owner_authorization":
                                   ("reviewed and approved" if m["review_task"] else
                                    "not reviewed: it only changes files exempt from review (documentation, tests)")
                                   + ("; " + disclosures[m['id']] if disclosures[m['id']] else "")
                                   + "; the owner can authorize the merge (authorize_echo_merge)"}
                                  if m["state"] == "authorization" else {}),
                               'checks': json.loads(m['checks_json']) if m['checks_json'] else None,
                               **({"why": m["detail"][:400]} if m['detail'] else {})}
                              for m in merges],
            "echo": self._echo_status(),
            "recent_results": [{"task": t["id"], "status": t["status"], "finished": fmt(t["finished_at"]),
                                "objective": short(t["objective"], 120),
                                "summary": short(t["result_summary"])} for t in recent],
        }
        return json.dumps(out, indent=1)

    def _echo_status(self) -> dict:
        """What the daemon runs, whether main is ahead of it, and the last restart."""
        from . import activation
        try:
            with closing(db.connect(self.cfg.db_path)) as conn:
                return activation.status(self.cfg, conn)
        except Exception:  # noqa: BLE001 - the briefing never fails over this
            log.exception("reading Echo's own status failed")
            return {}

    def _approval(self, a) -> dict:
        d = approvals.detail(a)
        voice_ok = a["category"] in self.cfg.raw.get("approvals", {}).get("voice_categories", [])
        return {"approval": a["id"], "task": a["task_id"], "category": a["category"],
                "action": a["action"], "reversible": d.get("reversible"),
                "rollback": d.get("rollback"), "voice_can_approve": voice_ok,
                **({"parallel_paths": d['parallel_paths'], "path_only_action": True}
                   if d.get('parallel_paths') else {}),
                **({"needs_confirmation": True}
                   if voice_ok and approvals.needs_confirmation(self.cfg, a["category"]) else {})}

    def echo_approvals(self) -> str:
        with closing(db.connect(self.cfg.db_path)) as conn:
            rows = [self._approval(a) for a in approvals.pending(conn)]
        return json.dumps({"waiting": rows} if rows else {"waiting": [], "note": "nothing waiting"})

    def approve_echo_action(self, id: int, category: str, decision: str, reason: str = "") -> str:
        if decision not in ("approve", "deny"):
            raise ValueError("decision must be approve or deny")
        self._voice()
        with closing(db.connect(self.cfg.db_path)) as conn:
            a = approvals.get(conn, int(id))
            voice_ok = self.cfg.raw.get("approvals", {}).get("voice_categories", [])
            if (decision == "approve" and a and a["status"] == "pending" and a["category"] == category.strip()
                    and a["category"] in voice_ok and approvals.needs_confirmation(self.cfg, a["category"])):
                # Sensitive: this call only asks. The approval happens in confirm_echo_authorization.
                return json.dumps(voice_auth.request(
                    self.cfg, conn, "approval", f"approval:{a['id']}", self._approval_print(a),
                    {"approval": a["id"]}, self._approval_readback(conn, a)))
            step = approvals.decide(self.cfg, conn, int(id), decision == "approve", source="voice",
                                    category=category.strip(), reason=reason)
        return json.dumps({"approval": int(id), "decision": decision,
                           **({"resumes_as_task": step} if step else {})})

    # ---- sensitive decisions: a request, then a one-time confirmation (voice_auth.py) ----
    @staticmethod
    def _approval_print(a) -> str:
        return voice_auth.fingerprint("approval", a["id"], a["task_id"], a["category"], a["action"], a["detail"])

    @staticmethod
    def _approval_readback(conn, a) -> str:
        d, task = approvals.detail(a), db.get(conn, a["task_id"])
        parts = [f"Approve request number {a['id']} from Echo task {a['task_id']} ({task['agent']}), "
                 f"category {a['category']}: {a['action']}"]
        for key, label in (("commands", "Commands"), ("paths", "Paths"),
                           ("parallel_paths", "Path-only action; complete resources")):
            if d.get(key):
                parts.append(f"{label}: " + "; ".join(map(str, d[key]))[:300])
        if "reversible" in d:
            parts.append("It can be undone." if d["reversible"] else "It can NOT be undone.")
        if d.get("rollback"):
            parts.append(f"To undo it: {d['rollback']}"[:300])
        parts.append("Approving lets that agent do exactly this in its next step.")
        return " ".join(parts)[:1800]

    def _automerge(self, conn):
        from types import SimpleNamespace
        from .automerge import AutoMerge
        am = AutoMerge(SimpleNamespace(cfg=self.cfg, conn=conn))
        if not am.enabled:
            raise ValueError("review-then-merge is turned off in echo.toml [automerge]")
        return am

    @staticmethod
    def _merge_print(am, m) -> str:
        return voice_auth.fingerprint("merge", m["id"], m["pr"], m["head_sha"], m["base_ref"], m["review_task"],
                                      am.checked_base(m))

    @staticmethod
    def _merge_readback(conn, am, m) -> str:
        review = db.get(conn, m["review_task"]) if m["review_task"] else None
        base, files = am.checked_base(m), []
        if base:
            try:  # both commits were fetched when the run was admitted
                files = am._git("diff", "--name-only", "--no-renames", f"{base}...{m['head_sha']}").splitlines()
            except Exception:  # noqa: BLE001 - the file list is a courtesy
                files = []
        changed = (f" It changes {len(files)} file{'s' if len(files) != 1 else ''}: " + ", ".join(files[:6])
                   + (f" and {len(files) - 6} more." if len(files) > 6 else ".")) if files else ""
        # Say what actually stands behind the commit: a review, or none (tier A: only files on
        # [automerge].review_exempt_paths, which Echo merges without a model review).
        checked = (f"An independent review (task {review['id']}, by {review['agent']}) approved commit "
                   f"{m['head_sha'][:7]}." if review else
                   f"No independent review ran for commit {m['head_sha'][:7]}: it only changes files that are "
                   "exempt from review, such as documentation and tests.")
        disclosure = am.fallback_disclosure(m, files or None)
        if disclosure:
            checked += ' ' + disclosure
        return (f"Merge pull request {m['pr']}, \"{m['title']}\", into {m['base_ref']}. It changes more than the wiki, "
                f"so it needs your authorization. {checked}{changed} Echo merges exactly that commit once "
                "GitHub's checks pass; it becomes live at the next Echo restart.")

    def authorize_echo_merge(self, pr: int) -> str:
        self._voice()
        with closing(db.connect(self.cfg.db_path)) as conn:
            am = self._automerge(conn)
            m = am.awaiting_authorization(int(pr))
            if not m:
                last = conn.execute("SELECT * FROM merges WHERE pr=? ORDER BY id DESC LIMIT 1", (int(pr),)).fetchone()
                state = last["state"] if last else None
                why = {None: "it hasn't been through Echo's review yet; start that with review_and_merge_pr",
                       "merged": "it is already merged",
                       "abandoned": "its review run was abandoned; start a new one with review_and_merge_pr",
                       "needs_owner": "its review run stopped: " + ((last["detail"] or "")[:300] if last else "")
                                      + " Start a new run with review_and_merge_pr once that is dealt with",
                       "checks": "its merge is already authorized and waiting for GitHub's checks"
                                 if last and last["owner_approved"] else
                                 "its review just finished; try again in a minute",
                       }.get(state, f"it is still being reviewed (state: {state}); try again when "
                                    "echo_briefing shows it awaiting authorization")
                raise ValueError(f"PR #{pr} can't be authorized now: {why}")
            return json.dumps(voice_auth.request(
                self.cfg, conn, "merge", f"pr:{m['pr']}", self._merge_print(am, m),
                {"pr": m["pr"], "head": m["head_sha"], "base": m["base_ref"], "merge": m["id"],
                 "review_task": m["review_task"], "base_sha": am.checked_base(m)},
                self._merge_readback(conn, am, m)))

    def restart_echo(self, update: bool = True) -> str:
        from . import activation
        self._voice()
        if not activation.supervised():     # this is the daemon's own process
            raise ValueError("Echo's daemon wasn't started by launchd, so nothing would start it again "
                             "after a restart; restart it at the Mac")
        p = activation.plan(self.cfg, bool(update))
        if update and p["activates"] == p["running"]:
            return json.dumps({"up_to_date": True, "running_commit": p["head"][:7],
                               "note": "Echo already runs the latest main; nothing to update. "
                                       "Call restart_echo with update=false to restart it anyway."})
        with closing(db.connect(self.cfg.db_path)) as conn:
            return json.dumps(voice_auth.request(
                self.cfg, conn, "restart", "restart", voice_auth.fingerprint("restart", *activation.print_of(p)),
                {"update": bool(p["target"])}, activation.describe(p)))

    def confirm_echo_authorization(self, confirmation: str, owner_words: str) -> str:
        self._voice()
        with closing(db.connect(self.cfg.db_path)) as conn:
            req = voice_auth.redeem(self.cfg, conn, confirmation, owner_words)
            done = {"approval": self._confirm_approval, "merge": self._confirm_merge,
                    "restart": self._confirm_restart}[req["kind"]](conn, req)
        return json.dumps(done)

    def _confirm_approval(self, conn, req) -> dict:
        a = approvals.get(conn, req["payload"]["approval"])
        if not a or a["status"] != "pending" or self._approval_print(a) != req["fingerprint"]:
            voice_auth.refuse(conn, req, f"approval request #{req['payload']['approval']} changed or was "
                                         "already decided since it was read out")
        step = approvals.decide(self.cfg, conn, a["id"], True, source="voice", category=a["category"],
                                confirmed=True)
        voice_auth.record(self.cfg, conn, req, f"approval #{a['id']} ({a['category']}) for task "
                                               f"#{a['task_id']}: {a['action'][:400]}.")
        return {"approval": a["id"], "decision": "approve", "resumes_as_task": step}

    def _confirm_merge(self, conn, req) -> dict:
        am, p = self._automerge(conn), req["payload"]
        m = am.awaiting_authorization(p["pr"])
        if not m or m["id"] != p["merge"] or self._merge_print(am, m) != req["fingerprint"]:
            voice_auth.refuse(conn, req, f"PR #{p['pr']} changed or was re-reviewed since it was read out")
        try:
            live = am.pr_info(p["pr"])
        except RuntimeError as e:
            voice_auth.refuse(conn, req, f"couldn't check PR #{p['pr']} on GitHub ({e})")
        if (live["state"] != "OPEN" or live["headRefOid"] != p["head"] or live["baseRefName"] != p["base"]
                or not p["base_sha"] or live["baseRefOid"] != p["base_sha"]):
            # What the review approved and the owner heard: this commit, into this branch.
            voice_auth.refuse(conn, req, f"PR #{p['pr']} is no longer open at the reviewed commit "
                                         f"{p['head'][:7]} into {p['base']}")
        try:   # compared again with the stored run, inside the transaction that records it
            m = am.authorize(p["pr"], p["head"], p["base"], "voice", run=p["merge"],
                             review_task=p["review_task"], base_sha=p["base_sha"])
        except ValueError as e:
            voice_auth.refuse(conn, req, str(e))
        voice_auth.record(self.cfg, conn, req, f"merge of PR #{m['pr']} \"{m['title']}\" at reviewed commit "
                                               f"{p['head'][:7]} into {p['base']}.")
        return {"pr": m["pr"], "state": m["state"], "authorized_commit": p["head"][:7],
                "note": "Echo merges it when GitHub's checks pass; echo_briefing shows the result. "
                        "restart_echo then makes it live."}

    def _confirm_restart(self, conn, req) -> dict:
        from . import activation
        p = activation.plan(self.cfg, update=req["payload"]["update"])
        if voice_auth.fingerprint("restart", *activation.print_of(p)) != req["fingerprint"]:
            voice_auth.refuse(conn, req, "Echo's checkout or main moved since the restart was read out")
        rid = activation.request(self.cfg, conn, "voice", p)
        voice_auth.record(self.cfg, conn, req, "restart of Echo's daemon"
                          + (f", bringing it from commit {p['running'][:7]} to {p['activates'][:7]}."
                             if p["activates"] != p["running"] else f" on commit {p['head'][:7]}."))
        return {"restart": rid, "state": "pending",
                "note": "Echo acts on it within seconds and is away for under a minute. Then "
                        "echo_briefing shows what is running under 'echo'."}

    def review_and_merge_pr(self, pr: int, author: str | None = None, extra_round: bool = False) -> str:
        self._voice()
        with closing(db.connect(self.cfg.db_path)) as conn:
            am = self._automerge(conn)
            mid = am.request(int(pr), source="voice", author_agent=author, extra_round=bool(extra_round))
            m = conn.execute("SELECT * FROM merges WHERE id=?", (mid,)).fetchone()
        return json.dumps({"pr": m["pr"], "state": m["state"], "review_task": m["review_task"],
                           **({"reason": m["detail"]} if m["state"] == "needs_owner" else {})})

    def remember_for_echo(self, note: str, pin: bool = False) -> str:
        with closing(db.connect(self.cfg.db_path)) as conn:
            nid = db.add_note(conn, note, source="voice", pinned=bool(pin))
        return json.dumps({"saved": nid, "pinned": bool(pin)})

    def _wait_answer(self, conv: int, wait: float) -> str:
        """Wait for the newest turn of conversation `conv` (its first task's id)."""
        end = time.time() + wait
        with closing(db.connect(self.cfg.db_path)) as conn:
            while True:
                t = db.latest_in_chain(conn, conv)
                # An out-of-turns consult is followed at once by a wrap-up turn; wait for that.
                wrapping = (t["source"] == "voice-consult" and t["status"] == "failed"
                            and (t["error"] or "").endswith("error_max_turns")
                            and time.time() - (t["finished_at"] or 0) < 15)
                if (t["status"] in db.TERMINAL and not wrapping) or time.time() >= end:
                    break
                time.sleep(1)
        if t["status"] not in db.TERMINAL or wrapping:
            return json.dumps({"conversation": conv, "status": "still thinking",
                               "next": f"call claude_answer with conversation {conv} in a moment"})
        if t["status"] not in ("done", "needs_decision") or not (t["result_summary"] or t["result_text"]):
            return json.dumps({"conversation": conv, "status": t["status"],
                               "problem": t["error"] or t["result_summary"]})
        # needs_decision just means the answer ends with a question for the owner.
        return json.dumps({"conversation": conv, "answer": t["result_summary"] or t["result_text"],
                           "continue": f"pass conversation {conv} to ask a follow-up"})

    def ask_claude(self, question: str, about: str | None = None, conversation: int | None = None,
                   depth: str = "quick", model: str | None = None, agent: str | None = None,
                   image_ids: list | None = None) -> str:
        v = self._voice()
        # Either agent can answer (the read-only role is the same for both); Claude by default.
        default = v.get("consult_agent", "claude")

        def may_answer(name):
            if name != default and name not in v.get("agents", []):
                raise ValueError(f"agent '{name}' is not allowed by voice")
        if not conversation:
            agent = agent or default
            may_answer(agent)
            self.cfg.validate_model(agent, model, None)
        turns = v.get("consult_max_turns", 40) if depth == "thorough" else v.get("consult_quick_turns", 10)
        timeout = v.get("consult_timeout_seconds", 600)
        # With [budgets], depth picks a class (consult_budgets); out of turns or time, the same
        # task resumes once without tools to answer (report recovery) instead of a wrap-up task.
        cname = (v.get("consult_budgets") or {}).get("thorough" if depth == "thorough" else "quick")
        sized = task_budget.resolve(self.cfg, "read_only", cname) if cname else {}
        if sized:
            turns, timeout = sized["max_turns"], sized["timeout_seconds"]
        # An omitted project means "the conversation's own" (or the game, for a new question); an
        # explicit one that differs from the conversation's is refused, never silently ignored.
        workspace = v.get("consult_workspaces", {}).get(about or "force")
        if not workspace:
            raise ValueError(f"about must be one of: {', '.join(v.get('consult_workspaces', {}))}")
        if not question.strip():
            raise ValueError("question is empty")
        # Admission under the same lock as the queueing tools (daily and runaway guards);
        # released before waiting for the answer.
        with self._admission, closing(db.connect(self.cfg.db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_caps(conn, v, consult=True)
            if conversation:
                root = db.get(conn, int(conversation))
                if not root or root["source"] != "voice-consult" or root["parent_id"]:
                    raise ValueError(f"#{conversation} is not an ask_claude conversation")
                if about and root["workspace"] != workspace:
                    mine = next((k for k, w in v.get("consult_workspaces", {}).items()
                                 if w == root["workspace"]), root["workspace"])
                    raise ValueError(f"conversation #{conversation} is about {mine}, not {about}; nothing was "
                                     f"asked. Leave about out to continue it, or ask without conversation "
                                     f"to start a new {about} question")
                parent = db.latest_in_chain(conn, root["id"])
                # The conversation keeps its agent, whatever this call names: it is that agent
                # that has to be allowed now, and whose models apply.
                may_answer(parent["agent"])
                self.cfg.validate_model(parent["agent"], model, None)
                step_id = db.create_followup(
                    conn, parent, question, source="voice-consult", max_turns=turns, model=model,
                    limits=sized or None, image_ids=image_ids,
                    objective=VOICE_NOTE + "The owner follows up. Same rules as before: look at "
                    "the real files as needed, change nothing, and put a spoken answer in the "
                    "echo-report summary.\n\n" + question.strip())
                tid = root["id"]
            else:
                self.cfg.validate_task(agent, workspace, "read_only")
                tid = db.create_task(
                    conn, objective=VOICE_NOTE + CONSULT_NOTE + question.strip(), agent=agent,
                    workspace=workspace, profile="read_only", max_attempts=1,
                    timeout_seconds=timeout, max_turns=turns, source="voice-consult", model=model,
                    budget=sized.get("budget"), total_turns=sized.get("total_turns"), image_ids=image_ids)
                step_id = tid
            image_receipts = images.task_receipts(self.cfg, conn, step_id)
            conn.execute("COMMIT")
        result = json.loads(self._wait_answer(tid, v.get("consult_wait_seconds", 50)))
        return json.dumps(dict(result, queued=step_id, images=image_receipts))

    def claude_answer(self, conversation: int) -> str:
        v = self._voice()
        with closing(db.connect(self.cfg.db_path)) as conn:
            t = db.get(conn, int(conversation))
        if not t or t["source"] != "voice-consult" or t["parent_id"]:
            raise ValueError(f"#{conversation} is not an ask_claude conversation")
        return self._wait_answer(t["id"], v.get("consult_wait_seconds", 50))

    # ---- task queue (voice) -------------------------------------------------
    def _voice(self) -> dict:
        v = self.cfg.raw.get("mcp", {}).get("voice", {})
        if not v.get("enabled"):
            raise ValueError("starting tasks by voice is turned off in echo.toml [mcp.voice]")
        return v

    def _check_caps(self, conn, v: dict, consult: bool = False) -> None:
        """Voice volume guards: an optional daily cap and the runaway-loop guard. There is no cap on
        how many voice tasks may be queued or running at once (removed Dec 8, 2026, at the owner's
        request): genuine conflicts are coordinated by claims, staging copies and resource leases,
        and work that conflicts waits for them instead of being refused."""
        kind = ("source = 'voice-consult'" if consult else
                "source IN ('voice', 'voice-reply', 'voice-child')")

        def count(since):
            n = conn.execute(f"SELECT COUNT(*) FROM tasks WHERE {kind} AND created_at > ?", (since,)).fetchone()[0]
            if not consult:   # every voice clarification once (a deferred one's step has source voice-steer)
                n += conn.execute("SELECT COUNT(*) FROM steering WHERE source='voice-steer' AND created_at > ?",
                                  (since,)).fetchone()[0]
            return n
        cap = v.get("consults_per_day", 40) if consult else v.get("max_per_day", 10)
        today = count(time.time() - 86400)
        # Voice tasks and replies have no daily cap unless max_per_day is set; ask_claude keeps its own.
        daily = cap if consult else v.get("max_per_day")
        if daily and today >= daily:
            what = "ask_claude" if consult else "voice task"
            raise ValueError(f"daily {what} limit reached ({today} in the last 24 hours)")
        # Runaway guard: far more instructions in a few minutes than anyone speaks means a loop
        # (an assistant re-calling the tool), not the owner. Short window, so it clears quickly.
        window, burst = v.get("burst_window_seconds", 600), v.get("max_per_burst", 15)
        if burst and not consult:
            recent = count(time.time() - window)
            if recent >= burst:
                raise ValueError(f"{recent} voice instructions in the last {window // 60} minutes "
                                 f"(runaway guard, limit {burst}); this looks like a repeating loop. "
                                 "Wait a few minutes, or use echoctl at the Mac")

    def start_echo_task(self, objective: str, workspace: str = "force_hq",
                        profile: str = "read_only", agent: str = "claude",
                        skill: str | None = None, model: str | None = None,
                        effort: str | None = None, budget: str | None = None, fresh: bool = False,
                        outcomes: list | None = None, dependencies: list | None = None,
                        research_children: list | None = None, image_ids: list | None = None) -> str:
        v = self._voice()
        if not objective.strip():
            raise ValueError("objective is empty")
        sized = self._sized(profile, budget)
        if agent not in v.get("agents", []):
            raise ValueError(f"agent '{agent}' is not allowed by voice")
        if f"{workspace}:{profile}" not in v.get("allowed", []):
            raise ValueError(f"'{profile}' in '{workspace}' is not allowed by voice; allowed: "
                             + ", ".join(v.get("allowed", [])))
        self.cfg.validate_task(agent, workspace, profile)
        self.cfg.validate_model(agent, model, effort)
        if skill and skill not in discover_skills(self.cfg.workspace(workspace)):
            raise ValueError(f"no skill '{skill}' in {workspace}")
        limits = self.cfg.limits(profile)
        if research_children is not None:
            from . import coordination, delegation
            research_workspace, research_profile = coordination.research_pair(self.cfg, workspace)
            if f'{research_workspace}:{research_profile}' not in v.get('allowed', []):
                raise ValueError('research mapping is not allowed by voice')
        children = []
        with closing(db.connect(self.cfg.db_path)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._check_caps(conn, v)
            tid = db.create_task(
                conn, objective=VOICE_NOTE + objective.strip(), agent=agent, workspace=workspace,
                profile=profile, skill=skill or None,   # infra retries as from the Mac (echoctl submit)
                max_attempts=self.cfg.daemon.get("default_max_attempts", 2),
                timeout_seconds=sized.get("timeout_seconds") or limits.get("timeout_seconds", v.get("timeout_seconds", 900)),
                max_turns=sized.get("max_turns") or limits.get("max_turns", v.get("max_turns", 40)),
                source="voice", model=model, effort=effort,
                budget=sized.get("budget"), total_turns=sized.get("total_turns"), outcomes=outcomes, dependencies=dependencies, image_ids=image_ids)
            if research_children is not None:
                children = delegation.reserve(self.cfg, conn, tid, research_children,
                                              check=lambda c: self._check_caps(c, v))
            image_receipts = images.task_receipts(self.cfg, conn, tid)
            conn.execute('COMMIT')
        return json.dumps({"images": image_receipts, "queued": tid, "agent": agent, "workspace": workspace,
                           "research_children": children,
                           "profile": profile, "model": model or "default",
                           "effort": effort or "default",
                           **({"budget": f"{sized['budget']}: {sized['max_turns']} turns, extendable to "
                                         f"{sized['total_turns']} turns / {sized['timeout_seconds'] // 60} min"}
                              if sized else {}),
                           "note": "Runs in the background; "
                           f"check with echo_task {tid}. The owner gets a Mac notification when it ends."})

    def _sized(self, profile: str, name: str | None) -> dict:
        """budget.resolve for a voice task: {} without [budgets] (then [mcp.voice] limits apply)."""
        sized = task_budget.resolve(self.cfg, profile, name or None)
        if name and not sized:
            raise ValueError("budgets aren't configured in echo.toml; leave budget out")
        return sized

    def reply_to_echo_task(self, id: int, text: str, model: str | None = None,
                           effort: str | None = None, budget: str | None = None,
                           fresh: bool = False, image_ids: list | None = None) -> str:
        v = self._voice()
        if fresh:
            # Use the ordinary new-task path and its caps/validation. Never clear
            # holds, inherit an approval, or attach a session/dependency to the old root.
            with closing(db.connect(self.cfg.db_path)) as conn:
                first = db.get(conn, int(id))
                if not first:
                    raise ValueError(f"no task #{id}")
                parent = db.reply_target(conn, first['id'])
                inherited = parent['budget'] if parent['budget'] in task_budget.names(self.cfg) else None
            # reply_to_echo_task already holds _admission; call the class method
            # without reacquiring the non-reentrant instance wrapper.
            result = json.loads(Tools.start_echo_task(
                self, text, workspace=parent['workspace'], profile=parent['profile'], agent=parent['agent'],
                skill=parent['skill'], model=model or parent['model'], effort=effort or parent['effort'],
                budget=budget or inherited, fresh=True, image_ids=image_ids))
            result['separate_from'] = parent['id']
            result['note'] += ' Earlier work is unchanged; reply without fresh to continue it.'
            return json.dumps(result)
        with closing(db.connect(self.cfg.db_path)) as conn:
            first = db.get(conn, int(id))
            if not first:
                raise ValueError(f"no task #{id}")
            # Target selection and insertion are one write transaction, serialized with the
            # daemon's automatic continuations: a reply never becomes a sibling of one.
            conn.execute("BEGIN IMMEDIATE")
            try:
                tid, parent = self._reply(conn, v, first, text, model, effort, budget, image_ids)
                image_receipts = images.task_receipts(self.cfg, conn, tid)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            waits = []
            t = db.get(conn, tid)
            while t["depends_on"]:
                t = db.get(conn, t["depends_on"])
                if t["status"] in db.TERMINAL:
                    break
                waits.append(f"#{t['id']} ({t['status']})")
            mine = db.get(conn, tid)
        return json.dumps({"images": image_receipts, "queued": tid, "continues": parent["id"],
                           "steps_ahead": len(waits), "agent": mine["agent"], "workspace": mine["workspace"],
                           "profile": mine["profile"],
                           "note": (f"waits for {', '.join(reversed(waits))} to finish, then continues the same "
                                    "conversation" if waits else
                                    "starts as soon as Echo admits it; it waits only if conflicting files, "
                                    "Unity or publishing are in use")})

    def _reply(self, conn, v, first, text, model, effort, budget, image_ids=None):
        """Select the reply's target and queue it; the caller holds the write transaction."""
        parent = db.reply_target(conn, first["id"])  # queue behind the newest live step
        if f"{parent['workspace']}:{parent['profile']}" not in v.get("allowed", []):
            raise ValueError(f"task #{first['id']} uses '{parent['profile']}' in "
                             f"'{parent['workspace']}', which voice may not resume")
        # The reply runs the conversation's own agent: it has to be one voice may use now
        # (checked before anything is queued or a safety stop is cleared). The agent that
        # answers questions (consult_agent) counts for exactly that: a read-only ask_claude
        # conversation. It is no way to resume any other task of that agent's.
        usable = set(v.get("agents", []))
        if db.root_of(conn, parent)["source"] == "voice-consult" and parent["profile"] == "read_only":
            usable.add(v.get("consult_agent", "claude"))
        if parent["agent"] not in usable:
            raise ValueError(f"task #{first['id']} runs on '{parent['agent']}', which voice may not use")
        self.cfg.validate_model(parent["agent"], model, effort)
        # A correction queues behind a live step (create_followup's depends_on).
        self._check_caps(conn, v)
        limits = self.cfg.limits(parent["profile"])
        # A new instruction is a new objective: a fresh budget of the class asked for, else
        # the class the workstream used (if it is still configured), else the profile's.
        # Only an explicit budget is refused when [budgets] is gone; an inherited one is
        # ignored, and the reply gets the old voice limits.
        inherited = parent["budget"] if parent["budget"] in task_budget.names(self.cfg) else None
        sized = self._sized(parent["profile"], budget or inherited) or {
            "budget": None, "total_turns": None,   # not the parent's stale class name either
            "max_turns": limits.get("max_turns", v.get("max_turns", 40)),
            "timeout_seconds": limits.get("timeout_seconds", v.get("timeout_seconds", 900))}
        db.clear_holds(conn, first["id"])  # the owner has responded to a safety stop
        tid = db.create_followup(conn, parent, VOICE_NOTE + text, source="voice-reply",
                                 max_turns=limits.get("max_turns", v.get("max_turns", 40)),
                                 timeout_seconds=limits.get("timeout_seconds", v.get("timeout_seconds", 900)),
                                 model=model, effort=effort, limits=sized or None, image_ids=image_ids)
        return tid, parent

    def steer_echo_task(self, id: int, text: str) -> str:
        from . import steering
        v = self._voice()
        with closing(db.connect(self.cfg.db_path)) as conn:
            first = db.get(conn, int(id))
            if not first:
                raise ValueError(f"no task #{id}")
            conn.execute("BEGIN IMMEDIATE")
            try:
                target = db.reply_target(conn, first["id"])
                if f"{target['workspace']}:{target['profile']}" not in v.get("allowed", []):
                    raise ValueError(f"task #{first['id']} uses '{target['profile']}' in "
                                     f"'{target['workspace']}', which voice may not steer")
                if target["agent"] not in v.get("agents", []):
                    raise ValueError(f"task #{first['id']} runs on '{target['agent']}', which voice may not use")
                self._check_caps(conn, v)   # runaway guard: a deferred message becomes a step
                receipt = steering.steer(self.cfg, conn, first["id"], text, source="voice-steer",
                                         objective_prefix=VOICE_NOTE)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return json.dumps(receipt)

    def cancel_echo_task(self, id: int) -> str:
        with closing(db.connect(self.cfg.db_path)) as conn:
            db.request_cancel(conn, int(id), source="voice")
        return json.dumps({"cancel_requested": int(id)})

    def reserve_echo_research_children(self, parent_id: int, children: list) -> str:
        from . import coordination, delegation
        voice = self._voice()
        with closing(db.connect(self.cfg.db_path)) as conn:
            parent = db.get(conn, parent_id)
            if not parent or parent['agent'] not in voice.get('agents', []):
                raise ValueError('parent agent is not allowed by voice')
            workspace, profile = coordination.research_pair(self.cfg, parent['workspace'])
            for pair in (f"{parent['workspace']}:{parent['profile']}", f'{workspace}:{profile}'):
                if pair not in voice.get('allowed', []):
                    raise ValueError(f'{pair} is not allowed by voice')
            ids = delegation.reserve(self.cfg, conn, parent_id, children,
                                     check=lambda c: self._check_caps(c, voice))
            return json.dumps({'parent': parent_id, 'children': ids,
                               'reservations': delegation.ledger(conn, parent_id)})

    def start_research_first(self, objective: str, workspace: str = "force_dev", agent: str = "claude",
                             continue_task: int | None = None, model: str | None = None,
                             effort: str | None = None, fresh: bool = False,
                             research_budget: str | None = None, budget: str | None = None) -> str:
        from . import coordination
        v = self._voice()
        if not objective.strip():
            raise ValueError("objective is empty")
        if fresh and continue_task is not None:
            raise ValueError('choose fresh or continue_task, not both')
        if agent not in v.get("agents", []):
            raise ValueError(f"agent '{agent}' is not allowed by voice")
        profile = coordination.default_profile(self.cfg, workspace)
        rws, rprof = coordination.research_pair(self.cfg, workspace)
        for pair in (f"{workspace}:{profile}", f"{rws}:{rprof}"):
            if pair not in v.get("allowed", []):
                raise ValueError(f"'{pair}' is not allowed by voice")

        def limits(prof):
            lim = self.cfg.limits(prof)
            return {"timeout_seconds": lim.get("timeout_seconds", v.get("timeout_seconds", 900)),
                    "max_turns": lim.get("max_turns", v.get("max_turns", 40))}
        with closing(db.connect(self.cfg.db_path)) as conn:
            self._check_caps(conn, v)
            rid, eid = coordination.research_first(
                self.cfg, conn, objective=VOICE_NOTE + objective.strip(), agent=agent, workspace=workspace,
                profile=profile, source="voice", research_limits=limits(rprof), edit_limits=limits(profile),
                model=model, effort=effort, continue_task=continue_task,
                max_attempts=self.cfg.daemon.get("default_max_attempts", 2),
                research_budget=research_budget, edit_budget=budget,
                check=lambda c: self._check_caps(c, v))   # room for the edit too, or nothing is queued
        return json.dumps({"research": rid, "edit": eid, "note": f"Research #{rid} starts now (read-only); "
                           f"edit #{eid} runs after it with its findings."})

    def hand_off_echo_claims(self, from_task: int, paths: list, to_task: int | None = None) -> str:
        from . import coordination
        if isinstance(paths, str):
            paths = [paths]
        with closing(db.connect(self.cfg.db_path)) as conn:
            r = coordination.handoff(self.cfg, conn, int(from_task), [str(p) for p in paths],
                                     int(to_task) if to_task is not None else None, by="voice")
        return json.dumps({"handed_off": r["paths"], "from": r["from"], "to": r["to"] or "nobody (free)"})


def handle_rpc(tools: Tools, msg: dict) -> dict | None:
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:  # notification, e.g. notifications/initialized
        return None
    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return ok({"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "echo", "version": "0.3.0"},
                   "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        fn = getattr(tools, name, None) if name in {t["name"] for t in TOOLS} else None
        if fn is None:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        # Unknown attachment inputs must never be silently acknowledged as queued.
        try:
            if not isinstance(args, dict):
                raise ValueError('tool arguments must be an object')
            extra = sorted(set(args) - set(inspect.signature(fn).parameters))
            rejected = extra if name == 'import_echo_image' else [
                key for key in extra
                if re.sub(r'[^a-z0-9]', '', key.lower()).startswith(_ATTACHMENT_ARGUMENT_PREFIXES)]
            if rejected:
                raise ValueError('unexpected arguments: ' + ', '.join(rejected) +
                                 '; use import_echo_image and image_ids for selected image references')
            routing = [key for key in extra if re.sub(r'[^a-z0-9]', '', key.lower()) in _ROUTING_ARGUMENTS]
            if routing:
                raise ValueError(f"{name} does not take {', '.join(routing)}; nothing was queued or changed. "
                                 + ("To run work in another workspace, profile or agent, use start_echo_task "
                                    "with the settings you want (and the earlier task's findings in the objective)."
                                    if name == 'reply_to_echo_task' else "Leave it out, or use the tool that takes it."))
            if extra:
                log.debug("tool %s: ignoring unexpected arguments %s", name, extra)
                args = {key: value for key, value in args.items() if key not in extra}
            text, is_error = fn(**args), False
        except Exception as e:  # tool errors go back to the caller
            text, is_error = f"Error: {e}", True
        # Do not log argument values: filenames, labels and unsupported transfer inputs
        # can contain private data. The authenticated caller still gets the full error.
        log.info("tool %s -> %s chars%s", name, len(text), " [error]" if is_error else "")
        return ok({"content": [{"type": "text", "text": text}], "isError": is_error})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def make_handler(cfg: Config):
    token = token_for(cfg)
    if not _TOKEN_RE.fullmatch(token):   # token_for guarantees this; never serve with a weak secret
        raise TokenError("MCP token is missing or too short")
    tools = Tools(cfg)

    class Handler(BaseHTTPRequestHandler):
        server_version = "echo-mcp/0.2"

        def log_message(self, fmt, *args):  # route through logging, never log the path token
            log.debug("%s %s", self.command, re.sub(r"/mcp/[^/?]+", "/mcp/<token>", self.path))

        def _authorized(self) -> bool:
            # Both forms compare in constant time, as bytes: compare_digest refuses non-ASCII
            # str, and a non-ASCII path or header must be a plain 401, not a handler error.
            path = self.path.split("?", 1)[0].rstrip("/")
            if path.startswith("/mcp/"):
                return _same_secret(path[len("/mcp/"):], token)
            auth = self.headers.get("Authorization", "")
            return path == "/mcp" and _same_secret(auth, f"Bearer {token}")

        def _send(self, code: int, body: dict | list | None = None):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/healthz":
                from .qmd_health import health
                state = health(cfg)
                # Public liveness endpoint: no paths, errors or revision details.
                return self._send(200, {"ok": True, "wiki_index": state.get('status', 'unknown')})
            self._send(405 if self._authorized() else 401)

        def do_DELETE(self):
            self._send(405 if self._authorized() else 401)

        def do_POST(self):
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            try:
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"null")
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32700, "message": "parse error"}})
            msgs = payload if isinstance(payload, list) else [payload]
            replies = [r for r in (handle_rpc(tools, m) for m in msgs if isinstance(m, dict)) if r]
            if not replies:
                return self._send(202)
            self._send(200, replies if isinstance(payload, list) else replies[0])

    return Handler


def serve(cfg: Config) -> ThreadingHTTPServer:
    m = cfg.raw.get("mcp", {})
    server = ThreadingHTTPServer((m.get("bind", "127.0.0.1"), m.get("port", 8770)), make_handler(cfg))
    server.daemon_threads = True
    return server


def start_in_background(cfg: Config) -> ThreadingHTTPServer | None:
    try:
        server = serve(cfg)
    except OSError as e:
        log.error("MCP endpoint not started: %s", e)
        return None
    threading.Thread(target=server.serve_forever, name="echo-mcp", daemon=True).start()
    log.info("MCP endpoint on http://%s:%s/mcp", *server.server_address)
    return server
