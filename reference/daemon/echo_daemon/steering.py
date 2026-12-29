"""Owner steering: a clarification for work already asked for reaches that work, not a later job.

Before Dec 8, 2026 every clarification became a separate step queued after the one it was
about: #415's "music alone remains silent" existed 23 minutes before #414 launched, yet #414
ran without it and reported the distinction unresolved (audit #429). Steering is the explicit
path for a clarification; reply_to_echo_task keeps its meaning (a continuation or answer), and
nothing classifies free text.

Where a message goes, decided under one write transaction (``steer``):

* The conversation's newest live step has not started (queued, waiting on another step, a
  safety stop or quota): the message is ``pending`` on that step and becomes part of its
  first prompt. Gated launches keep the message pending until a provider response
  confirms that the prompt reached the session.
* A live channel is open: pending until a native replay or Codex userMessage
  confirms receipt. A Codex send with no conclusive outcome ends uncertain.
* Otherwise (an exec run, a run re-adopted after a daemon restart, a channel already
  closed): ``deferred``, attached to the step that will continue the conversation, or queued
  as that next step, which resumes the same session when the current one ends.
* The task has ended or is being cancelled: ``rejected``, with the tool to use instead.

Nothing is lost between those states: a message that arrives after a launch snapshotted its
prompt, or after a live channel closed, is routed again (``reroute``). Steering never lifts
a safety stop and never carries an approval; a queued step still waits for whatever it was
waiting for.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time

from . import db

log = logging.getLogger("echod")

PROMPT_HEADER = ("Owner clarifications sent for this step before it started (they refine the "
                 "objective above; follow the latest where they differ):")
LIVE_PREFIX = ("Clarification from the owner (Echo steering #{id}), sent while you work (it refines "
               "your current objective; it is not a separate task):\n\n")
MAX_TEXT = 4000                      # a clarification, not a new brief; bounds every pipe write
REVIEW_SOURCES = ("automerge-review",)   # an independent review stays independent of the author
_MARK = re.compile(r"Clarification from the owner \(Echo steering #(\d+)\)")   # only at the start
DEFERRED_PREFIX = ("Clarification from the owner for the work in your previous step, sent while "
                   "that step was running (it could not reach the running session). Apply it to "
                   "that work:\n\n")
NOT_STARTED = ("queued", "waiting_quota")


def live_text(row) -> str:
    return LIVE_PREFIX.format(id=row["id"]) + row["text"]


def replayed(line: bytes) -> dict[int, str]:
    """{steering id: replayed text} for one log line that Claude Code replayed
    (--replay-user-messages emits {"type":"user",...,"isReplay":true} when it takes a stdin
    message into the session; verified with 2.1.329). Native receipt evidence: a written but
    never-read message has no such line. The id comes only from the prefix that starts the
    message, and mark_delivered also requires the whole text to be exactly what was written, so
    a clarification that quotes another one's marker cannot confirm it."""
    if b"isReplay" not in line and b"echo.steer" not in line:
        return {}
    try:
        ev = json.loads(line)
    except ValueError:
        return {}
    if not isinstance(ev, dict):
        return {}
    if ev.get("type") == "echo.steer" and ev.get("status") == "confirmed" and type(ev.get("id")) is int:
        return {ev["id"]: ev.get("text")}
    if ev.get("type") != "user" or not ev.get("isReplay"):
        return {}
    content = (ev.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    if not isinstance(content, str):
        return {}
    m = _MARK.match(content)
    return {int(m.group(1)): content} if m else {}


def enabled(cfg) -> bool:
    return bool(cfg.raw.get("steering", {}).get("enabled", True))


def live_supported(cfg, agent_kind: str, task) -> bool:
    """Configured transports. The Codex adapter also checks the launch policy and CLI."""
    conf = cfg.raw.get("steering", {})
    return (enabled(cfg) and agent_kind in ("claude", "codex") and conf.get("live_" + agent_kind) is True
            and task["source"] not in REVIEW_SOURCES)


def _receipt(row_id, state, route, target, note, **extra):
    return dict(steering=row_id, state=state, route=route, task=target, note=note, **extra)


def _insert(conn, task_id, target_id, text, source, state, route, detail=None):
    now = time.time()
    cur = conn.execute("INSERT INTO steering(task_id,target_id,text,source,state,route,detail,created_at,updated_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?)",
                       (task_id, target_id, text, source, state, route,
                        json.dumps(detail) if detail is not None else None, now, now))
    db.event(conn, target_id or task_id, f"steering_{state}", {"steering": cur.lastrowid, "route": route})
    return cur.lastrowid


def _waiting_for(conn, step) -> list[str]:
    """Why a not-yet-started step hasn't started: the steps ahead of it and any safety stop."""
    out = []
    t = step
    while t["depends_on"]:
        t = db.get(conn, t["depends_on"])
        if t["status"] not in db.TERMINAL:
            out.append(f"#{t['id']} ({t['status']})")
            continue
        break
    held = [s for s in db.workstream(conn, step["id"]) if s["hold"]]
    out += [f"a safety stop on #{s['id']}" for s in held]
    return out


def channel_open(conn, task) -> bool:
    return bool(task["log_path"] and conn.execute(
        "SELECT 1 FROM steering_channels WHERE task_id=? AND log_path=? AND closed_at IS NULL",
        (task["id"], task["log_path"])).fetchone())


def _defer(conn, cfg, target, text, source, objective_prefix):
    """Queue the clarification as the step that continues target's conversation."""
    return db.create_followup(conn, target, text, source=source, objective=objective_prefix + text.strip())


def steer(cfg, conn, task_id: int, text: str, *, source: str, objective_prefix: str = "") -> dict:
    """Route one clarification. The caller holds a write transaction (BEGIN IMMEDIATE), which
    serializes this with launches, replies and automatic continuations."""
    if not enabled(cfg):
        raise ValueError("steering is turned off ([steering] enabled = false in echo.toml); nothing was "
                         "queued. Use reply_to_echo_task to continue a task.")
    text = (text or "").strip()
    if not text:
        raise ValueError("the clarification is empty")
    if len(text) > MAX_TEXT:
        raise ValueError(f"the clarification is {len(text)} characters (limit {MAX_TEXT}); nothing was queued. "
                         "Send a shorter one, or start_echo_task for a new brief.")
    first = db.get(conn, int(task_id))
    if not first:
        raise ValueError(f"no task #{task_id}")
    target = db.reply_target(conn, first["id"])
    status = target["status"]
    if REVIEW_SOURCES and (first["source"] in REVIEW_SOURCES or target["source"] in REVIEW_SOURCES):
        rid = _insert(conn, first["id"], target["id"], text, source, "rejected", None,
                      {"why": "independent review"})
        return _receipt(rid, "rejected", None, target["id"],
                        f"Not delivered: task #{target['id']} is an independent review, which must not receive "
                        "the author's or owner's explanations. Fix the pull request instead; a new head gets a "
                        "new review.")
    if status in ("cancel_requested", "cancelled"):
        rid = _insert(conn, first["id"], target["id"], text, source, "rejected", None,
                      {"why": "it is being cancelled"})
        return _receipt(rid, "rejected", None, target["id"],
                        f"Not delivered: task #{target['id']} is being cancelled. Use start_echo_task for "
                        "the work you still want.")
    if status in NOT_STARTED:
        rid = _insert(conn, first["id"], target["id"], text, source, "pending", "launch")
        waits = _waiting_for(conn, target)
        return _receipt(rid, "pending", "launch", target["id"],
                        f"Added to task #{target['id']}'s instructions; it is included when that step starts"
                        + (f" (it waits for {', '.join(waits)})" if waits else "") + ".", waits_for=waits)
    if status == "running" and channel_open(conn, target):
        rid = _insert(conn, first["id"], target["id"], text, source, "pending", "live")
        return _receipt(rid, "pending", "live", target["id"],
                        f"Sending to running task #{target['id']}. Delivery requires session confirmation. "
                        "An unsent or refused message moves to the next step. Check the receipt if the "
                        "connection drops during delivery.")
    if status in db.TERMINAL:
        rid = _insert(conn, first["id"], target["id"], text, source, "rejected", None,
                      {"why": f"ended ({status})"})
        return _receipt(rid, "rejected", None, target["id"],
                        f"Not delivered: task #{target['id']} has already ended ({status}). Use "
                        "reply_to_echo_task to continue it, or start_echo_task for separate work.")
    # Running (or another in-flight state) without a live channel: the next step carries it.
    fid = _defer(conn, cfg, target, text, source, objective_prefix + DEFERRED_PREFIX)
    rid = _insert(conn, first["id"], fid, text, source, "deferred", "followup",
                  {"running": target["id"], "why": "no live channel to the running agent"})
    return _receipt(rid, "deferred", "followup", fid,
                    f"Task #{target['id']} is running and can't take messages mid-run, so this is queued as "
                    f"task #{fid}, which continues the same conversation as soon as #{target['id']} ends.",
                    running=target["id"])


def for_launch(conn, task) -> tuple[list[int], str]:
    """The pending clarifications to put in task's prompt now, and the prompt section."""
    if task["source"] in REVIEW_SOURCES:
        return [], ""
    rows = conn.execute("SELECT * FROM steering WHERE target_id=? AND state='pending' ORDER BY id",
                        (task["id"],)).fetchall()
    # A fresh retry (no session to resume) has to be told again what its earlier attempt was told.
    again = []
    if task["attempts"] and not task["resume_session"]:
        again = conn.execute("SELECT * FROM steering WHERE target_id=? AND state='delivered' ORDER BY id",
                             (task["id"],)).fetchall()
    chosen = sorted({r["id"]: r for r in [*again, *rows]}.values(), key=lambda r: r["id"])
    if not chosen:
        return [], ""
    lines = ["", PROMPT_HEADER]
    for n, r in enumerate(chosen, 1):
        stamp = time.strftime("%b %d %H:%M", time.localtime(r["created_at"]))
        lines.append(f"{n}. ({stamp}) {r['text']}")
    return [r["id"] for r in rows], "\n".join(lines) + "\n"


def mark_launched(cfg, conn, task, included: list[int], log_path: str, live: bool) -> None:
    """Reserve gated prompt messages before the launch barrier opens. Only a proven
    pre-exec failure permits replay. Never send these messages on the live pipe."""
    now = time.time()
    gated = cfg.profile(task["profile"]).get("approvals")
    for rid in included:
        conn.execute("UPDATE steering SET state=?,route='launch',detail=?,updated_at=? "
                     "WHERE id=? AND state='pending'",
                     ("pending" if gated else "delivered",
                      json.dumps({"log_path": log_path, "attempt": task["attempts"] + 1}), now, rid))
    late = conn.execute("SELECT * FROM steering WHERE target_id=? AND state='pending' AND id NOT IN (%s)"
                        % ",".join("?" * len(included)) if included else
                        "SELECT * FROM steering WHERE target_id=? AND state='pending'",
                        (task["id"], *included)).fetchall()
    if live:
        conn.execute("INSERT OR REPLACE INTO steering_channels(task_id,log_path,opened_at,closed_at) "
                     "VALUES (?,?,?,NULL)", (task["id"], log_path, now))
        for r in late:
            conn.execute("UPDATE steering SET route='live',updated_at=? WHERE id=?", (now, r["id"]))
        return
    for r in late:
        reroute(cfg, conn, r, running=task["id"])


def reroute(cfg, conn, row, running: int) -> None:
    """A pending message whose step started without it (or whose live channel closed): attach it
    to the step that continues the conversation, or queue that step. Caller holds the write lock."""
    target = db.reply_target(conn, running)
    now = time.time()
    if target["id"] != running and target["status"] in NOT_STARTED:
        conn.execute("UPDATE steering SET target_id=?,route='launch',updated_at=? WHERE id=?",
                     (target["id"], now, row["id"]))
        db.event(conn, target["id"], "steering_pending", {"steering": row["id"], "route": "launch"})
        return
    if target["status"] in ("cancel_requested", "cancelled"):
        conn.execute("UPDATE steering SET state='rejected',detail=?,updated_at=? WHERE id=?",
                     (json.dumps({"why": f"task #{target['id']} was cancelled before it could take it"}), now, row["id"]))
        db.event(conn, target["id"], "steering_rejected", {"steering": row["id"]})
        return
    prefix = ""
    if (row["source"] or "").startswith("voice"):
        from .context import VOICE_NOTE
        prefix = VOICE_NOTE
    try:
        fid = _defer(conn, cfg, target, row["text"], row["source"], prefix + DEFERRED_PREFIX)
    except ValueError as error:   # e.g. a step that ended before it ever ran has no session
        conn.execute("UPDATE steering SET state='rejected',detail=?,updated_at=? WHERE id=?",
                     (json.dumps({"why": f"task #{target['id']} ended ({target['status']}) before it could "
                                         f"take it, and can't be continued: {error}"}), now, row["id"]))
        db.event(conn, target["id"], "steering_rejected", {"steering": row["id"]})
        return
    conn.execute("UPDATE steering SET state='deferred',route='followup',target_id=?,detail=?,updated_at=? WHERE id=?",
                 (fid, json.dumps({"running": running, "why": "the run ended or closed its channel first"}),
                  now, row["id"]))
    db.event(conn, fid, "steering_deferred", {"steering": row["id"]})


def mark_delivered(conn, task_id: int, seen: dict, log_path: str) -> None:
    """Live messages the session replayed, word for word, are delivered. Caller holds the write lock."""
    now = time.time()
    for rid in sorted(seen):
        row = conn.execute("SELECT * FROM steering WHERE id=?", (rid,)).fetchone()
        if (not row or seen[rid] != live_text(row)
                or json.loads(row["detail"] or "{}").get("log_path", log_path) != log_path):
            continue
        if conn.execute("UPDATE steering SET state='delivered',detail=?,updated_at=? WHERE id=? AND target_id=? "
                        "AND state='pending' AND route='live' AND written_at IS NOT NULL",
                        (json.dumps({"log_path": log_path, "confirmed": "replayed by the session"}), now, rid,
                         task_id)).rowcount:
            db.event(conn, task_id, "steering_delivered", {"steering": rid, "route": "live"})


def acknowledge(conn, task_id: int) -> None:
    """Confirm, from each live run's log, the written messages the session took in."""
    if not conn.execute("SELECT 1 FROM steering WHERE target_id=? AND state='pending' AND route='live' "
                        "AND written_at IS NOT NULL", (task_id,)).fetchone():
        return
    for c in conn.execute("SELECT log_path FROM steering_channels WHERE task_id=?", (task_id,)).fetchall():
        ids = {}
        try:
            with open(c["log_path"], "rb") as f:
                for line in f:
                    ids.update(replayed(line))
        except OSError:
            continue
        if ids:
            mark_delivered(conn, task_id, ids, c["log_path"])


def finish_codex(cfg, conn, task_id, log_path):
    """Settle this attempt before retry, including after daemon restart. The bridge
    logs intent before writing to the server. A missing response is not a refusal.
    Read outside the transaction; the process and its log are now finished."""
    if not conn.execute("SELECT 1 FROM steering_channels WHERE task_id=? AND log_path=?",
                        (task_id, log_path)).fetchone():
        return
    seen, sent = {}, set()
    readable = False
    try:
        with open(log_path, "rb") as f:
            readable = json.loads(f.readline()).get("type") == "echo.codex"
            for line in f:
                if not line.endswith(b"\n"):
                    readable = False
                    break
                if b"echo.steer" not in line:
                    continue
                event = json.loads(line)
                if event.get("type") == "echo.steer":
                    if event["status"] == "sending":
                        sent.add(event["id"])
                    elif event["status"] == "refused":
                        sent.discard(event["id"])
                    else:
                        seen.update(replayed(line))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        readable = False
    close_channel(cfg, conn, task_id, log_path, codex_evidence=(seen, sent if readable else None))


def _prompt_replayed(path, record, session):
    """A replay must match this entire launch, not a later live clarification."""
    digest, launch = record["prompt_hash"], record.get("launch_id")
    receipt = thread = turn = None
    with open(path, "rb") as stream:
        for line in stream:
            try:
                event = json.loads(line)
                if launch:
                    if event.get("type") == "thread.started":
                        thread = event.get("thread_id")
                    elif event.get("type") == "turn.started":
                        turn = event.get("turn_id")
                    elif (event.get("type") == "echo.launch" and event.get("launch_id") == launch
                          and event.get("prompt_hash") == digest):
                        receipt = (event.get("thread"), event.get("turn"))
                    continue
                if event.get("type") != "user" or not event.get("isReplay") or event.get("parent_tool_use_id"):
                    continue
                content = event["message"]["content"]
                if isinstance(content, list):
                    content = "".join(c["text"] for c in content if c.get("type") == "text")
                if hashlib.sha256(content.encode()).hexdigest() == digest:
                    return True
            except (ValueError, KeyError, AttributeError, TypeError):
                continue
    return bool(turn and thread == session and receipt == (thread, turn))


def aborted_before_exec(task, record):
    """An ordinary retry must never renew authority after possible execution."""
    if (not record.get("abort_hash") or record.get("log_path") != task["log_path"]
            or record.get("started_at") != task["started_at"]):
        return False
    try:
        with open(task["log_path"], "rb") as log_file:
            receipt = log_file.read(65)
        return len(receipt) == 64 and hashlib.sha256(receipt).hexdigest() == record["abort_hash"]
    except OSError:
        return False


def confirm_launch(cfg, conn, task, outcome, tracker, report):
    """Protect the approved objective itself as well as any queued instructions.
    Only the pre-exec helper can prove the provider never started. Explicit
    native limits continue locked, never as a second unlocked execution.
    """
    from . import execution
    row = conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='started' ORDER BY id DESC LIMIT 1",
                       (task["id"],)).fetchone()
    record = json.loads(row[0]) if row else {}
    if not record.get("abort_hash"):
        return  # no approval or queued instruction was released by this barrier
    problem = "Launch instruction may already have run. Check the session before retrying."
    if record.get("log_path") != task["log_path"] or record.get("started_at") != task["started_at"]:
        return problem
    # A stream may contain progress text before it dies without a report.
    if not (outcome.session_id and report and not outcome.error):
        try:
            if aborted_before_exec(task, record):
                return
            # Generic errors, silent exits and partial results are ambiguous.
            # A real turn limit or quota rejection has its own locked path.
            if not outcome.session_id or not (tracker.units or _prompt_replayed(task["log_path"], record, outcome.session_id)):
                return problem
            if outcome.error != "error_max_turns":
                quota = execution.final_quota(cfg, conn, db.get(conn, task["id"]))
                if not quota or not quota.get("rejected"):
                    return problem
        except (OSError, ValueError):
            return problem
    conn.execute("UPDATE steering SET state='delivered',updated_at=? WHERE target_id=? "
                 "AND state='pending' AND route='launch' AND json_extract(detail,'$.log_path')=? "
                 "AND json_extract(detail,'$.attempt')=?",
                 (time.time(), task["id"], task["log_path"], task["attempts"]))


