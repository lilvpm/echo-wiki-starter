"""The daemon loop. Deliberately dumb: it never decides *what* to do, only runs
queued tasks within their limits and records what happened. (Echo's wiki rule:
cues and requests decide what runs; no always-on agent invents work.)"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
from types import SimpleNamespace
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import threading
from dataclasses import dataclass
from pathlib import Path

from . import adapters, approvals, budget, db, execution, operations, scheduling, capacity, force_resources, note_context, steering
from .automerge import AutoMerge
from .config import Config, expand
from . import context
from .context import (CONSULT_NOTE, VOICE_NOTE, WRAP_UP, build_prompt, parse_report,
                      report_contract, search_query, wiki_hits)
from .wiki_mirror import GIT_LOCK

log = logging.getLogger("echod")
KNOWLEDGE_SECONDS = 900   # retire notes whose digest was merged; queue the next digest (note_digest.py)
STAGING_RECLAIM_SECONDS = 300   # finished-root Library cleanup sweep (task #587)
KILL_GRACE_SECONDS = 10
PROGRESS_SECONDS = 3        # how often a running task's live activity is written to the DB
LOOP_STOP = "no progress"   # kill reason prefix when [budgets].loop_action = "stop" ends a run
OPERATION_STOP = 'observable command budget exhausted'
OUT_OF_TIME = "ran out of time"
# Automatic continuations ([budgets].max_auto_continuations); voice-origin chains keep a voice slot.
AUTO_SOURCES = db.AUTO_SOURCES
# Reviews, fix rounds, live consultations and reserved children keep their own bounded rules.
NO_AUTO_SOURCES = ("automerge-review", "automerge-fix", "voice-consult", "voice-child")
# Who makes the commits a GitHub merge (web or gh pr merge) puts on main. Its commits
# are signed by GitHub, which an agent can't forge.
GITHUB_COMMITTER = "noreply@github.com"


# The helper inherits the intended stdin but cannot read it or execute the provider
# until the daemon commits. EOF on daemon death aborts without touching the workspace.
# exec preserves the recorded PID, session and process group for recovery.
_WAIT_FOR_LAUNCH = """
import os, sys
fd = int(sys.argv[1])
try:
    if os.read(fd, 1) != b'1':
        sys.exit(125)
    os.close(fd)
    os.execvpe(sys.argv[3], sys.argv[3:], os.environ)
except (SystemExit, OSError):
    # Only an abort BEFORE exec can yield this exact one-use receipt.
    if sys.argv[2]:
        os.write(1, sys.argv[2].encode())
        sys.exit(125)
    raise
