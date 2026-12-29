"""Task budgets: how much work a task may do, kept apart from what it may touch.

Permission profiles decide reach (tools, sandbox, approvals). Budget classes
([budgets.classes.*] in echo.toml) decide size: the first run's turn allowance,
a total for the task across retries, extensions and report recovery, and a total
of active minutes. A turn count is a resource control, never a security boundary:
choosing a bigger budget changes no tool, sandbox, approval or profile, and a
continuation never carries an owner approval forward.

The ledger is the task row. Daemon-made continuations (an extension or a report
recovery) relaunch the same row, resuming its session, so every launch is charged
to one total. A new owner instruction (echoctl answer, reply_to_echo_task) is a
new objective and gets a fresh budget; automerge fix steps are new rows too, and
their number stays bounded by [automerge].max_rounds.

When a run hits its turn allowance:
- progress observed in its log (new results in recent turns, no loop signals) and
  room left -> a bounded extension (at most max_extensions, each at most half the
  first allowance), resuming the same session;
- otherwise, or when time runs out -> one report recovery: the session resumes
  with tools denied and reserve_turns turns, so the owner gets a report instead of
  a bare "hit limit".

The Tracker reads the agent's JSONL log (while it runs, and again at the end) for
live activity and for conservative loop signals. With loop_action = "observe"
(the pilot default) a signal only refuses an automatic extension; "stop" also
ends the run early and goes straight to report recovery."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, deque
from pathlib import Path

# Claude's text for a tool call its permission settings refused.
DENIAL = re.compile(r"Permission to use \S+ (?:has been|was) denied|haven't granted|"
                    r"requested permissions? to use", re.I)
# Report recovery runs without tools: deny rules only ever narrow what a profile allows.
RECOVERY_DENY = ["Bash", "Read", "Glob", "Grep", "Edit", "Write", "NotebookEdit", "WebFetch",
                 "WebSearch", "Agent", "Task", "TodoWrite", "Skill"]

WINDOW = 10          # recent turns looked at for progress and repeats
REPEAT = 3           # the same call with the same result this often within WINDOW = a loop
ERROR_STREAK = 5     # tool errors in a row
STALL = 10           # turns in a row without a new result
MIN_EVIDENCE = 2     # turns with new results within WINDOW needed for an extension
MIN_RECOVERY_SECONDS = 10   # less time than this left: no report recovery (it couldn't answer)


# ------------------------------------------------------------------ config
def conf(cfg) -> dict | None:
    """[budgets], or None when it isn't configured (tasks then keep the old per-run limits)."""
    b = cfg.raw.get("budgets")
    return b if b and b.get("classes") else None


def names(cfg) -> list[str]:
    return list((conf(cfg) or {}).get("classes", {}))


def reserve_turns(cfg) -> int:
    return int((conf(cfg) or {}).get("reserve_turns", 3))


def recovery_seconds(cfg) -> float:
    return float((conf(cfg) or {}).get("recovery_minutes", 5)) * 60


def hard_limits(cfg) -> tuple[int, int]:
    b = conf(cfg) or {}
    return int(b.get("hard_max_turns", 400)), int(float(b.get("hard_max_minutes", 120)) * 60)


def class_conf(cfg, name: str) -> dict:
    return (conf(cfg) or {}).get("classes", {}).get(name, {})


def max_extensions(cfg, name: str) -> int:
    return int(class_conf(cfg, name).get("max_extensions", (conf(cfg) or {}).get("max_extensions", 2)))


def max_auto_continuations(cfg) -> int:
    """Automatic continuations per instruction after a productive turn or time stop. The
    code default is 0 (off): removing the [budgets] key switches the feature off."""
    try:
        return max(0, int((conf(cfg) or {}).get("max_auto_continuations", 0)))
    except (TypeError, ValueError):
        return 0