def expire_launch(conn, task_id):
    """A terminal task has exhausted retries. An unconfirmed instruction is
    neither delivered nor a new independent objective."""
    for r in conn.execute("SELECT id, detail FROM steering WHERE target_id=? AND state='pending' "
                          "AND route='launch' AND json_extract(detail,'$.log_path') IS NOT NULL",
                          (task_id,)).fetchall():
        detail = dict(json.loads(r["detail"]), why="No confirmed provider response to the launch prompt")
        conn.execute("UPDATE steering SET state='uncertain',detail=?,updated_at=? WHERE id=?",
                     (json.dumps(detail), time.time(), r["id"]))
        db.event(conn, task_id, "steering_uncertain", {"steering": r["id"], "route": "launch"})


def settle(cfg, conn, task_id: int) -> None:
    """A step has ended (caller holds its close transaction, after any automatic continuation
    was queued): what its session confirmed is delivered; everything else still pending (never
    written, or written but never read) goes to the step that continues the work."""
    acknowledge(conn, task_id)
    for r in conn.execute("SELECT * FROM steering WHERE target_id=? AND state='pending' ORDER BY id",
                          (task_id,)).fetchall():
        reroute(cfg, conn, r, running=task_id)


def close_channel(cfg, conn, task_id: int, log_path: str, exited: bool = True, *, codex_evidence=None) -> None:
    """The live channel of one run is closed. Once its process has exited nothing more can be
    read, so unconfirmed messages are routed on; while it may still be running (a daemon restart
    left it adopted), only never-written ones are, and the rest settle when the run ends."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("UPDATE steering_channels SET closed_at=? WHERE task_id=? AND log_path=? AND closed_at IS NULL",
                     (time.time(), task_id, log_path))
        task = db.get(conn, task_id)
        if task and task["log_path"] != log_path:
            conn.execute("COMMIT")
            return  # a late pump may only close its own attempt
        if codex_evidence is None:
            acknowledge(conn, task_id)
        else:
            seen, sent = codex_evidence
            mark_delivered(conn, task_id, seen, log_path)
        settled = exited or not task or task["status"] in db.TERMINAL
        for r in conn.execute("SELECT * FROM steering WHERE target_id=? AND state='pending' AND route='live'"
                              + ("" if settled else " AND written_at IS NULL"), (task_id,)).fetchall():
            if codex_evidence is not None and r["written_at"] and (sent is None or r["id"] in sent):
                why = "Codex delivery unconfirmed. Check the session before repeating this clarification."
                conn.execute("UPDATE steering SET state='uncertain',detail=?,updated_at=? WHERE id=?",
                             (json.dumps({"why": why, "log_path": log_path}), time.time(), r["id"]))
                db.event(conn, task_id, "steering_uncertain", {"steering": r["id"]})
            else:
                reroute(cfg, conn, r, running=task_id)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def recover(cfg, conn) -> None:
    """At daemon start: a channel's pump died with the previous daemon (its pipe closed, so the
    agent finishes its current work and exits normally)."""
    for c in conn.execute("SELECT * FROM steering_channels WHERE closed_at IS NULL").fetchall():
        close_channel(cfg, conn, c["task_id"], c["log_path"], exited=False)


def user_message(text: str, **metadata) -> bytes:
    return (json.dumps({"type": "user", "message": {"role": "user", "content": text}, **metadata}) + "\n").encode()


class Pump(threading.Thread):
    """Owns one live run's stdin: writes the prompt, then pending clarifications as they
    arrive, and closes stdin after the run's final result so the CLI exits as it would have with
    a prompt file. Its own SQLite connection.

    No pipe write happens inside a database transaction: a row is claimed (written_at) in a short
    transaction, then written. It becomes delivered only when the session replays it into the
    log. After stdin closes the pump waits for the process to exit, then routes anything the
    session never confirmed to the step that continues the work (close_channel)."""

    def __init__(self, cfg, task_id: int, log_path, proc, prompt: str, poll: float = 1.0, *, codex=False):
        super().__init__(name=f"steer-{task_id}", daemon=True)
        self.cfg, self.task_id, self.log_path, self.proc = cfg, task_id, str(log_path), proc
        self.prompt, self.poll, self.offset, self.partial = prompt, poll, 0, b""
        self.result = False
        self.codex = codex

    def _scan(self) -> dict[int, str]:
        """New complete log lines: replayed steering ids; notes the run's top-level final result."""
        try:
            with open(self.log_path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read()
        except OSError:
            return {}
        self.offset += len(chunk)
        buf = self.partial + chunk
        data, _, self.partial = buf.rpartition(b"\n")
        ids = {}
        for line in data.splitlines():
            ids.update(replayed(line))
            if b'"type":"result"' in line.replace(b" ", b""):
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("type") == "result" and not ev.get("parent_tool_use_id"):
                    self.result = True
        return ids

    def _tx(self, conn, fn):
        conn.execute("BEGIN IMMEDIATE")
        try:
            out = fn()
            conn.execute("COMMIT")
            return out
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _confirm(self, conn) -> None:
        ids = self._scan()
        if ids:
            self._tx(conn, lambda: mark_delivered(conn, self.task_id, ids, self.log_path))

    def _claim(self, conn, rid: int) -> bool:
        def claim():
            task = db.get(conn, self.task_id)
            if task["status"] != "running" or task["log_path"] != self.log_path or not channel_open(conn, task):
                return False
            n = conn.execute("UPDATE steering SET written_at=?,detail=?,updated_at=? WHERE id=? AND target_id=? "
                             "AND state='pending' AND route='live' AND written_at IS NULL",
                             (time.time(), json.dumps({"log_path": self.log_path}), time.time(), rid,
                              self.task_id)).rowcount
            if n:
                db.event(conn, self.task_id, "steering_written", {"steering": rid})
            return bool(n)
        return self._tx(conn, claim)

    def run(self) -> None:
        conn = db.connect(self.cfg.db_path)
        stdin = self.proc.stdin
        try:
            task = db.get(conn, self.task_id)
            if task["status"] != "running" or task["log_path"] != self.log_path:
                return
            stdin.write(user_message(self.prompt))
            stdin.flush()
            while self.proc.poll() is None:
                self._confirm(conn)
                if self.result:
                    break
                rows = conn.execute("SELECT * FROM steering WHERE target_id=? AND state='pending' AND route='live' "
                                    "AND written_at IS NULL ORDER BY id", (self.task_id,)).fetchall()
                for r in rows:
                    if self._claim(conn, r["id"]):
                        metadata = {"steering": r["id"]} if self.codex else {}
                        stdin.write(user_message(live_text(r), **metadata))   # outside any transaction
                        stdin.flush()
                time.sleep(self.poll)
        except (BrokenPipeError, OSError, ValueError) as error:
            log.info("task %s: live steering channel ended (%s)", self.task_id, error.__class__.__name__)
        except Exception:  # noqa: BLE001 - the run must never depend on its steering channel
            log.exception("task %s: live steering channel failed", self.task_id)
        finally:
            try:
                stdin.close()
            except OSError:
                pass
            try:
                # Messages already written are still taken after end of input; wait for the
                # process (the runner's own timeout ends a stuck one) before judging them.
                if self.codex:
                    # Finalization owns the last read even when this pump dies.
                    if self.proc.poll() is None:
                        close_channel(self.cfg, conn, self.task_id, self.log_path, exited=False)
                else:
                    while self.proc.poll() is None:
                        time.sleep(self.poll)
                    close_channel(self.cfg, conn, self.task_id, self.log_path, exited=True)
            except Exception:  # noqa: BLE001
                log.exception("task %s: routing undelivered steering failed", self.task_id)
            conn.close()


def describe(conn, task_id: int) -> list[dict]:
    """Every clarification addressed to or carried by this task, newest last, for echo_task/show."""
    rows = conn.execute("SELECT * FROM steering WHERE task_id=? OR target_id=? ORDER BY id",
                        (task_id, task_id)).fetchall()
    out = []
    for r in rows:
        item = dict(id=r["id"], state=r["state"], route=r["route"], addressed_to=r["task_id"],
                    carried_by=r["target_id"], text=r["text"][:300],
                    sent=time.strftime("%b %d %H:%M", time.localtime(r["created_at"])))
        if r["detail"]:
            item["detail"] = json.loads(r["detail"])
        if r["state"] == "pending" and r["written_at"]:
            item["note"] = "written into the running session; awaiting the session's receipt"
        out.append(item)
    return out