"""


@contextlib.contextmanager
def _launch_barrier(gated, cmd, abort):
    if not gated:
        yield cmd, (), None
        return
    reader, writer = os.pipe()
    try:
        yield [sys.executable, "-I", "-S", "-c", _WAIT_FOR_LAUNCH, str(reader), abort, *cmd], (reader,), writer
    finally:
        os.close(reader)
        os.close(writer)


def scratch_state_dir(task_id: int, attempt: int) -> Path:
    """A throwaway ECHO_STATE_DIR for scratch_state profiles: an accidental echoctl or
    daemon run inside the task hits an empty database, never the live one."""
    return Path(tempfile.gettempdir()) / "echo-scratch" / f"task-{task_id}-attempt-{attempt}"


def pid_started(pid: int) -> str | None:
    from . import procinfo
    return procinfo.started(pid)


def agent_alive(pid: int | None, started: str | None) -> bool:
    """Is the agent recorded with this pid and start time still running? The start time
    tells a reused pid from ours; when it isn't known (ps can't see processes, as inside
    a sandbox), whether the pid exists has to do."""
    if not pid:
        return False
    now = pid_started(pid)
    if started and now:
        return now == started
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def notify(cfg: Config, title: str, message: str) -> bool:
    """Show a Mac notification. False if it wasn't shown (a timeout, osascript failing or
    missing), for the callers that must try again; True also when notifications are turned
    off in the config, where there is nothing to try again."""
    if not cfg.daemon.get("notify", True):
        return True
    script = f"display notification {json.dumps(message[:200])} with title {json.dumps(title)}"
    try:
        done = subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except subprocess.TimeoutExpired:
        log.warning("notification timed out")
        return False
    except OSError as e:
        log.warning("notification not sent: %s", e)
        return False
    if done.returncode != 0:
        log.warning("notification not sent: osascript exit %s", done.returncode)
    return done.returncode == 0


@dataclass
class Running:
    task_id: int
    pid: int
    proc: subprocess.Popen | None   # None when re-adopted after a daemon restart
    deadline: float
    log_path: Path
    lock: str | None                # None for non-exclusive (read-only) profiles
    keepawake: subprocess.Popen | None = None
    kill_sent_at: float | None = None
    kill_reason: str | None = None
    tracker: budget.Tracker | None = None   # live activity, read from the log as it grows
    started: float = 0.0
    saved_at: float = 0.0
    saved_turns: int = -1


class Daemon:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.conn = db.connect(cfg.db_path)
        cfg.logs_dir.mkdir(parents=True, exist_ok=True)
        self.running: dict[int, Running] = {}
        self.stopping = False
        self.automerge = AutoMerge(self)
        self.dialogs = approvals.Dialogs(cfg, self.conn)
        self._quota_refresh_at = 0.0
        self.workers = None
        self.shutdown_requested = threading.Event()
        self.restart_pending = False   # an authorized restart is waiting (activation.py): admit nothing new

    # ------------------------------------------------------------ lifecycle
    def run_forever(self) -> None:
        lock_file = open(self.cfg.state_dir / "echod.lock", "w")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another echod is already running")
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)
        log.info("echod started, db=%s", self.cfg.db_path)
        if execution.enabled(self.cfg, 'slow_workers'):
            from .workers import Workers
            self.workers = Workers(self)
        poll = self.cfg.daemon.get("poll_seconds", 2)
        monitor_stop = threading.Event()
        monitor = None
        if execution.enabled(self.cfg, 'progress_reports') or execution.enabled(self.cfg, 'process_inventory'):
            monitor = threading.Thread(target=execution.monitor, args=(self.cfg, monitor_stop), daemon=True)
            monitor.start()
        from . import memory_alerts
        memory_monitor = memory_alerts.start(self.cfg, self.shutdown_requested)
        try:
            try:
                from . import activation
                activation.recover(self)   # this start may be the restart the owner authorized
            except Exception:  # noqa: BLE001 - bookkeeping must never keep the daemon from starting
                log.exception("recording this start failed")
            self.recover()
            while not self.stopping:
                self.tick()
                time.sleep(poll)
        finally:
            self.shutdown_requested.set()
            if self.workers:
                self.workers.close()
            monitor_stop.set()
            if monitor:
                monitor.join(timeout=5)
            if memory_monitor:
                memory_monitor.join(timeout=15)
        # Agents run in their own process groups and keep going; the next
        # echod re-adopts them by pid. Stopping the daemon never kills work.
        self.dialogs.close_all()  # shown again by the next daemon (Dialogs.recover)
        log.info("echod stopping; %d agent(s) left running for re-adoption", len(self.running))

    def _stop(self, *_):
        self.stopping = True
        self.shutdown_requested.set()

    def tick(self) -> None:
        if self.workers:
            self.workers.collect()
        self.handle_cancels()
        self.reap()
        if not self.workers:
            self.deliver_progress()
        try:
            from . import activation
            activation.step(self)      # an owner-authorized restart or update, if one is waiting
        except Exception:  # noqa: BLE001 - a restart request must never stop the task loop
            self.restart_pending = False
            log.exception("restart step failed")
        try:
            self.resume_deferred()
        except Exception:  # noqa: BLE001 - a deferred continuation must never stop the task loop
            log.exception("resuming deferred continuations failed")
        self.start_ready()
        if self.workers:
            self.workers.periodic('review', 'review', self.cfg.raw.get('automerge', {}).get('poll_seconds', 30))
            self.workers.periodic('documents', 'documents', 2)
            self.workers.periodic('notifications', 'notifications', 2)
            self.workers.periodic('staging', 'staging', STAGING_RECLAIM_SECONDS)
            self.workers.periodic('knowledge', 'knowledge', KNOWLEDGE_SECONDS)
        else:
            self.automerge.poll()
            if time.monotonic() - getattr(self, '_staging_swept', float('-inf')) >= STAGING_RECLAIM_SECONDS:
                self._staging_swept = time.monotonic()
                try:
                    self.reclaim_staging()
                except Exception:  # noqa: BLE001 - cleanup must never stop the task loop
                    log.exception("staging Library cleanup failed")
        self.dialogs.poll()
        if not self.workers:
            self.integrate_docs()

    def reclaim_staging(self) -> None:
        """Owner-approved Library-only cleanup of finished Force roots (staging_inventory)."""
        if not any(self.cfg.workspace(n).get('library_cleanup') is True for n in self.cfg.raw['workspaces']):
            return
        from . import staging_inventory
        results = staging_inventory.reclaim_libraries(self.cfg, self.conn)
        for done in results:
            log.info("root %s: staging Library %s (%s bytes)", done['root'], done['outcome'], done.get('freed_bytes'))
        failed = [str(r['root']) for r in results if r['outcome'] == 'failed']
        if failed:
            # The worker operation is then recorded as failed; the other roots were still swept,
            # and each failed removal stays recorded for recovery on the next sweep.
            raise RuntimeError(f"staging Library cleanup failed for root(s) {', '.join(failed)}; "
                               f"{len(results) - len(failed)} other result(s) recorded")

    def deliver_progress(self):
        if not execution.enabled(self.cfg, 'progress_reports'):
            return
        row = self.conn.execute("SELECT * FROM progress_reports r WHERE NOT EXISTS "
                                "(SELECT 1 FROM events e WHERE e.task_id=r.task_id AND e.kind='progress_notice' "
                                "AND e.detail=CAST(r.interval_number AS TEXT)) ORDER BY r.created_at LIMIT 1").fetchone()
        if row:
            # The durable report is delivery; the Mac notification is a best-effort,
            # at-most-once hint. Record before displaying so restart cannot spam it.
            db.event(self.conn, row['task_id'], 'progress_notice', row['interval_number'])
            detail = json.loads(row['detail'])
            notify(self.cfg, f"Echo task #{row['task_id']}: progress", detail['timestamp'] + ': ' + detail['milestone'])

    def integrate_docs(self) -> None:
        """Merge staged shared-doc updates (coordination.py), one at a time, in this loop."""
        from . import coordination  # (imported here: keeps this module's import block unchanged)
        try:
            for uid, result in coordination.integrate(self.cfg, self.conn, notify=lambda t, m: notify(self.cfg, t, m)):
                if result in ("applied", "conflict"):
                    log.info("doc update #%s: %s", uid, result)
        except Exception:  # noqa: BLE001 - docs must never stop the task loop
            log.exception("integrating shared docs failed")

    # ------------------------------------------------------------- recovery
    def recover(self) -> None:
        operations.interrupted(self.conn)
        try:
            steering.recover(self.cfg, self.conn)   # channels whose pump died with the last daemon
        except Exception:  # noqa: BLE001 - never keep the daemon from re-adopting its agents
            log.exception("routing undelivered steering after restart failed")
        self.dialogs.recover()
        rows = self.conn.execute(
            "SELECT * FROM tasks WHERE status IN ('running','cancel_requested')").fetchall()
        for t in rows:
            alive = agent_alive(t["pid"], t["pid_started"])
            if alive:
                deadline = t["deadline"] or (t["started_at"] or time.time()) + t["timeout_seconds"]
                self.running[t["id"]] = Running(t["id"], t["pid"], None, deadline,
                                                Path(t["log_path"]), self.lock_for(t),
                                                tracker=budget.Tracker(self.agent_kind(t)),
                                                started=t["started_at"] or time.time())
                db.event(self.conn, t["id"], "readopted", {"pid": t["pid"]})
                log.info("task %s: re-adopted running agent pid %s", t["id"], t["pid"])
            else:
                # Agent exited while the daemon was down: judge it from its log.
                log.info("task %s: agent gone after restart; reading its log", t["id"])
                args = ((None,), {'interrupted': True})
                queued = self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='finalization_queued' "
                                           "ORDER BY id DESC LIMIT 1", (t['id'],)).fetchone()
                if queued:
                    saved = json.loads(queued['detail'])
                    if saved['log_path'] == t['log_path'] and saved['started_at'] == t['started_at']:
                        args = saved['args']
                if t['status'] == 'cancel_requested':
                    args = (args[0], dict(args[1], forced='cancelled'))
                if self.workers:
                    self.workers.submit(('task', t['id']), 'finalize', task_id=t['id'], lock=self.lock_for(t),
                                        args=args)
                else:
                    self.finalize(t, *args[0], **args[1])

    # ------------------------------------------------------------ launching
    def start_ready(self) -> None:
        """Admit ready work under resource, approval, dependency and quota gates.
        Owner coordinated writers use host pressure; autonomous work keeps count bounds."""
        from . import coordination
        jobs = self.workers.active_tasks() if self.workers else []
        reserved = {job.task_id for job in jobs}
        if self.stopping or self.restart_pending:
            return
        if execution.enabled(self.cfg, 'quota_admission') and time.time() - self._quota_refresh_at >= 60:
            from .reviewer_routing import refresh
            if self.workers:
                self.workers.submit('quota', 'quota')
            else:
                refresh(self.conn, self.cfg)
            self._quota_refresh_at = time.time()
        busy_locks = {r.lock for r in self.running.values()} | {j.lock for j in jobs}
        pending = self.conn.execute("SELECT * FROM tasks WHERE status IN ('queued','waiting_quota')").fetchall()
        active = {tid: (db.get(self.conn, tid), running.lock) for tid, running in self.running.items()}
        active.update({job.task_id: (db.get(self.conn, job.task_id), job.lock) for job in jobs})
        # Host pressure gates expensive operations (unity_batch leases), not agent admission.
        snapshot = capacity.sample(self.cfg) if pending and capacity.enabled(self.cfg) else None
        preparing = sum(job.operation == 'launch' for job in jobs)
        draining = []  # Ready exclusive waiters stop new conflicting admissions; no preemption.
        while pending:
            t = scheduling.ordered(self.conn, pending)[0]
            pending.remove(t)
            if t['id'] in reserved:
                continue
            gate = coordination.launch_gate(self.conn, t)  # research-first: the edit waits for it
            if gate == "wait":
                self.waiting(t, 'research_first', 'waiting for its read-only research step')
                continue
            if gate:
                self.close(t["id"], "blocked", summary=gate)
                continue
            if t["depends_on"]:
                dep = db.get(self.conn, t["depends_on"])
                if dep["status"] not in db.TERMINAL:
                    self.waiting(t, 'dependency', f"waiting for #{dep['id']} ({dep['status']})")
                    continue
                if dep["hold"]:
                    self.waiting(t, 'safety_hold', f"#{dep['id']} is held: {dep['hold'][:160]}")
                    continue  # safety stop: waits until the owner responds (clear_holds)
                if t["parent_id"] == t["depends_on"]:
                    # A queued follow-up: continue whatever session the parent left,
                    # however it ended (an instruction queue must survive a question).
                    if not t["resume_session"] and dep["session_id"]:
                        db.update(self.conn, t["id"], resume_session=dep["session_id"])
                        t = db.get(self.conn, t["id"])  # launch() reads resume_session from this row
                    elif not dep["session_id"]:
                        log.info("task %s: parent #%s left no session; starting fresh", t["id"], dep["id"])
                elif dep["status"] != "done":
                    self.close(t["id"], "blocked", summary=f"dependency #{dep['id']} ended '{dep['status']}'")
                    continue
            try:
                ws = self.cfg.workspace(t["workspace"])
                self.cfg.validate_task(t["agent"], t["workspace"], t["profile"])
            except ValueError as e:
                self.close(t["id"], "failed", error=str(e))
                continue
            if t["source"] == "automerge-review" and self.automerge.defer_queued_review(t):
                self.waiting(t, 'review_deferred', 'review deferred by reviewer routing')
                continue
            why = (force_resources.count_wait(self.cfg, self.conn, t, active)
                   or force_resources.resource_wait(self.cfg, self.conn, t, snapshot, preparing))
            if why:
                self.waiting(t, why['kind'], why['detail'])
                continue
            if not execution.admission(self.cfg, self.conn, t):
                self.waiting(t, 'quota', 'provider quota admission')
                continue
            t = db.get(self.conn, t['id'])
            if db.get(self.conn, t["id"])["status"] != "queued":
                continue
            if any(force_resources.wait(self.cfg, self.conn, t, [barrier]) for barrier in draining):
                self.waiting(t, 'draining', 'an earlier exclusive waiter is draining the workspace')
                continue
            wait_reason = scheduling.wait(self.cfg, self.conn, t, [row for row, _ in active.values()])
            if wait_reason:
                self.waiting(t, 'conflict', wait_reason)
                if ('exclusive' in wait_reason or 'legacy writer' in wait_reason) and not any(s['hold'] for s in db.workstream(self.conn, t['id'])):
                    draining.append(t)
                continue
            lock = self.lock_for(t)
            if lock and lock in busy_locks:
                holder = next((tid for tid, (_, held) in active.items() if held == lock), None)
                self.waiting(t, 'lock', f"lock {lock} held" + (f" by #{holder}" if holder else ''))
                continue
            try:
                scheduling.reserve(self.cfg, self.conn, t)
            except ValueError:
                continue  # a claim arrived since admission; keep the approval queued
            try:
                if self.workers:
                    if self.workers.submit(('task', t['id']), 'launch', task_id=t['id'], lock=lock, args=(lock,)):
                        reserved.add(t['id'])
                        active[t['id']] = (t, lock)
                        preparing += 1
                        scheduling.admitted(self.conn, t)
                        if lock:
                            busy_locks.add(lock)
                    continue
                t = coordination.before_launch(self.cfg, self.conn, t)  # research findings, notices
                self.launch(t, ws)
                if t['id'] in self.running:
                    active[t['id']] = (t, lock)
                    preparing += 1
                    scheduling.admitted(self.conn, t)
                    if lock:
                        busy_locks.add(lock)
            except Exception as e:  # noqa: BLE001 - a bad task must not kill the daemon
                log.exception("task %s: launch failed", t["id"])
                current = db.get(self.conn, t["id"])
                if current["status"] in ("running", "cancel_requested"):
                    # Registration committed. Never retry over a possibly live provider.
                    db.add_hold(self.conn, t["id"], "Launch interrupted after registration, verify execution")
                    db.update(self.conn, t["id"], status="cancel_requested")
                    continue
                # A failed launch counts as an attempt; otherwise a task that can never
                # launch (no sandbox, main unreadable) is requeued on every tick forever.
                db.update(self.conn, t["id"], attempts=t["attempts"] + 1)
                self.retry_or_close(t, f"launch failed: {e}")

    def waiting(self, t, kind: str, detail: str) -> None:
        """Explain a queued task's wait: one event per change of reason, never per tick."""
        key = (kind, detail)
        seen = getattr(self, '_waits', None)
        if seen is None:
            seen = self._waits = {}
        if seen.get(t['id']) == key:
            return
        seen[t['id']] = key
        db.event(self.conn, t['id'], 'queue_wait', {'kind': kind, 'detail': detail[:300]})

    def lock_for(self, t) -> str | None:
        """Workspace lock, unless the profile is non-exclusive: read-only tasks
        change nothing, so they may run alongside each other and a writer."""
        if not self.cfg.profile(t["profile"]).get("exclusive", True):
            return None
        return scheduling.lock_for(self.cfg, self.conn, t,
                                   capacity.lock_for(self.cfg, self.conn, t))

    def root_task(self, t):
        while t["parent_id"]:
            t = db.get(self.conn, t["parent_id"])
        return t

    def prepare_workdir(self, t, ws: dict) -> dict:
        """For git workspaces with git_worktree = true, give the task its own
        worktree, so agents never switch branches in (or commit from) the
        owner's checkout, and concurrent tasks can't collide.

        Follow-ups (`echoctl answer`) and retries share the root task's
        worktree path: Claude finds sessions by working directory, so a resumed
        session must run where it started. If that worktree was already
        removed, it is recreated on the branch the parent left behind."""
        if not ws.get("git_worktree"):
            return ws
        repo = ws["path"]
        root = self.root_task(t)
        wt = self.cfg.state_dir / "worktrees" / f"task-{root['id']}"
        if not wt.exists():
            git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True,
                                            timeout=120, capture_output=True)
            with GIT_LOCK:  # the wiki mirror refresher fetches in the same repo
                wt.parent.mkdir(parents=True, exist_ok=True)
                operations.retry_read(self.conn, t['id'], f'prepare-fetch-{t["attempts"]}',
                    lambda: git('fetch', '--quiet', 'origin'), transient=operations.transient_transport,
                    reconcile_interrupted=True,
                    cancelled=lambda: self.shutdown_requested.is_set() or
                    db.get(self.conn, t['id'])['status'] in ('cancel_requested', 'cancelled'))
                parent = db.get(self.conn, t["parent_id"]) if t["parent_id"] else None
                if parent and parent["branch"]:
                    git("worktree", "add", str(wt), parent["branch"])
                else:
                    git("worktree", "add", "--detach", str(wt), ws.get("base_ref", "origin/main"))
            db.event(self.conn, t["id"], "worktree", str(wt))
        return dict(ws, path=wt, repo_path=repo)

    def cleanup_workdir(self, task_id: int, status: str) -> None:
        t = db.get(self.conn, task_id)
        if not t["workdir"] or not Path(t["workdir"]).exists():
            return
        head = subprocess.run(["git", "-C", t["workdir"], "rev-parse", "--abbrev-ref", "HEAD"],
                              capture_output=True, text=True, timeout=30).stdout.strip()
        if head and head != "HEAD":
            db.update(self.conn, task_id, branch=head)
        if status != "done":
            return  # kept for inspection/resume
        ws = self.cfg.workspace(t["workspace"])
        # No --force: a worktree with uncommitted changes is kept, never discarded.
        out = subprocess.run(["git", "-C", str(ws["path"]), "worktree", "remove", t["workdir"]],
                             capture_output=True, text=True, timeout=120)
        db.event(self.conn, task_id, "worktree_removed" if out.returncode == 0 else "worktree_kept",
                 out.stderr.strip()[:300] or t["workdir"])

    def prompt_for(self, t, ws: dict, unlocked=()) -> str:
        from . import images
        self._prep = {}
        return self._prompt_for(t, ws, unlocked) + images.manifest(self.cfg, self.conn, t['id'])

    def _prompt_for(self, t, ws: dict, unlocked=()) -> str:
        if t["source"] == "automerge-review":
            # Never inject shared memory, QMD results, owner notes or author reasoning.
            # Extensions may continue only this review's own independently created session.
            if t["resume_session"]:
                return "\n".join([t["continuation"] or t["objective"], report_contract()])
            return build_prompt(self.cfg, t, [], ws=ws)
        began = time.monotonic()
        notes = note_context.prepare(self.cfg, self.conn, t)
        self._prep['notes_s'] = round(time.monotonic() - began, 2)
        claims = approvals.claims_note(self.conn, t, self.cfg.workspace(t["workspace"])["path"]) if approvals.gated(self.cfg, t["profile"]) else []
        if t["resume_session"]:
            # A budget continuation (extension or report recovery) of this same task says what
            # Echo decided. Always rebuild the current instructions/approval context;
            # only historical notes are deduplicated, never the governing contract.
            brief = dict(t)
            if t['continuation']:
                # Recovery is a report-only objective, not an instruction to
                # execute the original action again. The sidecar retains it.
                brief['objective'] = t['continuation']
            return build_prompt(self.cfg, brief, [], ws=ws, notes=notes, unlocked=unlocked,
                                other_claims=claims) + '\n' + "\n".join([
                'You are continuing your earlier session; retain the unfinished objective and prior evidence.',
                'Remaining ledger and saved checkpoint: ' + json.dumps({
                    'turns_used': t['turns_used'] if self.agent_kind(t) != 'codex' else None,
                    'response_limit_enforced': self.agent_kind(t) != 'codex', 'total_turns': t['total_turns'],
                    'running_seconds_used': t['active_seconds'],
                    'execution': execution.inspection(self.conn, t['id'])}),
                'Requested outcome checklist: ' + (t['outcome_plan'] or 'not separately specified'),
            ])
        # QMD wants a search query, not a brief: the owner's words without Echo's wrappers.
        query = search_query(t["objective"])
        # Consultations are conversational: keyword search is sub-second, hybrid ~20-60 s
        # (bounded by [context].hybrid_timeout_seconds, then keyword fallback).
        began = time.monotonic()
        hits = wiki_hits(self.cfg, query, fast=t["source"] == "voice-consult")
        self._prep['search_s'] = round(time.monotonic() - began, 2)
        if ws.get("repo_path"):  # point wiki hits into the task's own worktree
            wiki_root = self.cfg.wiki_mirror or ws["repo_path"]
            for h in hits:
                h["path"] = h["path"].replace(str(wiki_root), str(ws["path"]), 1)
        db.event(self.conn, t["id"], "context", {"wiki_hits": [h["slug"] for h in hits],
                                                 "wiki_health": getattr(hits, "health", {}),
                                                 "query": query,
                                                 "search_s": self._prep['search_s'],
                                                 "notes_s": self._prep['notes_s']})
        return build_prompt(self.cfg, t, hits, ws=ws, notes=notes, unlocked=unlocked,
                            other_claims=claims)

    def agent_kind(self, t) -> str:
        return self.cfg.agent(t["agent"]).get("kind", "claude")

    def budgeted(self, t) -> bool:
        """Does the task's stored budget apply? Only while [budgets] is configured: removing it
        turns budgets off for every task, including ones already queued or resumable, which
        then run with the old per-run limits (max_turns and timeout_seconds per run) and get
        no extension or report recovery."""
        return bool(t["budget"]) and budget.conf(self.cfg) is not None

    def launch(self, t, ws: dict) -> None:
        launch_began = time.monotonic()
        force_resources.reserve_contract(self.cfg, self.conn, t)
        admitted_lock = self.lock_for(t)
        ws = force_resources.workspace(self.cfg, self.conn, t, ws)
        cap = self.cfg.raw.get('execution', {}).get('max_codex_commands_per_task', 0)
        if cap and self.agent_kind(t) == 'codex' and t['operations_used'] >= cap:
            self.close(t['id'], 'failed', error=OPERATION_STOP,
                       report={'status':'failed', 'summary':OPERATION_STOP,
                               'checkpoint':execution.inspection(self.conn, t['id'])})
            return
        from . import delegation
        if delegation.ledger(self.conn, t['id']):
            if not budget.conf(self.cfg) or not execution.enabled(self.cfg, 'disable_children'):
                self.close(t['id'], 'blocked', error='Reserved child budgets require budget accounting and native child controls')
                return
            from . import coordination
            gate = coordination.launch_gate(self.conn, db.get(self.conn, t['id']))
            if gate == 'wait':
                return
            if gate:
                self.close(t['id'], 'blocked', summary=gate)
                return
            t = delegation.before_launch(self.conn, db.get(self.conn, t['id']))
        if self.budgeted(t) and t['phase'] == 'recovery' and execution.enabled(self.cfg, 'deterministic_recovery'):
            self.close(t['id'], 'failed', summary='Report recovery completed from saved evidence without another model run.',
                       report={'status': 'failed', 'summary': 'Objective remains unverified; saved evidence retained.',
                               'checkpoint': execution.inspection(self.conn, t['id'])})
            return
        attempt = t["attempts"] + 1
        adapter = adapters.for_agent(self.cfg, t["agent"])
        run = dict(t)   # this launch's view of the row: max_turns becomes its allowance
        window = t["timeout_seconds"]
        if not self.budgeted(t):
            # Budgets off: ignore what budget logic queued (no budget prompt, no continuation
            # note, no tool-free recovery). A queued continuation still runs without the
            # approval unlock below: it was never the approved step.
            run.update(budget=None, phase=None, continuation=None, next_turns=None)
            # Quota recovery is independent of budget classes. A locked
            # continuation must never reissue an approved action as its brief.
            if t["phase"] and t["approval_id"]:
                run["objective"] = ("Continue only unfinished work from the saved session. Check prior results "
                                    "before acting. All actions are locked again. Do not repeat an approved action.")
        else:
            limits = budget.launch_limits(self.cfg, t)
            if limits is None:   # schedule() and retry_or_close() normally prevent this
                self.close(t["id"], "failed", error="its budget was spent before this run could start")
                return
            run["max_turns"], window = limits
            run["launch_seconds"] = window
        began = time.monotonic()
        ws = self.prepare_workdir(t, ws)
        prep = {'workdir_s': round(time.monotonic() - began, 2)}
        from . import images
        try:
            image_rows = images.selected_rows(self.conn, images.task_ids(self.conn, t['id']))
            ws = dict(ws, image_paths=[str(images.verify_original(self.cfg, row)) for row in image_rows])
        except ValueError as error:
            self.close(t['id'], 'blocked', error=f'Image reference unavailable: {error}')
            return
        if self.cfg.profile(t['profile']).get('preflight_publish'):
            try:
                self.publication_preflight(t, ws)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
                self.close(t['id'], 'blocked', error=f'Publication preflight: {error}')
                return
        gated = approvals.gated(self.cfg, t["profile"])
        # An owner approval belongs to the step it was given for; a budget continuation
        # (extension or report recovery) runs locked, and may ask again.
        unlocked = approvals.unlocked_for(self.conn, t) if gated and not t["phase"] else []
        began = time.monotonic()
        prompt = self.prompt_for(run, ws, unlocked) + scheduling.scope_note(self.cfg, self.conn, t) + force_resources.note(self.cfg, self.conn, t)
        prep.update(self._prep, prompt_s=round(time.monotonic() - began, 2))
        # Owner clarifications sent for this step before it starts are part of its instructions;
        # what arrives after this snapshot goes live or to the next step (steering.mark_launched).
        # Not gated on [steering].enabled: turning steering off stops new messages, never ones accepted.
        steer_ids, steer_text = steering.for_launch(self.conn, run)
        prompt += steer_text
        live = steering.live_supported(self.cfg, self.agent_kind(t), t)
        codex = isinstance(adapter, adapters.CodexAdapter)
        if live and codex:
            live = adapter.supports_live(run, ws)
        suffix = {"extension": f"-ext{t['extensions']}", "recovery": "-recovery"}.get(t["phase"], "")
        stem = self.cfg.logs_dir / f"task-{t['id']}-attempt-{attempt}{suffix}"
        prompt_path, log_path = stem.with_suffix(".prompt.md"), stem.with_suffix(".jsonl")
        prompt_path.write_text(prompt, encoding="utf-8")
        db.event(self.conn, t["id"], "prompt_composition", context.composition(prompt))
        began = time.monotonic()
        cmd = adapter.build(run, ws, unlocked, live=True) if live and codex else adapter.build(run, ws, unlocked)
        if live and not codex:
            cmd = adapter.with_live_steering(cmd)
        env = self.cfg.child_env()
        if isinstance(adapter, adapters.CodexAdapter) and adapter.home(run, ws):
            env["CODEX_HOME"] = str(adapter.home(run, ws))   # the home build() just prepared
        if t["source"] == "automerge-review":
            env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        watch_sha256 = None
        if gated:
            env = approvals.agent_env(self.cfg, t, unlocked, stem.with_suffix(".guard.jsonl"))
            # Before-state of watched paths, on disk so a daemon restart can still compare.
            watch_sha256 = approvals.write_watch(self.cfg, log_path, unlocked)
        env["ECHO_TASK_ID"] = str(t["id"])  # echoctl claim; and approvals refuse to come from a task
        profile = self.cfg.profile(t["profile"])
        if profile.get("scratch_state"):
            scratch = scratch_state_dir(t["id"], attempt)
            scratch.mkdir(parents=True, exist_ok=True)
            env["ECHO_STATE_DIR"] = str(scratch)
        if profile.get("protect_main"):
            # Before-state of main, on disk so a daemon restart can still compare. No
            # reading, no launch: the step would run without its tripwire.
            repo = ws.get("repo_path") or ws["path"]
            stem.with_suffix(".main.json").write_text(json.dumps(dict(self.main_state(repo), repo=str(repo))))
        version = adapters.cli_version(adapter.command)
        prep['adapter_s'] = round(time.monotonic() - began, 2)
        if self.shutdown_requested.is_set():
            return
        current = db.get(self.conn, t['id'])
        if self.lock_for(current) != admitted_lock:
            return  # resource scope changed during setup; readmit under the correct lock
        active = self.conn.execute("SELECT * FROM tasks WHERE status IN ('running','cancel_requested')").fetchall()
        if scheduling.wait(self.cfg, self.conn, current, active):
            return
        try:
            scheduling.reserve(self.cfg, self.conn, current)
        except ValueError:
            return
        if capacity.enabled(self.cfg):
            if force_resources.resource_wait(self.cfg, self.conn, current, capacity.sample(self.cfg)):
                return
        if not execution.admission(self.cfg, self.conn, t, reserve=True):
            return
        abort = os.urandom(32).hex() if gated and (steer_ids or unlocked) else ""
        launch_id = os.urandom(16).hex() if abort and codex and live else None
        if launch_id:
            env["ECHO_LAUNCH_ID"] = launch_id
        with _launch_barrier(gated, cmd, abort) as (command, fds, release):
            with open(prompt_path, "rb") as prompt_file, open(log_path, "wb") as out:
                # A live run reads its prompt (and later clarifications) from a pipe steering.Pump
                # owns; if this daemon stops, the pipe closes and the run finishes as it would have.
                proc = subprocess.Popen(command, pass_fds=fds, stdin=subprocess.PIPE if live else prompt_file, stdout=out,
                                        stderr=subprocess.STDOUT, cwd=ws["path"], env=env, start_new_session=True)
            try:
                now = time.time()
                identity = pid_started(proc.pid)
                running = Running(t["id"], proc.pid, proc, now + window, log_path, admitted_lock,
                                  tracker=budget.Tracker(self.agent_kind(t)), started=now)
                progress = {"phase": run["phase"] or "run", "allowance": run["max_turns"], "window": round(window)}
                self.conn.execute('BEGIN IMMEDIATE')
                current = db.get(self.conn, t['id'])
                cancelled = current['status'] in ('cancel_requested', 'cancelled')
                if unlocked and not cancelled:
                    if current["approval_id"] != t["approval_id"] or approvals.unlocked_for(self.conn, current) != unlocked:
                        raise RuntimeError("approval changed before launch")
                    approvals.mark(self.conn, current, "in_use")
                db.update(self.conn, t["id"], status='cancel_requested' if cancelled else 'running', attempts=attempt, pid=proc.pid,
                          pid_started=identity, log_path=str(log_path), started_at=now,
                          cli_version=version, error=None,
                          workdir=str(ws["path"]) if ws.get("repo_path") else None,
                          deadline=now + window, progress=json.dumps(progress))
                steering.mark_launched(self.cfg, self.conn, run, steer_ids, str(log_path), live)
                # No running row may outlive a crash with the preceding launch's authority.
                # Where preparation time went (queueing is created/queue_wait -> this launch).
                prep.update(total_s=round(time.monotonic() - launch_began, 2), prompt_chars=len(prompt))
                db.event(self.conn, t["id"], "started", {"attempt": attempt, "pid": proc.pid, "unlocked": unlocked,
                                                         "log_path": str(log_path), "started_at": now,
                                                         "watch_sha256": watch_sha256,
                                                         **({"abort_hash": hashlib.sha256(abort.encode()).hexdigest(),
                                                             "launch_id": launch_id,
                                                             "prompt_hash": hashlib.sha256(prompt.encode()).hexdigest()}
                                                            if abort else {}),
                                                         **({"budget": progress} if run["budget"] else {}),
                                                         "prep": prep,
                                                         "cmd": [c if len(c) < 200 else c[:200] + "…" for c in cmd]})
                self.conn.execute('COMMIT')
                # Workers return this handle even if later setup fails. Never
                # release an approved process before the scheduler owns it.
                self.running[t["id"]] = running
                if release is not None and not cancelled:
                    os.write(release, b"1")
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.execute('ROLLBACK')
                proc.terminate()
                if live:
                    proc.stdin.close()
                raise
        if self.cfg.daemon.get("keep_awake", True):
            try:
                running.keepawake = subprocess.Popen(["caffeinate", "-i", "-w", str(proc.pid)],
                                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                log.warning('task %s: keep-awake unavailable; retaining the launched agent', t['id'])
        if live and gated and cancelled:
            proc.stdin.close()
        elif live:
            steering.Pump(self.cfg, t["id"], log_path, proc, prompt, codex=codex).start()
        if cancelled:
            self.kill(self.running[t['id']], 'cancelled by owner')
        log.info("task %s: started %s attempt %s pid %s", t["id"], t["agent"], attempt, proc.pid)

    # ----------------------------------------------------- monitoring/limits
    def handle_cancels(self) -> None:
        for t in self.conn.execute("SELECT id FROM tasks WHERE status='cancel_requested'").fetchall():
            r = self.running.get(t["id"])
            if r and r.kill_sent_at is None:
                self.kill(r, "cancelled by owner")
            elif not r:
                if self.workers and any(j.task_id == t['id'] for j in self.workers.active_tasks()):
                    continue  # setup/finalization will observe the cancellation
                self.close(t["id"], "cancelled", summary="cancelled before it started")

    def kill(self, r: Running, reason: str) -> None:
        log.info("task %s: stopping agent (%s)", r.task_id, reason)
        if execution.enabled(self.cfg, 'progress_reports'):
            try:
                task = db.get(self.conn, r.task_id)
                if self.workers:
                    progress = json.loads(task['progress'] or '{}')
                elif r.tracker:
                    r.tracker.feed_file(r.log_path)
                    progress = r.tracker.snapshot()
                else:
                    progress = {}
                execution.checkpoint(self.conn, task, progress, time.time(), reason=reason)
            except Exception:
                log.exception('task %s: checkpoint before stop failed', r.task_id)
        r.kill_sent_at, r.kill_reason = time.time(), reason
        db.event(self.conn, r.task_id, "kill", reason)
        try:
            if self.signal_owned(r):
                os.killpg(r.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass  # macOS gives EPERM for a group of only zombies

    def signal_owned(self, r):
        # An unreaped live Popen child cannot have a reused PID. Re-adopted
        # processes need their persisted start identity before any group signal.
        if r.proc is not None:
            return r.proc.poll() is None
        task = db.get(self.conn, r.task_id)
        return bool(task['pid_started'] and pid_started(r.pid) == task['pid_started'])

    def is_alive(self, r: Running) -> tuple[bool, int | None]:
        if r.proc is not None:
            rc = r.proc.poll()
            return rc is None, rc
        task = db.get(self.conn, r.task_id)
        current = pid_started(r.pid)
        if task['pid_started'] and current and current != task['pid_started']:
            db.add_hold(self.conn, r.task_id, 'Recorded process PID was reused; cleanup unverified')
            return False, None
        try:
            os.kill(r.pid, 0)
        except (ProcessLookupError, PermissionError):  # EPERM: pid now belongs to someone else
            return False, None
        try:  # reap if it happens to be our child after all
            pid, status = os.waitpid(r.pid, os.WNOHANG)
            if pid:
                return False, os.waitstatus_to_exitcode(status)
        except ChildProcessError:
            pass
        return True, None

    def reap(self) -> None:
        now = time.time()
        for task_id, r in list(self.running.items()):
            alive, rc = self.is_alive(r)
            if alive:
                try:
                    self.observe(r, now)
                except Exception:  # noqa: BLE001 - live activity is informational; never stop the loop
                    log.exception("task %s: reading live activity failed", task_id)
                if r.kill_sent_at is None and now > r.deadline:
                    self.kill(r, "timed out")
                elif r.kill_sent_at and now - r.kill_sent_at > KILL_GRACE_SECONDS:
                    try:
                        if self.signal_owned(r):
                            os.killpg(r.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                continue
            if r.keepawake and r.keepawake.poll() is None:
                r.keepawake.terminate()
            t = db.get(self.conn, task_id)
            forced = ('timed_out' if r.kill_reason == 'timed out' else
                      'cancelled' if r.kill_reason == 'cancelled by owner' else None)
            stopped = r.kill_reason if r.kill_reason and (r.kill_reason.startswith(LOOP_STOP) or r.kill_reason == OPERATION_STOP) else None
            args = ((rc,), {'forced': forced, 'stopped': stopped})
            if self.workers:
                if self.workers.submit(('task', task_id), 'finalize', task_id=task_id, lock=r.lock, args=args):
                    del self.running[task_id]
                # On rejected admission retain the exited Running reservation so
                # the next tick retries; a lowered launch cap cannot lose it.
                continue
            del self.running[task_id]
            # The same durable intent Workers.submit records: a crash during finalize leaves the
            # step running, and recover() re-finalizes it with these arguments (a timeout stays a
            # timeout), not as an ordinary interrupted exit.
            db.event(self.conn, task_id, 'finalization_queued',
                     {'log_path': t['log_path'], 'started_at': t['started_at'], 'args': args})
            self.finalize(t, *args[0], **args[1])

    def observe(self, r: Running, now: float) -> None:
        """Live activity: read what the agent logged since the last tick and, every few
        seconds or on a new turn, write a summary (turns, last tool, signals) to the task
        row for echoctl show and the voice tools. With loop_action = "stop", a loop signal
        ends a budgeted run early (it then gets a report recovery)."""
        if r.tracker is None:
            return
        if self.workers and execution.enabled(self.cfg, 'progress_reports'):
            # The observer owns live log ingestion. Read its saved snapshot for
            # the loop policy rather than parsing every native event twice.
            t = db.get(self.conn, r.task_id)
            progress = json.loads(t['progress'] or '{}')
            if self.command_limit(r, t, progress):
                return
            conf = budget.conf(self.cfg) or {}
            if (self.budgeted(t) and conf.get('loop_action', 'observe') == 'stop' and
                    r.kill_sent_at is None and t['phase'] != 'recovery' and progress.get('signals')):
                self.kill(r, f"{LOOP_STOP}: {'; '.join(progress['signals'])}")
            return
        r.tracker.feed_file(r.log_path)
        turns = r.tracker.turns
        if turns == r.saved_turns and now - r.saved_at < PROGRESS_SECONDS:
            return
        t = db.get(self.conn, r.task_id)
        try:
            progress = json.loads(t["progress"]) if t["progress"] else {}
        except json.JSONDecodeError:
            progress = {}
        progress.update(r.tracker.snapshot(), elapsed=round(now - r.started))
        if self.command_limit(r, t, progress):
            return
        execution.live_quota(self.cfg, self.conn, t, r.tracker.quota_windows, now,
                             accepted=bool(r.tracker.last_text or r.tracker.tool_calls))
        db.update(self.conn, r.task_id, progress=json.dumps(progress))
        execution.progress_report(self.cfg, self.conn, t, progress, now)
        r.saved_at, r.saved_turns = now, turns
        conf = budget.conf(self.cfg) or {}
        if (self.budgeted(t) and conf.get("loop_action", "observe") == "stop" and r.kill_sent_at is None
                and t["phase"] != "recovery" and progress["signals"]):
            self.kill(r, f"{LOOP_STOP}: {progress['signals'][0]}")

    # ------------------------------------------------------------ outcomes
    def command_limit(self, running, task, progress):
        cap = self.cfg.raw.get('execution', {}).get('max_codex_commands_per_task', 0)
        if not cap or self.agent_kind(task) != 'codex' or running.kill_sent_at is not None:
            return False
        charged = task['log_path'] and task['log_path'] == task['accounted_log']
        used = (task['operations_used'] or 0) + (0 if charged else progress.get('tool_calls', 0))
        if used < cap:
            return False
        self.kill(running, OPERATION_STOP)
        return True

    def account(self, t, outcome, tracker: budget.Tracker) -> None:
        """Charge this launch to the row's totals (every task, budgeted or not: it is also what
        the owner sees). Turns are model responses counted in the log, the way Claude counts
        them; the provider's num_turns is the fallback when the log holds none. Claude reports
        a resumed session's cost cumulatively, so only the increase since the session's last
        launch is added (observation only: no cost cap is enforced)."""
        if t['log_path'] and t['accounted_log'] == t['log_path']:
            return  # restart after charging but before publishing/closing the same run
        now = time.time()
        active = max(0.0, now - (t["started_at"] or now))
        cost, extra = tracker.cost, 0.0
        if isinstance(cost, (int, float)):
            base = None
            if t["resume_session"] and outcome.session_id == t["resume_session"]:
                prev = self.conn.execute(
                    "SELECT session_cost FROM tasks WHERE session_id=? AND session_cost IS NOT NULL "
                    "AND id<=? ORDER BY id DESC LIMIT 1", (outcome.session_id, t["id"])).fetchone()
                base = prev["session_cost"] if prev else None
            extra = max(0.0, cost - (base or 0.0)) if base is not None and cost >= base else cost
        snap = dict(tracker.snapshot(), elapsed=round(active))
        try:
            progress = dict(json.loads(t["progress"]) if t["progress"] else {}, **snap)
        except json.JSONDecodeError:
            progress = snap
        db.update(self.conn, t["id"], turns_used=(t["turns_used"] or 0) + tracker.turns,
                  operations_used=(t['operations_used'] or 0) + tracker.tool_calls,
                  active_seconds=(t["active_seconds"] or 0) + active,
                  cost_usd=(t["cost_usd"] or 0) + extra,
                  session_cost=cost if isinstance(cost, (int, float)) else t["session_cost"],
                  progress=json.dumps(progress), accounted_log=t['log_path'])

    def finalize(self, t, returncode, interrupted=False, forced: str | None = None,
                 stopped: str | None = None) -> None:
        if stopped == OPERATION_STOP:
            forced = 'failed'
        if t['status'] == 'cancel_requested':
            forced = 'cancelled'
        adapter = adapters.for_agent(self.cfg, t["agent"])
        if isinstance(adapter, adapters.CodexAdapter) and t["log_path"]:
            # Before a retry can snapshot this task's pending messages. This also
            # runs for a re-adopted process whose original pump no longer exists.
            steering.finish_codex(self.cfg, self.conn, t["id"], t["log_path"])
        outcome = adapter.read(Path(t["log_path"])) if t["log_path"] else adapters.RunOutcome()
        tracker = budget.Tracker.from_log(t["log_path"], self.agent_kind(t)) if t["log_path"] \
            else budget.Tracker(self.agent_kind(t))
        report = parse_report(outcome.final_text)
        # Declared refusal tests are judged from the full native log's executions of their
        # declared commands. Work the agent called blocked is never published, so publishing
        # profiles keep its status.
        probes = [o['command'] for o in json.loads(t['outcome_plan'] or '[]') if o.get('command')]
        runs = (execution.probe_runs(t['log_path'], self.agent_kind(t), probes)
                if probes and t['log_path'] else None)
        report = execution.outcome_coverage(self.conn, t, report, runs,
                                            reclassify=not self.cfg.profile(t["profile"]).get("daemon_publishes"))
        text = re.sub(r"```echo-report.*?```", "", outcome.final_text or "", flags=re.S).strip()
        db.update(self.conn, t["id"], session_id=outcome.session_id or t["session_id"],
                  result_text=text or None, model_used=outcome.stats.get("model_used"))
        note_context.acknowledge(self.conn, t, outcome)
        if outcome.stats.get('context'):
            db.event(self.conn, t['id'], 'session_context', outcome.stats['context'])
        launch_problem = steering.confirm_launch(self.cfg, self.conn, t, outcome, tracker, report)
        self.account(t, outcome, tracker)
        t = db.get(self.conn, t["id"])
        db.event(self.conn, t["id"], "exited", {"returncode": returncode, "stats": outcome.stats,
                                                "provider_error": outcome.error,
                                                "has_report": report is not None,
                                                "turns": tracker.turns, "tool_calls": tracker.tool_calls,
                                                **({"signals": tracker.signals()} if tracker.signals() else {}),
                                                **({"stopped": stopped} if stopped else {})})
        flags = self.model_mismatch(t, adapter, outcome)
        if launch_problem:
            flags.append(launch_problem)
        retained = [r['resource'] for r in force_resources.leases(self.conn) if r['task_id'] == t['id']]
        if retained:
            flags.append('Shared operation cleanup is unverified; retain leases and reconcile: ' + ', '.join(retained))
        cleanup_pending = execution.enabled(self.cfg, 'process_inventory') and not operations.final_process_check(
            self.conn, t, retry=not (forced or stopped))
        if approvals.gated(self.cfg, t["profile"]):
            flags += self.check_gates(t)
            approvals.mark(self.conn, t, "used")
        profile = self.cfg.profile(t["profile"])
        if profile.get("protect_main") and t["log_path"]:
            flags += self.check_main(t)
        if cleanup_pending:
            flags.append(operations.PROCESS_HOLD)
        if profile.get("scratch_state"):
            shutil.rmtree(scratch_state_dir(t["id"], t["attempts"]), ignore_errors=True)
        if report and report["status"] == "needs_approval":
            if not approvals.gated(self.cfg, t["profile"]):
                report = dict(report, status="needs_decision")
                flags.append("asked for an owner approval, but its profile has no approval step")
        if db.get(self.conn, t['id'])['status'] == 'cancel_requested':
            forced = 'cancelled'
        if (profile.get("daemon_publishes") and not flags and not forced and not stopped
                and report and report["status"] == "done"):
            problem = self.publish(db.get(self.conn, t["id"]), report)
            if problem:
                flags.append(f"Echo couldn't publish this step's work: {problem}")
            if db.get(self.conn, t['id'])['status'] == 'cancel_requested':
                forced = 'cancelled'
        agent_report = report   # what the agent itself reported; a flag summary below is not one
        # Flags that only record unverified cleanup (leases, registered children) end with
        # their cause through process reconciliation; every other flag is a safety stop.
        substantive = [f for f in flags if not operations.cleanup_flags(f)]
        # A normal non-publishing success can wait for the observer without inventing
        # an owner question. Only the daemon writes the pending marker (tasks.error)
        # with the terminal record. Never replay a review, approval or publication.
        process_only = flags == [operations.PROCESS_HOLD]
        pending = (process_only and not t['hold']
                   and not (forced or stopped or interrupted or outcome.error) and returncode == 0
                   and report is not None and report['status'] == 'done'
                   and not (profile.get('daemon_publishes') or profile.get('protect_main'))
                   and t['source'] not in ('automerge-review', 'automerge-fix')
                   and self.conn.execute('SELECT 1 FROM process_inventory WHERE task_id=? AND log_path=? LIMIT 1',
                                         (t['id'], t['log_path'])).fetchone() is not None)
        if pending or (process_only and report and
                       report['status'] in ('needs_decision', 'blocked', 'failed') and not (forced or stopped)):
            db.add_hold(self.conn, t['id'], operations.PROCESS_HOLD)
            if pending:
                report = dict(report, status='blocked')
        elif flags:
            # Safety stop, whatever the agent reported (or didn't): no retry, and steps queued
            # behind this one wait until the owner responds (an answer, an approval, or
            # echoctl release). Cleanup-only flags wait for reconciliation instead.
            db.add_hold(self.conn, t["id"], *flags)
            db.event(self.conn, t["id"], "flagged", flags)
            notify(self.cfg, f"Echo task #{t['id']} stopped for a look", "; ".join(flags)[:200])
            asked = report.get("approval") if report and report["status"] == "needs_approval" else None
            report = dict(report or {"summary": (outcome.final_text or "")[-1500:] or None},
                          status="needs_decision", questions=[
                *flags, *((report or {}).get("questions") or []),
                *([f"It also asked for approval ({asked.get('category')}): {asked.get('action')}. "
                   "Reply to continue; that request was not recorded."] if isinstance(asked, dict) else [])])
        if (flags and not substantive and agent_report is None and self.budgeted(t)
                and (forced == "timed_out" or (not forced and outcome.error == "error_max_turns"))):
            # A productive turn or time stop that also left cleanup unverified (review #495, R5):
            # the summary above is Echo's, not the agent's answer, so it takes the ordinary
            # continuation path below. The cleanup hold keeps any continuation queued until
            # reconciliation proves the processes gone (resume_deferred, scheduling hold check).
            report = None
        if execution.finished(self.cfg, self.conn, t, report, safe=not flags, forced=bool(forced or stopped)):
            return
        if db.get(self.conn, t['id'])['status'] == 'cancel_requested':
            forced = 'cancelled'   # accepted while the quota telemetry was read: no quota wait, no retry
        if t["source"] == "automerge-review" and not flags and not forced:
            from .reviewer_routing import task_quota
            quota = task_quota(t, self.cfg)
            if report is None and quota and quota.get("rejected"):
                self.close(t["id"], "failed", summary="Provider quota exhausted; review routing will defer or select an eligible reviewer",
                           error="provider quota exhausted (no verdict)")
                return
        if execution.enabled(self.cfg, 'quota_admission') and not flags and not forced and not report:
            quota = execution.final_quota(self.cfg, self.conn, t)
            if quota and quota.get('rejected'):
                self.close(t['id'], 'blocked', summary='Provider quota remains exhausted after bounded recovery; '
                           'saved work and resource usage are retained.', error='quota recovery limit reached')
                return
        budgeted = self.budgeted(t) and not substantive   # a safety stop is never continued automatically
        reported = agent_report is not None               # an agent's own report is never continued over
        if budgeted and forced == "timed_out" and not report:
            if execution.enabled(self.cfg, 'deterministic_recovery') and approvals.gated(self.cfg, t['profile']):
                # The deterministic close below releases claims unless a hold exists. A timed-out
                # gated step's process cleanup is unverified, so hold first, as the forced path does.
                db.add_hold(self.conn, t['id'], 'Process cleanup unverified after stop; retain claims until reconciled')
            if self.continue_budget(t, outcome, tracker, OUT_OF_TIME, allow_extension=False):
                return
        if budgeted and stopped and not report:
            if approvals.gated(self.cfg, t['profile']):
                db.add_hold(self.conn, t['id'], 'Process cleanup unverified after resource stop; retain claims until reconciled')
            if self.continue_budget(t, outcome, tracker, f"was stopped by Echo ({stopped})",
                                    allow_extension=False, auto=False):
                return
            self.close(t["id"], "failed", summary=outcome.final_text and outcome.final_text[-500:],
                       error=f"stopped by Echo: {stopped}")
            return
        if forced:
            if execution.enabled(self.cfg, 'deterministic_recovery'):
                if approvals.gated(self.cfg, t['profile']):
                    db.add_hold(self.conn, t['id'], 'Process cleanup unverified after stop; retain claims until reconciled')
                report = dict(report or {}, status=forced,
                              summary=f'Execution {forced}; saved evidence retained, cleanup of descendants unverified.',
                              partial_text=outcome.final_text, checkpoint=execution.inspection(self.conn, t['id']))
            self.close(t["id"], forced, summary=outcome.final_text and outcome.final_text[-500:],
                       report=report, continue_with=(t, outcome, tracker, OUT_OF_TIME)
                       if budgeted and forced == "timed_out" and not reported else None)
        elif report and report["status"] == "needs_approval":
            aid = approvals.request(self.cfg, self.conn, db.get(self.conn, t["id"]), report)
            if aid is None:
                self.close(t["id"], "needs_decision", summary=report.get("summary"), report=report,
                           error="asked for approval without a known category and an action")
            else:
                self.close(t["id"], "needs_approval", summary=report.get("summary"),
                           report=dict(report, approval_id=aid))
                self.dialogs.show(aid)
        elif report:
            waiting = operations.CLEANUP_PENDING if pending else None
            self.close(t["id"], report["status"], summary=waiting or report.get("summary"), report=report,
                       error=waiting)
        elif outcome.final_text and not outcome.error:
            # Finished cleanly but ignored the report contract: keep the text,
            # flag it for the owner rather than guessing success.
            self.close(t["id"], "needs_decision", summary=outcome.final_text[-1500:],
                       error="agent finished without an echo-report block; review the result")
        elif budgeted and outcome.error == "error_max_turns":
            # Out of turns: a bounded extension if it was making progress, else a report recovery.
            if not self.continue_budget(t, outcome, tracker, "ran out of turns", allow_extension=True):
                self.close(t["id"], "failed", summary=outcome.final_text and outcome.final_text[-500:],
                           error=f"hit limit: {outcome.error} (budget {t['budget']}: {t['turns_used']} of "
                                 f"{t['total_turns']} turns used"
                                 + (", during report recovery" if t["phase"] == "recovery" else "") + ")",
                           continue_with=(t, outcome, tracker, "ran out of turns"))
        elif outcome.error in ("error_max_turns", "error_max_budget_usd"):
            # Agent-level limit: retrying would just repeat it.
            self.close(t["id"], "failed", error=f"hit limit: {outcome.error}")
            if (t["source"] == "voice-consult" and outcome.error == "error_max_turns"
                    and db.get(self.conn, t["id"])["status"] == "failed"   # not one that ended cancelled
                    and outcome.session_id and t["objective"] != WRAP_UP):
                # Someone is waiting for a spoken answer: ask for one from what it found.
                fid = db.create_followup(self.conn, db.get(self.conn, t["id"]), "", source="voice-consult",
                                         objective=WRAP_UP, max_turns=3)
                log.info("task %s: out of turns; wrap-up answer requested as #%s", t["id"], fid)
        else:
            reason = "daemon restarted while agent was running" if interrupted else \
                f"agent exited (code {returncode}) without a result: {outcome.error or 'see log'}"
            self.retry_or_close(t, reason, session_id=outcome.session_id)

    # ------------------------------------------------------------ budget continuations
    def continue_budget(self, t, outcome, tracker: budget.Tracker, why: str, allow_extension: bool,
                        auto: bool = True) -> bool:
        """Relaunch this same task, resuming its session: a bounded extension when it was
        still making progress, otherwise one tool-free report recovery. False when neither
        applies (no session to resume, already recovering, nothing left). With
        deterministic_recovery the task closes with its saved checkpoint instead, and a
        productive turn or time stop (auto, never a stop Echo made) may get an automatic
        continuation."""
        session = outcome.session_id or t["session_id"]
        if not session:
            return False
        turns, reason = budget.extension(self.cfg, t, tracker) if allow_extension else (0, None)
        if turns:
            if not self.schedule(t, session, "extension", turns, budget.extension_note(self.cfg, t, turns, reason),
                                 extensions=(t["extensions"] or 0) + 1):
                return True   # cancelled: closed, nothing queued
            db.event(self.conn, t["id"], "budget_extension", {"turns": turns, "why": reason,
                                                              "used": t["turns_used"], "total": t["total_turns"]})
            log.info("task %s: %s; extended by %s turns (%s)", t["id"], why, turns, reason)
            return True
        if t["phase"] == "recovery" or not budget.can_recover(self.cfg, t):
            return False
        if execution.enabled(self.cfg, 'deterministic_recovery'):
            detail = execution.inspection(self.conn, t['id'])
            self.close(t['id'], 'failed', summary=f'Execution {why}; saved checkpoint retained. Objective not verified.',
                       report={'status': 'failed', 'summary': f'Execution {why}; objective not verified.',
                               'questions': [], 'changed': [], 'verification': detail,
                               'partial_text': outcome.final_text or tracker.last_text,
                               'next_step': 'Resume only the unfinished objective after examining saved artifacts.'},
                       continue_with=(t, outcome, tracker, why) if auto else None)
            return True
        if not self.schedule(t, session, "recovery", budget.reserve_turns(self.cfg),
                             budget.recovery_note(self.cfg, t, why, refused=reason)):
            return True   # cancelled: closed, nothing queued
        db.event(self.conn, t["id"], "report_recovery", {"why": why, "extension_refused": reason,
                                                         "used": t["turns_used"], "total": t["total_turns"]})
        log.info("task %s: %s; report recovery queued%s", t["id"], why, f" ({reason})" if reason else "")
        return True

    def auto_continue(self, t, outcome, tracker: budget.Tracker, why: str) -> int | None:
        """After a turn or time stop closed `t` unfinished, queue one follow-up step that
        resumes its session with a fresh budget of the same class (db.create_followup, the
        owner-reply mechanism; the existing scheduler, locks and admission run it). At most
        [budgets].max_auto_continuations in a row per instruction, and only while the run was
        still making progress. Returns the new task id, or None (an `auto_continue_refused`
        event says why when the feature is on)."""
        cap = budget.max_auto_continuations(self.cfg)
        if not cap or not self.budgeted(t):
            return None
        # One write transaction from the follower check to the insert (and its checklist):
        # owner replies select their target and insert under the same lock (db.reply_target
        # callers), so a reply either lands first (and this refuses) or queues behind this step.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            fid = self._auto_continue(t, outcome, tracker, why, cap)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return fid

    def _auto_continue(self, t, outcome, tracker: budget.Tracker, why: str, cap: int,
                       cleanup_verified: bool = False) -> int | None:
        row = db.get(self.conn, t["id"])
        session = outcome.session_id or row["session_id"]
        chain, step = 0, row
        while step and step["source"] in AUTO_SOURCES:
            chain += 1
            step = db.get(self.conn, step["parent_id"]) if step["parent_id"] else None
        later = self.conn.execute(
            "SELECT 1 FROM tasks WHERE parent_id=? OR depends_on=? UNION ALL "
            "SELECT 1 FROM task_dependencies WHERE dependency_id=? UNION ALL "
            "SELECT 1 FROM research_links WHERE research_task=? LIMIT 1",
            (row["id"], row["id"], row["id"], row["id"])).fetchone()
        refused = (
            "a safety stop or hold is waiting for the owner" if row["hold"] else
            "it was cancelled" if row["status"] in ("cancel_requested", "cancelled") else
            f"its source ({row['source']}) has its own continuation rules" if row["source"] in NO_AUTO_SOURCES else
            "it was already the report recovery" if t["phase"] == "recovery" else
            "it left no session to resume" if not session else
            "another step is already queued behind it" if later else
            # A time stop's process cleanup is unverified on approval-gated profiles (force_dev):
            # PR #78 retains claims there, so the owner reconciles before anything resumes.
            "process cleanup after a time stop is unverified on an approval-gated profile"
            if why == OUT_OF_TIME and approvals.gated(self.cfg, row["profile"]) and not cleanup_verified else
            "; ".join(tracker.signals()) if tracker.signals() else
            f"no new results in its last {min(budget.WINDOW, tracker.units)} "
            f"{'commands' if tracker.kind == 'codex' else 'turns'}" if not tracker.progressing() else
            f"it already had {chain} automatic continuation(s) in a row (limit {cap})" if chain >= cap else
            None)
        if refused:
            db.event(self.conn, row["id"], "auto_continue_refused", {"why": why, "refused": refused})
            # Refused only because cleanup was unverified, and the run was productive: resume it
            # once process reconciliation proves cleanup (resume_deferred), not on the owner's time.
            cleanup_only = (row["hold"] and set(operations.cleanup_flags(row["hold"])) and
                            operations.without_flags(row["hold"], operations.cleanup_flags(row["hold"])) is None) or (
                not row["hold"] and why == OUT_OF_TIME and approvals.gated(self.cfg, row["profile"]))
            if (cleanup_only and session and not later and row["status"] not in ("cancel_requested", "cancelled")
                    and t["phase"] != "recovery" and row["source"] not in NO_AUTO_SOURCES
                    and not tracker.signals() and tracker.progressing() and chain < cap):
                db.event(self.conn, row["id"], "auto_continue_deferred", {"why": why, "until": "cleanup verified"})
            log.info("task %s: %s; no automatic continuation (%s)", row["id"], why, refused)
            return None
        source = "voice-auto-continue" if (row["source"] or "").startswith("voice") else "auto-continue"
        # A voice-origin chain is not counted against the daily or runaway counts of spoken
        # instructions.
        fid = db.create_followup(self.conn, row, "", source=source,
                                 objective=budget.auto_continue_note(row, chain + 1, cap, why, tracker))
        if row["outcome_plan"]:   # the same objective: its requested outcome checklist still applies
            db.update(self.conn, fid, outcome_plan=row["outcome_plan"])
        db.event(self.conn, row["id"], "auto_continued", {"task": fid, "why": why, "number": chain + 1,
                                                          "limit": cap, "evidence": tracker.recent_evidence()})
        log.info("task %s: %s while progressing; automatic continuation %s of %s queued as #%s",
                 row["id"], why, chain + 1, cap, fid)
        return fid

    def resume_deferred(self) -> None:
        """Queue continuations deferred only for unverified cleanup, once reconciliation lifted it."""
        now = time.monotonic()
        if now - getattr(self, '_deferred_at', 0) < 15:
            return
        self._deferred_at = now
        rows = self.conn.execute(
            "SELECT t.*, e.detail AS deferred_detail FROM tasks t JOIN events e ON e.task_id=t.id "
            "AND e.kind='auto_continue_deferred' WHERE (t.hold IS NULL OR t.hold='') AND NOT EXISTS "
            "(SELECT 1 FROM events x WHERE x.task_id=t.id AND x.id>e.id "
            "AND x.kind IN ('auto_continued','auto_continue_resumed'))").fetchall()
        for row in {r['id']: r for r in rows}.values():
            if row['status'] not in db.TERMINAL or not row['log_path']:
                continue
            try:
                why = json.loads(row['deferred_detail'] or '{}').get('why') or OUT_OF_TIME
            except (TypeError, ValueError):
                why = OUT_OF_TIME
            # The consumed marker commits with its outcome (a queued continuation or a recorded
            # refusal) in one transaction; a failure anywhere leaves the deferral to retry on the
            # next pass (review #495, R3).
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                current = db.get(self.conn, row['id'])
                if current['hold'] or current['status'] not in db.TERMINAL:
                    self.conn.execute("ROLLBACK")   # changed since the scan: look again next pass
                    continue
                tracker = budget.Tracker.from_log(row['log_path'], self.agent_kind(row))
                outcome = SimpleNamespace(session_id=row['session_id'])
                fid = self._auto_continue(current, outcome, tracker, why,
                                          budget.max_auto_continuations(self.cfg), cleanup_verified=True)
                db.event(self.conn, row['id'], 'auto_continue_resumed', {'by': 'cleanup verified', 'task': fid})
                self.conn.execute("COMMIT")
            except BaseException as error:
                self.conn.execute("ROLLBACK")
                if not isinstance(error, Exception):
                    raise
                # One deferral must not block the others; it stays deferred and retries.
                log.exception("task %s: deferred continuation failed; will retry", row['id'])

    def schedule(self, t, session: str, phase: str, turns: int, note: str, **fields) -> bool:
        """Requeue the row for a continuation. A continuation isn't an infra attempt, so
        attempts is stepped back by the one launch() adds; an infra failure during the
        continuation still uses up an attempt, so retries stay finite.

        One conditional statement: a cancellation accepted after finalize's last check is
        never replaced by 'queued'. The step then ends cancelled, with no further launch
        (False). A cancel arriving after the requeue cancels the queued row as usual."""
        sets = dict(status="queued", pid=None, pid_started=None, resume_session=session,
                    attempts=max(0, t["attempts"] - 1), phase=phase, next_turns=turns, continuation=note,
                    error=None, **fields)
        cols = ", ".join(f"{k}=?" for k in sets)
        if self.conn.execute(f"UPDATE tasks SET {cols} WHERE id=? AND status != 'cancel_requested'",
                             (*sets.values(), t["id"])).rowcount:
            return True
        self.close(t["id"], "cancelled", summary="Cancelled by the owner before Echo could continue it.")
        log.info("task %s: cancelled before its %s was queued", t["id"], phase)
        return False

    def model_mismatch(self, t, adapter, outcome) -> list[str]:
        """A step that ran on something other than what was asked for is flagged, never
        silently accepted (the owner chooses models deliberately)."""
        used = outcome.stats
        if isinstance(adapter, adapters.CodexAdapter):
            want = adapter.expected(t)
            if not used.get("model_used"):
                db.event(self.conn, t["id"], "model_unverified", "no Codex session file found")
                if self.cfg.profile(t["profile"]).get("sandbox_bash"):
                    return ["Codex infrastructure run could not be verified from its session file"]
                return []
            return [f"Codex ran with {k} '{used.get(k + '_used')}', not '{want[k]}'"
                    for k in ("model", "effort", "sandbox") if want[k] and used.get(k + "_used") != want[k]]
        ids = self.cfg.agent(t["agent"]).get("model_ids", {})
        alias = t["model"] or self.cfg.agent_defaults(t["agent"])[0]
        if alias in ids and used.get("model_used") and not used["model_used"].startswith(ids[alias]):
            return [f"asked for {alias} ({ids[alias]}) but ran {used['model_used']}"]
        return []

    def check_gates(self, t) -> list[str]:
        """Compare watched paths with the step's before-state, and collect wrapper refusals."""
        stem = Path(t["log_path"]).with_suffix("")
        found = approvals.watched_changes(self.cfg, t, self.conn)
        # Every gated launch writes its watch file; without it nothing proves the step changed
        # nothing (review #564), so it is a safety stop, as for a deferred success that can't recheck.
        flags = (approvals.flag_changes(self.conn, t, found) if found is not None
                 else ["Could not recheck watched files: the step's watch evidence is missing or unreadable"])
        try:
            refused = [json.loads(l) for l in stem.with_suffix(".guard.jsonl").read_text().splitlines()
                       if '"blocked": "' in l]
        except OSError:
            refused = []
        if refused:
            db.event(self.conn, t["id"], "guard_refused", [" ".join(r["cmd"])[:200] for r in refused[:20]])
        return flags

    # ------------------------------------------------------------ main tripwire
    def _git(self, repo, *args, timeout=60, check=False) -> subprocess.CompletedProcess:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           timeout=timeout, env=self.cfg.child_env())
        if check and r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[:300]}")
        return r

    def main_state(self, repo) -> dict:
        """main on GitHub (ls-remote) and the local main branch of the owner's checkout."""
        r = self._git(repo, "ls-remote", "origin", "refs/heads/main")
        if r.returncode != 0 or not r.stdout.split():
            raise RuntimeError(f"can't read main on origin: {(r.stderr or 'no such branch').strip()[:200]}")
        return {"remote": r.stdout.split()[0], "local": self.local_main(repo)}

    def local_main(self, repo) -> str | None:
        """The owner's local main, or None only when the ref storage confirms there is none.
        (git for-each-ref exits 0 while skipping a broken ref, so it can't tell.)"""
        gitdir = Path(repo) / ".git"
        if not gitdir.is_dir():
            raise RuntimeError(f"can't read the local main: {gitdir} is not a git folder")
        try:
            packed = (gitdir / "packed-refs").read_text()
        except FileNotFoundError:
            packed = ""
        except OSError as e:
            raise RuntimeError(f"can't read the local main: {e}") from e
        try:  # only "no such file" means absent; Path.exists() would hide a permission error
            (gitdir / "refs" / "heads" / "main").lstat()
            loose = True
        except FileNotFoundError:
            loose = False
        except OSError as e:
            raise RuntimeError(f"can't read the local main: {e}") from e
        listed = loose or any(
            line.split()[-1:] == ["refs/heads/main"] for line in packed.splitlines()
            if line and not line.startswith(("#", "^")))
        if not listed:
            return None
        r = self._git(repo, "rev-parse", "-q", "--verify", "refs/heads/main^{commit}")
        if r.returncode != 0 or not r.stdout.strip():
            raise RuntimeError(f"can't read the local main: {(r.stderr or 'it does not resolve to a commit').strip()[:200]}")
        return r.stdout.strip()

    def check_main(self, t) -> list[str]:
        """protect_main: while the step ran, GitHub's main may only move forward by GitHub
        merges (the owner's or Echo's automerge), and the owner's local main may only move to
        commits already on GitHub's main (a pull). Anything else, including not being able
        to tell, is a safety stop. A tripwire, not a wall: GitHub branch protection needs a
        paid plan for this private repo."""
        stem = Path(t["log_path"]).with_suffix("")
        try:
            before = json.loads(stem.with_suffix(".main.json").read_text())
        except (OSError, json.JSONDecodeError):
            return ["main's state from before this step is missing, so Echo can't tell whether it moved"]
        try:
            flags, now = self._check_main(before)
        except Exception as e:  # noqa: BLE001 - a failed check must still finish the step
            log.exception("task %s: main check failed", t["id"])
            flags, now = [f"couldn't check main after this step: {e}"], None
        db.event(self.conn, t["id"], "main_checked", {"before": before, "after": now, "flags": flags})
        return flags

    def _check_main(self, before: dict) -> tuple[list[str], dict]:
        repo = before["repo"]
        now = self.main_state(repo)
        flags = []
        if now["remote"] != before["remote"]:
            problem = self.unverified_main_moves(repo, before["remote"], now["remote"])
            if problem:
                flags.append(f"main on GitHub moved during this step ({before['remote'][:7]} -> "
                             f"{now['remote'][:7]}) {problem}")
        if now["local"] != before["local"]:
            if not now["local"]:
                flags.append(f"the local main branch in {repo} was deleted during this step")
            else:
                with GIT_LOCK:
                    self._git(repo, "fetch", "--quiet", "origin", "main", timeout=120, check=True)
                if self._git(repo, "merge-base", "--is-ancestor", now["local"], now["remote"]).returncode != 0:
                    flags.append(f"the local main branch in {repo} moved to {now['local'][:7]}, "
                                 "which is not on GitHub's main")
        return flags, now

    MAX_MAIN_MERGES = 20

    def unverified_main_moves(self, repo, old: str, new: str) -> str | None:
        """None if main only moved forward and every commit on its first-parent line is a
        GitHub-signed merge (squash, merge or rebase merges made on GitHub; a merge commit's
        second parent brings the branch's own commits, which need no signature)."""
        try:
            with GIT_LOCK:
                self._git(repo, "fetch", "--quiet", "origin", "main", timeout=120, check=True)
            anc = self._git(repo, "merge-base", "--is-ancestor", old, new)
            if anc.returncode == 1:
                return "and its history was rewritten (the old main is no longer in it)"
            if anc.returncode != 0:
                return f"and Echo couldn't compare: {anc.stderr.strip()[:200]}"
            shas = self._git(repo, "rev-list", "--first-parent", f"{old}..{new}", check=True).stdout.split()
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            return f"and Echo couldn't check how: {e}"
        if len(shas) > self.MAX_MAIN_MERGES:
            return f"by {len(shas)} commits, more than Echo checks"
        gh = str(expand(self.cfg.raw.get("automerge", {}).get("gh", "gh")))
        bad = []
        for sha in shas:
            try:
                out = subprocess.run([gh, "api", f"repos/{{owner}}/{{repo}}/commits/{sha}"], cwd=repo,
                                     capture_output=True, text=True, timeout=60, env=self.cfg.child_env())
                commit = json.loads(out.stdout)["commit"] if out.returncode == 0 else None
            except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError, TypeError):
                commit = None
            if not isinstance(commit, dict):
                return f"and Echo couldn't look up commit {sha[:7]} on GitHub"
            if (commit.get("committer", {}).get("email") != GITHUB_COMMITTER
                    or not commit.get("verification", {}).get("verified")):
                bad.append(sha[:7])
        return f"by commits GitHub didn't merge: {', '.join(bad[:5])}" if bad else None

    # ------------------------------------------------------------ publishing
    def publication_preflight(self, t, ws):
        """Daemon-owned read-only capability checks before expensive model work."""
        prof = self.cfg.profile(t['profile'])
        if not prof.get('daemon_publishes') or not ws.get('repo_path'):
            raise RuntimeError('publication requires a daemon-owned isolated Git worktree')
        repo, wt = ws['repo_path'], ws['path']
        admin = self.worktree_admin(repo, wt)
        for field in ('user.name', 'user.email'):
            value = self.git_pinned(repo, wt, admin, 'config', '--get', field, check=False)
            if value.returncode or not value.stdout.strip():
                raise RuntimeError(f'publication needs configured Git {field}; no model work started')
        gh = str(expand(self.cfg.raw.get('automerge', {}).get('gh', 'gh')))
        result = subprocess.run([gh, 'auth', 'status', '--active'], cwd=repo,
                                capture_output=True, text=True, timeout=20, env=self.cfg.child_env())
        if result.returncode:
            # Do not persist credential-bearing command output.
            raise RuntimeError('publication GitHub authentication preflight failed; no model work started')
        db.event(self.conn, t['id'], 'publication_preflight', {'worktree': str(wt), 'auth': 'available'})

    def worktree_admin(self, repo, wt) -> Path:
        """The repo's admin folder for this worktree, found from the repo's side. Agents
        can't write the repo's .git, so unlike the worktree's own .git file (which they
        could rewrite to point git at a config of their own) this can't be redirected."""
        target = (Path(wt) / ".git").resolve()
        root = Path(repo) / ".git" / "worktrees"
        for d in (root.iterdir() if root.is_dir() else ()):
            try:
                if Path((d / "gitdir").read_text().strip()).resolve() == target:
                    return d
            except OSError:
                continue
        raise RuntimeError(f"the repo has no worktree record for {wt}")

    def git_pinned(self, repo, wt, admin, *args, check=True, timeout=120) -> subprocess.CompletedProcess:
        """git run by the daemon in an agent's worktree: the repo's real .git, no hooks, no
        fsmonitor, none of the environment's GIT_* settings."""
        env = {k: v for k, v in self.cfg.child_env().items() if not k.startswith("GIT_")}
        env.update(GIT_DIR=str(admin), GIT_COMMON_DIR=str(Path(repo) / ".git"), GIT_WORK_TREE=str(wt))
        r = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
                           cwd=wt, env=env, capture_output=True, text=True, timeout=timeout)
        if check and r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[:300]}")
        return r

    def publish(self, t, report: dict) -> str | None:
        """daemon_publishes: commit the step's worktree, push the task's own branch and open
        (or update) its pull request. The agent only supplies text (pr_title, pr_body), so it
        never needs git or gh outside its sandbox. Returns what went wrong, or None."""
        prof = self.cfg.profile(t["profile"])
        repo = self.cfg.workspace(t["workspace"])["path"]
        wt = t["workdir"]
        if not wt or not Path(wt).is_dir():
            return "the step has no worktree"
        root = self.root_task(t)
        branch = f"{prof.get('publish_branch_prefix', 'feat/echo-task-')}{root['id']}"  # CLAUDE.md naming
        title = " ".join(str(report.get("pr_title") or report.get("summary") or f"Echo task #{root['id']}").split())
        title = title[:110]
        gh = str(expand(self.cfg.raw.get("automerge", {}).get("gh", "gh")))
        try:
            admin = self.worktree_admin(repo, wt)
            g = lambda *a, **k: self.git_pinned(repo, wt, admin, *a, **k)
            head = g("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            if head not in ("HEAD", branch):
                return f"the worktree is on '{head}', not this task's branch '{branch}'"
            g("add", "-A")
            if prof.get('publish_wiki_only'):
                base = self.cfg.workspace(t['workspace']).get('base_ref', 'origin/main')
                fork = g('merge-base', base, 'HEAD').stdout.strip()
                # The index holds the complete proposed tree, including previous commits.
                # Disable rename detection so both sides of a rename are validated.
                changes = g('diff', '--cached', '--name-status', '--no-renames', '-z', fork).stdout.split('\0')
                modes = {}
                for entry in g('ls-files', '--stage', '-z').stdout.split('\0'):
                    if entry:
                        metadata, path = entry.split('\t', 1)
                        modes[path] = metadata.split()[0]
                entries = []
                for i in range(0, len(changes) - 1, 2):
                    status, path = changes[i:i + 2]
                    entries.append((status, path))
                    if Path(path).is_absolute() or '..' in Path(path).parts:
                        return 'wiki publication refused an unsafe path'
                    if status != 'D' and modes.get(path) not in ('100644', '100755'):
                        return 'wiki publication refuses symbolic links, submodules and unknown index modes'
                outside = self.automerge._ineligible(entries)
                if outside:
                    return 'wiki publication refused ineligible changes: ' + ', '.join(outside[:5])
            staged = g("diff", "--cached", "--quiet", check=False).returncode == 1
            base = self.cfg.workspace(t["workspace"]).get("base_ref", "origin/main")
            if not staged and g("rev-list", "--count", f"{base}..HEAD").stdout.strip() == "0":
                db.event(self.conn, t["id"], "published", {"branch": None, "note": "no changes"})
                return None
            if head == "HEAD":
                g("switch", "-q", "-c", branch)   # first step: the worktree starts detached
            if staged:
                # CLAUDE.md: a summary line of at most 72 characters, a blank line, then the body
                subject = title if len(title) <= 72 else title[:71].rstrip() + "…"
                g("commit", "-q", "-m", f"{subject}\n\nEcho task #{t['id']} ({t['profile']}, {t['agent']}): "
                                        f"{title if subject != title else 'published by Echo'}.")
            if db.get(self.conn, t['id'])['status'] == 'cancel_requested':
                return 'owner cancelled before push; local work retained'
            g("push", "-q", "origin", f"HEAD:refs/heads/{branch}", timeout=300)
            # The squash merge makes the PR title main's commit subject: 72 characters at most.
            suffix = '' if prof.get('publish_wiki_only') else " (needs owner OK)"
            room = 72 - len(suffix)
            pr_title = (title if len(title) <= room else title[:room - 1].rstrip() + "…") + suffix
            body = "\n\n".join(x for x in (
                str(report.get("pr_body") or report.get("summary") or ""),
                f"Tests: {report['verification']}" if report.get("verification") else "",
                f"Opened by Echo for task #{root['id']} ({t['profile']}, {t['agent']}). " +
                ('Requires independent cross-provider review and all merge checks.' if prof.get('publish_wiki_only') else
                 f"Merging needs the owner: `echoctl automerge <PR> --owner-approved --author {t['agent']}`.")) if x)
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
                f.write(body)
            try:
                run = lambda *a: subprocess.run([gh, *a], cwd=repo, capture_output=True, text=True,
                                                timeout=60, env=self.cfg.child_env())
                view = run("pr", "view", branch, "--json", "number,state")
                state = json.loads(view.stdout).get("state") if view.returncode == 0 else None
                if db.get(self.conn, t['id'])['status'] == 'cancel_requested':
                    return 'owner cancelled after push; branch retained, PR update not started'
                if state == "OPEN":
                    r = run("pr", "edit", branch, "--body-file", f.name)
                else:
                    r = run("pr", "create", "--head", branch, "--base", "main",
                            "--title", pr_title, "--body-file", f.name)
                if r.returncode != 0:
                    return f"pushed {branch}, but gh failed: {(r.stderr or r.stdout).strip()[:300]}"
            finally:
                os.unlink(f.name)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            return str(e)
        db.update(self.conn, t["id"], branch=branch)
        db.event(self.conn, t["id"], "published", {"branch": branch})
        return None

    def retry_or_close(self, t, reason: str, session_id: str | None = None) -> None:
        t = db.get(self.conn, t["id"])
        # No fallback, even after a provider/telemetry error, may replay
        # a possibly executed approval or gated instruction. Continuations
        # under locked permissions have a separate scheduling path.
        if t["status"] == "running":
            row = self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='started' "
                                    "ORDER BY id DESC LIMIT 1", (t["id"],)).fetchone()
            record = json.loads(row[0]) if row else {}
            if ((record.get("abort_hash") or (t["approval_id"] and not t["phase"]))
                    and not steering.aborted_before_exec(t, record)):
                problem = "Cannot verify that the approved action or instruction never ran. Check before retrying."
                db.add_hold(self.conn, t["id"], problem)
                self.close(t["id"], "needs_decision", summary=problem, error=reason)
                return
        if t["attempts"] < t["max_attempts"] and self.budgeted(t) and budget.launch_limits(self.cfg, t) is None:
            # A retry would have nothing left to run with: report from the session instead (but a
            # crashed recovery with its totals spent just ends: the ceilings hold).
            resume = session_id or t["session_id"]
            if resume and t["phase"] != "recovery" and budget.can_recover(self.cfg, t):
                if self.schedule(t, resume, "recovery", budget.reserve_turns(self.cfg),
                                 budget.recovery_note(self.cfg, t, f"stopped early ({reason}) with its budget spent")):
                    db.event(self.conn, t["id"], "report_recovery", {"why": reason, "used": t["turns_used"]})
                return
            self.close(t["id"], "failed", error=f"{reason} (budget spent)")
            return
        if t["attempts"] < t["max_attempts"]:
            resume = session_id or t["session_id"]
            fields = {"status": "queued", "pid": None, "pid_started": None, "error": reason}
            if resume:
                fields["resume_session"] = resume
                if not t["objective"].startswith("[retry]"):
                    fields["objective"] = ("[retry] Your previous run stopped early "
                                           f"({reason}). Continue the original objective:\n\n"
                                           + t["objective"])
            cols = ", ".join(f"{k}=?" for k in fields)
            if not self.conn.execute(f"UPDATE tasks SET {cols} WHERE id=? AND status != 'cancel_requested'",
                                     (*fields.values(), t["id"])).rowcount:
                # An accepted cancellation is never replaced by a retry.
                self.close(t["id"], "cancelled", summary="Cancelled by the owner before Echo could retry it.")
                return
            db.event(self.conn, t["id"], "requeued", reason)
            log.info("task %s: requeued (%s)", t["id"], reason)
        else:
            self.close(t["id"], "failed", error=f"{reason} (attempts exhausted)")

    def close(self, task_id: int, status: str, summary=None, error=None, report=None,
              continue_with: tuple | None = None) -> None:
        """Record the step's end, then its side effects. With continue_with = (t, outcome,
        tracker, why) and automatic continuation on, the terminal status and the continuation
        decision commit as one write transaction: no committed state has the step ended without
        its decision (a restart re-finalizes a step still recorded running), a voice slot never
        looks free in between, and a cancellation accepted before it wins."""
        if self.workers:
            task = db.get(self.conn, task_id)
            # A never-launched cancellation owns no workspace operation. It must
            # not wait for an unrelated writer or for a launch slot to become free.
            lock = None if status == 'cancelled' and not task['started_at'] else self.lock_for(task)
            self.workers.submit(('task', task_id), 'close', task_id=task_id, lock=lock,
                                args=(status, summary, error, report))
            return
        cap = budget.max_auto_continuations(self.cfg)
        if not (continue_with and cap and self.budgeted(continue_with[0])):
            continue_with = None
        own = not self.conn.in_transaction
        if own:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            if db.get(self.conn, task_id)["status"] == "cancel_requested":
                # Never overwrite an accepted cancel, whatever this step was about to be
                # recorded as: it ends cancelled, and nothing continues it.
                status, continue_with = "cancelled", None
            retained = [r['resource'] for r in force_resources.leases(self.conn) if r['task_id'] == task_id]
            if retained:
                db.add_hold(self.conn, task_id, 'Shared resources still leased; reconcile stopped processes: ' + ', '.join(retained))
                # A continuation is refused while held; a productive one is deferred until the
                # lease is reconciled (_auto_continue, resume_deferred), never queued over it.
                if status == 'done':
                    status = 'needs_decision'
                    summary = 'Work reported complete, but shared resource release is unverified: ' + ', '.join(retained)
            steering.expire_launch(self.conn, task_id)
            uncertain = [f"#{r['id']}" for r in self.conn.execute(
                "SELECT id FROM steering WHERE target_id=? AND state='uncertain' ORDER BY id", (task_id,))]
            if uncertain:
                summary = (f"Steering {', '.join(uncertain)} unconfirmed. Check the session before repeating it. "
                           + (summary or error or ""))
                if report:
                    report = dict(report, summary=summary)
            self._record_end(task_id, status, summary, error, report)
            if continue_with:
                self._auto_continue(*continue_with, cap)
            # After any continuation is queued, so a pending clarification joins it.
            steering.settle(self.cfg, self.conn, task_id)
            if own:
                self.conn.execute("COMMIT")
        except BaseException:
            if own:
                self.conn.execute("ROLLBACK")
            raise
        self._after_close(task_id, status, summary, error, report)

    def _record_end(self, task_id: int, status: str, summary, error, report) -> None:
        db.update(self.conn, task_id, status=status, result_status=status, result_summary=summary,
                  result_json=json.dumps(report) if report else None,
                  error=error, finished_at=time.time(), pid=None, next_turns=None, continuation=None)
        db.event(self.conn, task_id, "finished", {"status": status, "error": error})

    def _after_close(self, task_id: int, status: str, summary, error, report) -> None:
        from . import delegation
        delegation.settle(self.conn, task_id)
        if self.cfg.raw.get('execution'):
            execution.audit(self.conn, db.get(self.conn, task_id))
        try:
            self.cleanup_workdir(task_id, status)
        except Exception:  # noqa: BLE001 - cleanup must never block recording the result
            log.exception("task %s: worktree cleanup failed", task_id)
        try:  # after cleanup, which records the branch the task pushed
            self.automerge.on_task_closed(db.get(self.conn, task_id), status)
        except Exception:  # noqa: BLE001
            log.exception("task %s: review-then-merge step failed", task_id)
        if status == "cancelled":
            self.conn.execute("UPDATE approvals SET status='expired', updated_at=? WHERE step_task=? "
                              "AND status='approved'", (time.time(), task_id))
        try:
            approvals.release_if_finished(self.conn, db.get(self.conn, task_id))
        except Exception:  # noqa: BLE001
            log.exception("task %s: releasing claims failed", task_id)
        log.info("task %s: %s", task_id, status)
        if status == 'blocked' and error == operations.CLEANUP_PENDING:
            return  # the observer sends the result once cleanup is verified
        if status == "needs_approval" and report:
            a = approvals.get(self.conn, report["approval_id"])
            notify(self.cfg, f"Echo approval #{a['id']} needed ({a['category']})",
                   f"Task #{task_id}: {a['action']}  →  echoctl approve {a['id']}")
        else:
            notify(self.cfg, f"Echo task #{task_id}: {status}", summary or error or "")