def resolve(cfg, profile: str, name: str | None = None, turns: int | None = None,
            timeout: int | None = None) -> dict:
    """Row fields for a new task (budget, max_turns = first-run allowance, total_turns,
    timeout_seconds = total active seconds), or {} without [budgets]. Explicit turns or
    timeout (echoctl --max-turns/--timeout) override the class, within the hard limits."""
    b = conf(cfg)
    if not b:
        return {}
    name = name or cfg.profile(profile).get("budget") or b.get("default")
    if name not in b["classes"]:
        raise ValueError(f"unknown budget '{name}'; choose from {', '.join(b['classes'])}")
    cls = b["classes"][name]
    hard_turns, hard_secs = hard_limits(cfg)
    reserve = reserve_turns(cfg)
    first = int(turns or cls["turns"])
    total = min(max(int(cls["max_turns"]), first + reserve), hard_turns)
    first = max(1, min(first, total - reserve))
    secs = min(int(timeout or float(cls["max_minutes"]) * 60), hard_secs)
    return {"budget": name, "max_turns": first, "total_turns": total, "timeout_seconds": max(1, secs)}


def check(cfg) -> list[str]:
    """Config problems in [budgets] (part of Config.check / echoctl doctor)."""
    b = cfg.raw.get("budgets")
    if not b:
        return []
    out = []
    classes = b.get("classes") or {}
    if not classes:
        return ["budgets has no classes"]
    hard_turns, hard_secs = hard_limits(cfg)
    reserve = reserve_turns(cfg)
    if b.get("default") and b["default"] not in classes:
        out.append(f"budgets.default names unknown class '{b['default']}'")
    if b.get("loop_action", "observe") not in ("observe", "stop"):
        out.append("budgets.loop_action must be observe or stop")
    auto = b.get("max_auto_continuations", 0)
    if type(auto) is not int or not 0 <= auto <= 5:
        out.append("budgets.max_auto_continuations must be an integer from 0 to 5")
    for name, c in classes.items():
        try:
            turns, total, mins = int(c["turns"]), int(c["max_turns"]), float(c["max_minutes"])
        except (KeyError, TypeError, ValueError):
            out.append(f"budgets.classes.{name} needs turns, max_turns and max_minutes")
            continue
        if turns < 1 or turns + reserve > total:
            out.append(f"budgets.classes.{name}: turns + reserve_turns must fit in max_turns")
        if total > hard_turns or mins * 60 > hard_secs:
            out.append(f"budgets.classes.{name} exceeds the hard limits")
        if mins * 60 < 2 * recovery_seconds(cfg):
            # Works (the reserve shrinks to half the total), but a class should be sized so
            # its report keeps the full recovery_minutes.
            out.append(f"budgets.classes.{name}: max_minutes should be at least twice recovery_minutes")
    for pname, prof in cfg.raw.get("profiles", {}).items():
        if prof.get("budget") and prof["budget"] not in classes:
            out.append(f"profiles.{pname}.budget names unknown class '{prof['budget']}'")
    voice = cfg.raw.get("mcp", {}).get("voice", {})
    for depth, cname in (voice.get("consult_budgets") or {}).items():
        if cname not in classes:
            out.append(f"mcp.voice.consult_budgets.{depth} names unknown class '{cname}'")
    rb = cfg.raw.get("automerge", {}).get("review_budget")
    if rb and rb not in classes:
        out.append(f"automerge.review_budget names unknown class '{rb}'")
    return out


# ------------------------------------------------------------------ ledger
def turns_left(t) -> int:
    return (t["total_turns"] or 0) - (t["turns_used"] or 0)


def seconds_left(t) -> float:
    return t["timeout_seconds"] - (t["active_seconds"] or 0)


def reserve_seconds(cfg, t) -> float:
    """Time kept back from the task's total for its report recovery: recovery_minutes, but
    never more than half the total, so a short explicit --timeout still leaves working time
    (a 60 s task works 30 s and keeps 30 s to report)."""
    return min(recovery_seconds(cfg), t["timeout_seconds"] / 2)


def can_recover(cfg, t) -> bool:
    """Is anything left for a report recovery (turns, and time to answer: 10 s, or half the
    reserve when a short task's reserve is smaller than that)?"""
    need = min(MIN_RECOVERY_SECONDS, reserve_seconds(cfg, t) / 2)
    return turns_left(t) >= 1 and seconds_left(t) >= need


def launch_limits(cfg, t) -> tuple[int, float] | None:
    """(turn allowance, seconds) for the row's next launch, or None when its budget is spent.
    Ordinary runs leave the report reserve (turns and time) untouched; a recovery (or a
    retry of one) gets at most the reserve and never more than the totals have left."""
    reserve, rec = reserve_turns(cfg), recovery_seconds(cfg)
    if t["phase"] == "recovery":
        if not can_recover(cfg, t):
            return None
        return min(reserve, turns_left(t)), min(rec, seconds_left(t))
    allowance = min(t["next_turns"] or t["max_turns"] or 1, turns_left(t) - reserve)
    window = seconds_left(t) - reserve_seconds(cfg, t)
    if allowance < 1 or window <= 0:
        return None
    return allowance, window


def extension(cfg, t, tracker: "Tracker") -> tuple[int, str]:
    """(extra turns, reason) for a run that hit its allowance; 0 turns = refused, and why."""
    if t["phase"] == "recovery":
        return 0, "it was already the report recovery"
    k = max_extensions(cfg, t["budget"])
    if (t["extensions"] or 0) >= k:
        return 0, f"it already had {k} extension(s)"
    if tracker.signals():
        return 0, "; ".join(tracker.signals())
    if not tracker.progressing():
        return 0, f"no new results in its last {min(WINDOW, tracker.turns)} turns"
    size = int(class_conf(cfg, t["budget"]).get("extension_turns") or max(1, (t["max_turns"] or 2) // 2))
    room = turns_left(t) - reserve_turns(cfg)
    turns = min(size, room)
    if turns < max(1, size // 4):
        return 0, f"only {max(room, 0)} turns left in its total of {t['total_turns']}"
    if seconds_left(t) - reserve_seconds(cfg, t) < 60:
        return 0, "its active-time total is nearly spent"
    return turns, f"{tracker.recent_evidence()} of its last {min(WINDOW, tracker.turns)} turns found new results"


def _mins(s) -> str:
    return f"{(s or 0) / 60:.0f}"


def extension_note(cfg, t, turns: int, reason: str) -> str:
    k = (t["extensions"] or 0) + 1
    return "\n".join([
        f"Echo extended your budget: {turns} more turns (extension {k} of "
        f"{max_extensions(cfg, t['budget'])}), because your last run was still making progress "
        f"({reason}). Used so far: {t['turns_used']} of {t['total_turns']} turns, "
        f"{_mins(t['active_seconds'])} of {_mins(t['timeout_seconds'])} active minutes.",
        "First write a short checkpoint in your reply (3-6 lines: findings so far with evidence, "
        "what is left, the next bounded step). Then continue the original objective. Batch "
        "independent reads, searches and checks into one response. Finish within these turns, "
        "keeping the last two or three for verification and your echo-report. Same workspace, "
        "permission profile and limits as before; any earlier owner approval does not carry over.",
    ])


def recovery_note(cfg, t, why: str, refused: str | None = None) -> str:
    used = (f"Used: {t['turns_used']} of {t['total_turns']} turns, {_mins(t['active_seconds'])} "
            f"of {_mins(t['timeout_seconds'])} active minutes.")
    lead = f"Echo report recovery: your run {why}"
    if refused:
        lead += f", and Echo did not extend it ({refused})"
    if t["source"] == "voice-consult":
        return (f"{lead}. {used} Tools are turned off now: answer from what you found so far, saying "
                "what you could not check, as a spoken answer in the echo-report summary with "
                "status done.")
    return "\n".join([
        f"{lead}. {used}",
        "Tools are turned off for this step. Write your report now from what you already have: "
        "what you found or changed (with evidence), what is unfinished or unverified, and the next "
        "bounded step. End with the echo-report block. Use status \"done\" only if the objective "
        "is actually met and verified; otherwise \"failed\" (remaining work in the summary) or "
        "\"needs_decision\" (choices for the owner in questions).",
    ])


def auto_continue_note(t, n: int, cap: int, why: str, tracker: "Tracker") -> str:
    """Objective of an automatic continuation: a new step resuming t's session."""
    saved = json.dumps({"agent_checkpoint": tracker.checkpoint or None,
                        "last_text": tracker.last_text}, ensure_ascii=False)[:4000]
    return "\n".join([
        f"Echo automatic continuation {n} of {cap}: your earlier step #{t['id']} {why} while "
        f"still making progress ({tracker.recent_evidence()} of its last {min(WINDOW, tracker.units)} "
        f"{'commands' if tracker.kind == 'codex' else 'turns'} found new results). Its objective is "
        "not finished or verified.",
        f"Last saved checkpoint of #{t['id']}: {saved}",
        "First write a short echo-checkpoint (completed, remaining, next_step). Re-check saved "
        "artifacts rather than redoing completed work, then finish and verify only the remaining "
        "work. This step has a fresh budget of the same class. Same workspace, permission profile "
        "and limits as before; any earlier owner approval does not carry over. If what remains "
        "needs an owner decision or approval, stop and report it instead.",
    ])


# ------------------------------------------------------------------ live activity
def _digest(x) -> str:
    return hashlib.sha1(x.encode("utf-8", "replace")).hexdigest()[:16]


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    return json.dumps(content) if content is not None else ""


def _target(inp) -> str:
    if not isinstance(inp, dict):
        return ""
    for k in ("file_path", "path", "pattern", "command", "url", "query", "description", "prompt"):
        if inp.get(k):
            return " ".join(str(inp[k]).split())[:100]
    return ""


class Tracker:
    """Reads an agent's JSONL log, incrementally while it runs. Counts turns the way
    Claude does (one per model response, however many tool calls it holds), and notes
    tool calls, errors, permission denials, the last tool and text, and which turns
    turned up a result not seen before (the progress signal)."""

    def __init__(self, kind: str = "claude"):
        self.kind = kind
        self.offset = 0
        self._partial = b""
        self.turn_ids: dict[str, int] = {}     # message id -> turn index
        self.parent_turn_ids: set[str] = set()
        self.child_turn_ids: set[str] = set()
        self.completed_results: set[str] = set()
        self.pending_calls: set[str] = set()
        self.checkpoint: dict = {}
        self.quota_windows: dict = {}
        self.session_id: str | None = None
        self.codex_calls: set[str] = set()
        self.codex_units = 0                   # Codex progress units: commands and file changes
        self.tools_in_turn: Counter = Counter()
        self.calls: dict[str, tuple[str, str, int]] = {}   # tool_use id -> (signature, name, turn)
        self.seen_results: set[str] = set()
        self.ok_calls: set[str] = set()        # signatures of calls that succeeded
        self.evidence: set[int] = set()        # turns that found a new result
        self.recent_pairs: deque = deque()     # (turn, signature, result digest)
        self.denied: Counter = Counter()
        self.tool_calls = self.errors = self.denials = 0
        self.error_streak = self.denial_streak = 0
        self.last_tool: str | None = None
        self.last_text: str | None = None
        self.num_turns: int | None = None
        self.cost: float | None = None

    @classmethod
    def from_log(cls, path, kind: str = "claude") -> "Tracker":
        t = cls(kind)
        while True:
            before = t.offset
            t.feed_file(path)
            if t.offset == before:
                break
        return t

    def feed_file(self, path) -> None:
        try:
            with open(path, "rb") as f:
                f.seek(self.offset)
                data = f.read(4 * 1024 * 1024)
        except (OSError, TypeError):
            return
        self.offset += len(data)
        lines = (self._partial + data).split(b"\n")
        self._partial = lines.pop()
        for line in lines:
            line = line.strip()
            if line.startswith(b"{"):
                try:
                    self.feed(json.loads(line))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue

    @property
    def turns(self) -> int:
        return len(self.turn_ids) or int(self.num_turns or 0)

    @property
    def units(self) -> int:
        """What progress is judged over: model turns for Claude; for Codex, which has no
        response counter, its native commands and file changes (one unit each)."""
        return self.codex_units if self.kind == "codex" else self.turns

    def feed(self, ev: dict) -> None:
        if ev.get('type') == 'thread.started':
            self.session_id = ev.get('thread_id')
        if ev.get('type') == 'system' and ev.get('subtype') == 'init' and not ev.get('parent_tool_use_id'):
            self.session_id = ev.get('session_id')
        if ev.get('type') == 'event_msg' and (ev.get('payload') or {}).get('type') == 'token_count':
            limits = ev['payload'].get('rate_limits') or {}
            for name, window in limits.items():
                if not isinstance(window, dict) or not isinstance(window.get('used_percent'), (int, float)):
                    continue
                self.quota_windows[str(limits.get('limit_id', 'default')) + ':' + name] = {
                    'status': 'exhausted' if window['used_percent'] >= 100 else 'allowed',
                    'resetsAt': window.get('resets_at'), 'utilization': window['used_percent']/100}
        if ev.get('type') == 'rate_limit_event':
            info = ev.get('rate_limit_info') or {}
            from .quota import claude_windows
            for name, window in claude_windows(info).items():
                self.quota_windows[name] = {k: window.get(k) for k in ('status', 'resetsAt', 'utilization')}
        if self.kind == "codex":
            return self._feed_codex(ev)
        kind = ev.get("type")
        if kind == "assistant":
            msg = ev.get("message") or {}
            mid = msg.get("id") or f"anon-{len(self.turn_ids)}"
            (self.child_turn_ids if ev.get('parent_tool_use_id') else self.parent_turn_ids).add(mid)
            turn = self.turn_ids.setdefault(mid, len(self.turn_ids))
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    if str(block.get('id')) in self.calls:
                        continue
                    self.tool_calls += 1
                    self.tools_in_turn[turn] += 1
                    name = str(block.get("name"))
                    sig = _digest(name + json.dumps(block.get("input"), sort_keys=True, default=str))
                    self.calls[str(block.get("id"))] = (sig, name, turn)
                    self.pending_calls.add(str(block.get('id')))
                    self.last_tool = f"{name} {_target(block.get('input'))}".strip()
                elif block.get("type") == "text" and block.get("text", "").strip() and not ev.get('error'):
                    self._message(block['text'])
        elif kind == "user":
            for block in (ev.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self._result(str(block.get("tool_use_id")), _text(block.get("content")),
                                 bool(block.get("is_error")))
        elif kind == "result":
            if not ev.get('parent_tool_use_id'):
                if ev.get('num_turns') is not None:
                    self.num_turns = ev['num_turns']
                if ev.get('total_cost_usd') is not None:
                    self.cost = ev['total_cost_usd']

    def _result(self, call_id: str, text: str, is_error: bool) -> None:
        self.pending_calls.discard(call_id)
        if call_id in self.completed_results:
            return
        self.completed_results.add(call_id)
        sig, name, turn = self.calls.get(call_id, ("?", "?", max(len(self.turn_ids) - 1, 0)))
        digest = _digest(text[:20000])
        if DENIAL.search(text[:500]):
            self.denials += 1
            self.denial_streak += 1
            self.denied[sig] += 1
            self.error_streak += 1
        elif is_error:
            self.errors += 1
            self.error_streak += 1
            self.denial_streak = 0
        else:
            self.error_streak = self.denial_streak = 0
            # Progress: output not seen before, or a successful call not made before (edits to
            # one file all answer "updated successfully", yet each is new work).
            if digest not in self.seen_results or sig not in self.ok_calls:
                self.evidence.add(turn)
            self.ok_calls.add(sig)
        self.seen_results.add(digest)
        self.recent_pairs.append((turn, sig, digest, name))
        while self.recent_pairs and self.recent_pairs[0][0] < len(self.turn_ids) - WINDOW:
            self.recent_pairs.popleft()

    def _feed_codex(self, ev: dict) -> None:
        item = ev.get("item") or {}
        if ev.get("type") == "item.started" and item.get("type") == "command_execution":
            call_id = str(item.get('id'))
            if call_id in self.codex_calls:
                return
            self.codex_calls.add(call_id)
            self.tool_calls += 1
            self.pending_calls.add(str(item.get('id')))
            self.last_tool = " ".join(str(item.get("command", "")).split())[:120]
            self._codex_unit(call_id, item)
        elif ev.get("type") == "item.completed" and item.get("type") == "command_execution":
            call_id = str(item.get('id'))
            if call_id in self.completed_results:
                return
            self.completed_results.add(call_id)
            self.pending_calls.discard(str(item.get('id')))
            sig, _, unit = self.calls.get(call_id) or self._codex_unit(call_id, item)
            out = str(item.get("aggregated_output", ""))
            digest = _digest(out[:20000])
            if item.get("exit_code") not in (0, None):
                self.errors += 1
                self.error_streak += 1
            else:
                self.error_streak = 0
                # The same progress rule as Claude's tool results, per native command.
                if digest not in self.seen_results or sig not in self.ok_calls:
                    self.evidence.add(unit)
                self.ok_calls.add(sig)
            self.seen_results.add(digest)
            self.recent_pairs.append((unit, sig, digest, "command"))
            while self.recent_pairs and self.recent_pairs[0][0] < self.codex_units - WINDOW:
                self.recent_pairs.popleft()
        elif ev.get("type") == "item.completed" and item.get("type") == "file_change":
            call_id = str(item.get('id'))
            if call_id in self.completed_results:
                return
            self.completed_results.add(call_id)
            if item.get("status") == "failed":   # like a failed Edit for Claude
                self.errors += 1
                self.error_streak += 1
            else:                                # an applied edit is new work
                self.error_streak = 0
                self.evidence.add(self.codex_units)
            self.codex_units += 1
        elif ev.get("type") == "item.completed" and item.get("type") == "agent_message":
            self._message(str(item.get('text', '')))

    def _codex_unit(self, call_id: str, item: dict) -> tuple[str, str, int]:
        entry = (_digest("command" + str(item.get("command", ""))), "command", self.codex_units)
        self.calls[call_id] = entry
        self.codex_units += 1
        return entry

    def _message(self, text):
        if text.strip():
            self.last_text = ' '.join(text.split())[-300:]
        # Agent-reported checkpoint content is evidence to inspect, never authority
        # to unlock permissions, select a model, retry an action or claim completion.
        for match in re.finditer(r'```echo-checkpoint\s*(.*?)```', text, re.S):
            if len(match[1]) > 16000:
                continue
            try:
                point = json.loads(match[1])
            except ValueError:
                continue
            if isinstance(point, dict):
                self.checkpoint = {k: point[k] for k in ('completed', 'remaining', 'artifacts',
                                   'operation', 'next_step', 'claims', 'validation') if k in point}

    # ---- judgements (conservative: a false alarm costs at most an extension) ----
    def recent_evidence(self) -> int:
        return sum(1 for i in self.evidence if i >= self.units - WINDOW)

    def progressing(self) -> bool:
        """New results in at least 2 of the last 10 units (1, while fewer than 10 ran):
        turns for Claude, native commands and file changes for Codex."""
        if self.units == 0:
            return False
        need = MIN_EVIDENCE if self.units >= WINDOW else 1
        return self.recent_evidence() >= need

    def signals(self) -> list[str]:
        out = []
        # Only the current window: units can advance without a result to prune by (a Codex
        # file change, a Claude turn without tools), so older calls are filtered here.
        recent = [p for p in self.recent_pairs if p[0] >= self.units - WINDOW]
        pairs = Counter((sig, digest) for _, sig, digest, _ in recent)
        if pairs:
            (sig, digest), n = pairs.most_common(1)[0]
            if n >= REPEAT:
                name = next(p[3] for p in recent if p[1] == sig)
                out.append(f"repeated the same {name} call with the same result {n} times")
        if self.error_streak >= ERROR_STREAK:
            out.append(f"{self.error_streak} tool errors in a row")
        if self.denial_streak >= 2 or (self.denied and max(self.denied.values()) >= 2):
            out.append("kept running into a permission denial")
        last_new = max(self.evidence) + 1 if self.evidence else 0
        if self.units >= STALL and self.units - last_new >= STALL:
            what = "commands" if self.kind == "codex" else "turns"
            out.append(f"{self.units - last_new} {what} in a row without a new result")
        return out

    def snapshot(self) -> dict:
        return {"turns": self.turns, "tool_calls": self.tool_calls,
                "parent_turns": len(self.parent_turn_ids) if self.kind != 'codex' else None,
                "child_turns": len(self.child_turn_ids) if self.kind != 'codex' else None,
                "aggregate_turns": self.turns if self.kind != 'codex' else None,
                "provider_turns": self.num_turns,
                "response_counter_available": self.kind != 'codex',
                "pending_calls": sorted(self.pending_calls), "checkpoint": self.checkpoint,
                "quota_windows": dict(self.quota_windows),
                "batched_turns": sum(1 for n in self.tools_in_turn.values() if n > 1),
                "errors": self.errors, "denials": self.denials,
                "new_result_turns": len(self.evidence), "last_tool": self.last_tool,
                "last_text": self.last_text, "signals": self.signals()}


# ------------------------------------------------------------------ reporting
def describe(t) -> dict | None:
    """Budget and live activity of a task, for echoctl show and the voice tools."""
    try:
        prog = json.loads(t["progress"]) if t["progress"] else {}
    except (json.JSONDecodeError, TypeError):
        prog = {}
    if not t["budget"] and not prog:
        return None
    running = t["status"] == "running" and not (t['log_path'] and t['accounted_log'] == t['log_path'])
    used = (t["turns_used"] or 0) + (prog.get("turns", 0) if running else 0)
    out = {"budget": t["budget"] or "legacy (per-run limits)",
           "turns_used": used, "turns_total": t["total_turns"] or t["max_turns"],
           "active_minutes": round(((t["active_seconds"] or 0) + (prog.get("elapsed", 0) if running else 0)) / 60, 1),
           "minutes_total": round(t["timeout_seconds"] / 60, 1),
           "extensions": t["extensions"] or 0}
    if t["cost_usd"]:
        out["reported_cost_usd"] = round(t["cost_usd"], 4)
    if prog:
        out["last_run"] = {k: prog[k] for k in ("phase", "allowance", "turns", "tool_calls", "batched_turns",
                                                "errors", "denials", "last_tool", "last_text", "signals")
                           if prog.get(k) not in (None, [], "")}
        out['response_counter_available'] = prog.get('response_counter_available', True)
        if not out['response_counter_available']:
            out['turns_used'] = None
    return out


def one_line(t) -> str | None:
    """'turn 23/40 (deep, 31/160 total), Read foo.py' for the briefing."""
    d = describe(t)
    if not d:
        return None
    run = d.get("last_run", {})
    bits = [f"turn {run.get('turns', 0)}/{run.get('allowance', '?')}" if t["status"] == "running" else "",
            f"{d['turns_used']}/{d['turns_total']} turns total ({d['budget']})",
            f"{d['active_minutes']}/{d['minutes_total']} min"]
    if d.get('response_counter_available') is False:
        bits[:2] = ['response turns unavailable', f"{run.get('tool_calls', 0)} observed tool operations"]
    if run.get("phase") and run["phase"] != "run":
        bits.append(run["phase"])
    if run.get("last_tool"):
        bits.append(f"last: {run['last_tool'][:80]}")
    if run.get("signals"):
        bits.append("signals: " + "; ".join(run["signals"]))
    return ", ".join(b for b in bits if b)
