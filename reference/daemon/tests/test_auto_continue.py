"""Bounded automatic continuation after productive turn/time stops, and Codex progress
parity. Disposable databases and the fake agent only; no real model calls."""
import json
import threading
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import adapters, budget, config as config_mod, db, mcp_server
from echo_daemon.runner import Daemon


def codex(commands=(), edits=0):
    """A Codex tracker fed native command events: (command, output, exit code)."""
    tr = budget.Tracker("codex")
    for i, (cmd, out, code) in enumerate(commands):
        item = {"id": f"c{i}", "type": "command_execution", "command": cmd}
        tr.feed({"type": "item.started", "item": item})
        tr.feed({"type": "item.started", "item": item})              # duplicate events count once
        done = dict(item, aggregated_output=out, exit_code=code)
        tr.feed({"type": "item.completed", "item": done})
        tr.feed({"type": "item.completed", "item": done})
    for k in range(edits):
        tr.feed({"type": "item.completed", "item": {"id": f"e{k}", "type": "file_change", "status": "completed",
                                                    "changes": [{"path": f"/w/f{k}.py", "kind": "update"}]}})
    return tr


class CodexProgressTests(unittest.TestCase):
    def test_codex_progress_uses_the_same_rule_as_claude(self):
        busy = codex([(f"rg p{i}", f"hit {i}", 0) for i in range(12)])
        self.assertEqual((busy.units, busy.tool_calls, busy.signals(), busy.progressing()), (12, 12, [], True))
        polling = codex([("tail -5 build.log", "Building...", 0)] * 12)
        signals = " ".join(polling.signals())
        self.assertIn("repeated the same command call with the same result", signals)
        self.assertIn("commands in a row without a new result", signals)
        self.assertFalse(polling.progressing())
        edits = codex([("tail -5 build.log", "Building...", 0)] * 9, edits=2)
        self.assertTrue(edits.progressing())                       # applied file changes are new work
        failing = codex([(f"make t{i}", "boom", 1) for i in range(5)])
        self.assertIn("5 tool errors in a row", failing.signals())
        self.assertFalse(failing.progressing())
        self.assertFalse(budget.Tracker("codex").progressing())     # nothing ran

    def test_old_repeats_and_errors_expire_once_edits_move_on(self):
        """Review #242 R3: file changes advance the window and end an error streak."""
        moved_on = codex([("tail -5 build.log", "Building...", 0)] * 3, edits=12)
        self.assertEqual((moved_on.signals(), moved_on.progressing()), ([], True))
        fixed = codex([(f"make t{i}", "boom", 1) for i in range(5)], edits=2)
        self.assertEqual((fixed.signals(), fixed.progressing()), ([], True))
        recent = codex([("tail -5 build.log", "Building...", 0)] * 3, edits=2)
        self.assertIn("repeated the same command call", " ".join(recent.signals()))  # still in the window
        failed = budget.Tracker("codex")
        for k in range(5):
            failed.feed({"type": "item.completed", "item": {"id": f"e{k}", "type": "file_change", "status": "failed"}})
        self.assertIn("5 tool errors in a row", failed.signals())


def _launch_watch(cfg, conn, tid, log, gated):
    """What Daemon.launch records for every gated step: the before-state of watched paths and
    the "started" event with its unlocks. Without both the step's check is a safety stop
    (missing evidence, review #564/#567)."""
    if gated:
        from echo_daemon import approvals
        db.event(conn, tid, "started", dict(attempt=1, unlocked=[], log_path=str(log),
                 started_at=db.get(conn, tid)["started_at"], watch_sha256=approvals.write_watch(cfg, log, [])))


class AutoContinueTests(unittest.TestCase):
    setUp = fixtures.BudgetTests.setUp
    tearDown = fixtures.BudgetTests.tearDown
    submit = fixtures.BudgetTests.submit
    run_until = fixtures.BudgetTests.run_until
    launches = fixtures.BudgetTests.launches

    def on(self, cap=2):
        self.cfg.raw["budgets"]["max_auto_continuations"] = cap
        self.cfg.raw["execution"] = {"deterministic_recovery": True}

    def events(self, tid, kind):
        return [json.loads(e["detail"]) for e in db.events_for(self.conn, tid) if e["kind"] == kind]

    def child(self, tid):
        return self.conn.execute("SELECT * FROM tasks WHERE parent_id=?", (tid,)).fetchone()

    def stop(self, tracker, why="ran out of time", auto=True, source="cli", **fields):
        """A budgeted step that hit its limit, closed through the deterministic recovery path."""
        tid = self.submit("unfinished work", source=source)
        db.update(self.conn, tid, session_id="s-1", turns_used=10, status="running", **fields)
        self.assertTrue(self.d.continue_budget(db.get(self.conn, tid), adapters.RunOutcome(session_id="s-1"),
                                               tracker, why, allow_extension=False, auto=auto))
        self.assertEqual(db.get(self.conn, tid)["status"], "failed")
        return tid, self.child(tid)

    # ---- end to end through the scheduler and the fake agent ----------------------
    def test_productive_turn_stops_continue_at_most_twice_per_instruction(self):
        self.on()
        ids = [self.submit("BUDGETSCENARIO ALWAYSEXHAUST")]
        while len(ids) < 5:
            self.assertEqual(self.run_until(ids[-1])["status"], "failed")
            nxt = self.child(ids[-1])
            if not nxt:
                break
            ids.append(nxt["id"])
        self.assertEqual(len(ids), 3)                               # the instruction plus 2 continuations
        rows = [db.get(self.conn, i) for i in ids]
        self.assertEqual([r["source"] for r in rows], ["cli", "auto-continue", "auto-continue"])
        for n, row in enumerate(rows[1:], 1):
            self.assertEqual((row["budget"], row["max_turns"], row["total_turns"], row["resume_session"],
                              row["approval_id"], row["parent_id"]),
                             ("small", 10, 30, "fake-session-1", None, ids[n - 1]))  # fresh budget, same class
            self.assertIn(f"Echo automatic continuation {n} of 2", row["objective"])
            self.assertIn("not finished or verified", row["objective"])
            self.assertEqual([(l["turns"], l["resumed"]) for l in self.launches(row["id"])],
                             [(10, True), (5, True), (5, True)])    # resumed; extensions still apply
            self.assertEqual(self.events(ids[n - 1], "auto_continued")[0]["task"], row["id"])
        refused = self.events(ids[-1], "auto_continue_refused")
        self.assertIn("already had 2 automatic continuation(s) in a row (limit 2)", refused[0]["refused"])

    def test_loops_and_the_disabled_default_never_continue(self):
        self.on()
        t = self.run_until(self.submit("BUDGETSCENARIO LOOPING"))
        self.assertEqual(t["status"], "failed")
        self.assertIsNone(self.child(t["id"]))
        self.assertIn("repeated the same Grep call", self.events(t["id"], "auto_continue_refused")[0]["refused"])
        self.on(cap=0)                                              # code default and "off"
        t = self.run_until(self.submit("BUDGETSCENARIO ALWAYSEXHAUST"))
        self.assertIsNone(self.child(t["id"]))
        self.assertEqual(self.events(t["id"], "auto_continue_refused"), [])

    # ---- the decision, per stop ---------------------------------------------------
    def test_codex_time_stop_continues_like_a_claude_turn_stop(self):
        self.on()
        _, child = self.stop(codex([(f"rg p{i}", f"hit {i}", 0) for i in range(12)]))
        self.assertEqual((child["source"], child["resume_session"], child["budget"]), ("auto-continue", "s-1", "small"))
        self.assertIn("ran out of time while still making progress (10 of its last 10 commands found new results)",
                      child["objective"])
        _, child = self.stop(codex([(f"rg p{i}", f"hit {i}", 0) for i in range(12)]), why="ran out of turns")
        self.assertIsNotNone(child)

    def test_refusals_keep_existing_safeguards(self):
        self.on()
        good = lambda: codex([(f"rg p{i}", f"hit {i}", 0) for i in range(12)])
        cases = [
            (dict(hold="safety stop"), "safety stop or hold"),
            (dict(source="voice-consult"), "has its own continuation rules"),
            (dict(source="automerge-review"), "has its own continuation rules"),
            (dict(source="automerge-fix"), "has its own continuation rules"),
            (dict(tracker=codex([("tail -5 build.log", "Building...", 0)] * 12)), "repeated the same command"),
            (dict(tracker=budget.Tracker("codex")), "no new results in its last 0 commands"),
        ]
        for fields, why in cases:
            with self.subTest(why=why, fields=sorted(fields)):
                tracker = fields.pop("tracker", None) or good()
                tid, child = self.stop(tracker, **fields)
                self.assertIsNone(child)
                self.assertIn(why, self.events(tid, "auto_continue_refused")[0]["refused"])
        # A report recovery that ran out (legacy, non-deterministic path) closes elsewhere in finalize.
        tid = self.submit("unfinished work")
        db.update(self.conn, tid, session_id="s-1", status="failed", phase="recovery")
        self.assertIsNone(self.d.auto_continue(db.get(self.conn, tid), adapters.RunOutcome(session_id="s-1"),
                                               good(), "ran out of turns"))
        self.assertIn("already the report recovery", self.events(tid, "auto_continue_refused")[0]["refused"])
        # An Echo-made stop (loop or command limit) is never continued: no decision at all.
        tid, child = self.stop(good(), auto=False)
        self.assertIsNone(child)
        self.assertEqual(self.events(tid, "auto_continue_refused"), [])

    def test_a_step_already_waited_on_is_left_to_its_follower(self):
        self.on()
        tid = self.submit("unfinished work")
        db.update(self.conn, tid, session_id="s-1", turns_used=10, status="running")
        reply = db.create_followup(self.conn, db.get(self.conn, tid), "owner's next instruction", source="cli-answer")
        self.d.continue_budget(db.get(self.conn, tid), adapters.RunOutcome(session_id="s-1"),
                               codex([(f"rg p{i}", f"hit {i}", 0) for i in range(12)]),
                               "ran out of time", allow_extension=False)
        kids = self.conn.execute("SELECT id FROM tasks WHERE parent_id=?", (tid,)).fetchall()
        self.assertEqual([k["id"] for k in kids], [reply])
        self.assertIn("another step is already queued", self.events(tid, "auto_continue_refused")[0]["refused"])

    def timed_out(self, profile_gated):
        """Drive finalize for a productive Claude run killed at its deadline, with a live claim."""
        self.cfg.raw["profiles"]["read_only"]["approvals"] = profile_gated
        tid = self.submit("unfinished work")
        log = self.tmp / f"run-{tid}.jsonl"
        events = [{"type": "system", "subtype": "init", "session_id": "s-1"}]
        for i in range(4):
            events += [{"type": "assistant", "message": {"id": f"m{i}", "content": [
                           {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {"file_path": f"/f{i}"}}]}},
                       {"type": "user", "message": {"content": [
                           {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"contents {i}"}]}}]
        log.write_text("".join(json.dumps(e) + "\n" for e in events))
        db.update(self.conn, tid, status="running", started_at=time.time() - 5, log_path=str(log),
                  session_id="s-1", attempts=1)
        _launch_watch(self.cfg, self.conn, tid, log, profile_gated)
        self.conn.execute("INSERT INTO claims(root_task, task_id, workspace, path, created_at) VALUES (?,?,?,?,?)",
                          (tid, tid, "ws", "/ws/Assets/a.cs", time.time()))
        self.d.finalize(db.get(self.conn, tid), -15, forced="timed_out")
        released = self.conn.execute("SELECT released_at FROM claims WHERE root_task=?", (tid,)).fetchone()[0]
        return db.get(self.conn, tid), released, self.child(tid)

    def test_gated_timeout_keeps_its_hold_and_claims_through_the_deterministic_close(self):
        """Review #242 R1: hold before the early close, so claims stay and nothing resumes."""
        self.on()
        t, released, child = self.timed_out(profile_gated=True)
        self.assertEqual(t["status"], "failed")
        self.assertIn("Process cleanup unverified", t["hold"] or "")
        self.assertIsNone(released)                                  # claim retained for the owner
        self.assertIsNone(child)
        self.assertIn("safety stop or hold", self.events(t["id"], "auto_continue_refused")[0]["refused"])
        # Control: the same productive time stop on an ungated profile closes and continues. The
        # continuation is queued with the close, so the workstream keeps its claims for it.
        t, released, child = self.timed_out(profile_gated=False)
        self.assertEqual((t["status"], t["hold"]), ("failed", None))
        self.assertIsNone(released)
        self.assertEqual((child["source"], child["resume_session"]), ("auto-continue", "s-1"))

    def test_a_gated_productive_timeout_resumes_once_cleanup_is_verified(self):
        """#412 class: the deferred continuation keeps claims while held, then resumes the same
        session after reconciliation clears the hold, never on elapsed time alone."""
        self.on()
        t, released, child = self.timed_out(profile_gated=True)
        self.assertIsNone(child)
        self.assertEqual(len(self.events(t["id"], "auto_continue_deferred")), 1)
        self.d._deferred_at = 0
        self.d.resume_deferred()                                     # still held: nothing resumes
        self.assertIsNone(self.child(t["id"]))
        from echo_daemon import approvals
        self.assertEqual(approvals.release_if_finished(self.conn, db.get(self.conn, t["id"])), [])
        db.update(self.conn, t["id"], hold=None)                     # reconciliation lifted the hold
        self.assertEqual(approvals.release_if_finished(self.conn, db.get(self.conn, t["id"])), [])
        self.d._deferred_at = 0
        self.d.resume_deferred()
        child = self.child(t["id"])
        self.assertEqual((child["source"], child["resume_session"]), ("auto-continue", "s-1"))
        self.d._deferred_at = 0
        self.d.resume_deferred()                                     # once only
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE parent_id=?",
                                           (t["id"],)).fetchone()[0], 1)

    def test_an_owner_reply_racing_a_continuation_queues_behind_it(self):
        """Review #242 R2: a voice reply arriving mid-admission waits, then orders behind it."""
        self.on()
        tid = self.submit("unfinished work")
        db.update(self.conn, tid, session_id="s-1", turns_used=10, status="failed")
        tools = mcp_server.Tools(self.cfg)
        seen, real_note = {}, budget.auto_continue_note

        def reply():
            seen["reply"] = json.loads(tools.reply_to_echo_task(tid, "owner's next instruction"))

        def slow_note(*args, **kw):          # runs inside the admission transaction
            seen["thread"] = threading.Thread(target=reply)
            seen["thread"].start()
            time.sleep(0.5)                  # the reply arrives now and must wait for the commit
            return real_note(*args, **kw)

        with patch.object(budget, "auto_continue_note", side_effect=slow_note):
            fid = self.d.auto_continue(db.get(self.conn, tid), adapters.RunOutcome(session_id="s-1"),
                                       codex([(f"rg p{i}", f"hit {i}", 0) for i in range(12)]), "ran out of time")
        seen["thread"].join(15)
        self.assertIsNotNone(fid)
        follow = db.get(self.conn, seen["reply"]["queued"])
        self.assertEqual((follow["parent_id"], follow["depends_on"]), (fid, fid))   # ordered, not a sibling
        kids = [r["id"] for r in self.conn.execute("SELECT id FROM tasks WHERE parent_id=?", (tid,))]
        self.assertEqual(kids, [fid])

    def turns_out(self, source="cli"):
        """A running step whose log shows productive turns, then the provider's turn limit, with
        its extensions already spent: finalize takes the deterministic close."""
        tid = self.submit("unfinished work", source=source)
        log = self.tmp / f"turns-{tid}.jsonl"
        events = [{"type": "system", "subtype": "init", "session_id": "s-1"}]
        for i in range(4):
            events += [{"type": "assistant", "message": {"id": f"m{i}", "content": [
                           {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {"file_path": f"/f{i}"}}]}},
                       {"type": "user", "message": {"content": [
                           {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"contents {i}"}]}}]
        events.append({"type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": "s-1"})
        log.write_text("".join(json.dumps(e) + "\n" for e in events))
        db.update(self.conn, tid, status="running", started_at=time.time() - 5, log_path=str(log),
                  session_id="s-1", attempts=1, extensions=2)
        return tid

    def test_a_cancellation_accepted_before_the_close_wins(self):
        """Review #244 R4: cancel lands between finalize's check and the terminal update."""
        self.on()
        tid = self.turns_out(source="voice")
        other = db.connect(self.cfg.db_path)
        real = __import__("echo_daemon.execution", fromlist=["inspection"]).inspection

        def cancel_then_inspect(conn, task_id):   # runs just before the deterministic close
            db.request_cancel(other, tid, source="voice")
            return real(conn, task_id)

        try:
            with patch("echo_daemon.runner.execution.inspection", side_effect=cancel_then_inspect):
                self.d.finalize(db.get(self.conn, tid), 0)
        finally:
            other.close()
        self.assertEqual(db.get(self.conn, tid)["status"], "cancelled")
        self.assertIsNone(self.child(tid))
        # The other order: a cancel that read the step as active cannot reopen it once it ended.
        done = self.submit("finished")
        db.update(self.conn, done, status="failed")
        with self.assertRaisesRegex(ValueError, "not active"):
            db.request_cancel(self.conn, done)

    def test_a_voice_task_arriving_at_the_close_does_not_displace_the_continuation(self):
        """Review #244 R5, after the active-task cap was removed (Dec 8, 2026): a new voice task
        arriving at the close is accepted as separate work, and the continuation is still made."""
        self.on()
        tid = self.turns_out(source="voice")
        tools = mcp_server.Tools(self.cfg)
        seen, real_end = {}, Daemon._record_end

        def start():
            try:
                seen["started"] = tools.start_echo_task("other work", workspace="ws", agent="fake")
            except ValueError as e:
                seen["refused"] = str(e)

        def ended_then_arrive(daemon, task_id, *args):
            real_end(daemon, task_id, *args)  # the parent is now terminal (its slot looks free) ...
            if task_id == tid:
                seen["thread"] = threading.Thread(target=start)
                seen["thread"].start()
                time.sleep(0.5)              # ... and a new voice task arrives before admission
        with patch.object(Daemon, "_record_end", ended_then_arrive):
            self.d.finalize(db.get(self.conn, tid), 0)
        seen["thread"].join(15)
        self.assertEqual(self.child(tid)["source"], "voice-auto-continue")
        self.assertNotIn("refused", seen)
        started = db.get(self.conn, json.loads(seen["started"])["queued"])
        self.assertEqual((started["parent_id"], started["depends_on"]), (None, None))

    def test_an_interrupted_close_is_decided_once_on_restart(self):
        """Review #244 R6: a crash before the close commits leaves the step running; recovery
        re-finalizes it and admits exactly one continuation, however often it runs."""
        self.on()
        tid = self.turns_out()
        with patch.object(Daemon, "_auto_continue", side_effect=RuntimeError("daemon died here")):
            with self.assertRaises(RuntimeError):
                self.d.finalize(db.get(self.conn, tid), 0)
        t = db.get(self.conn, tid)
        self.assertEqual(t["status"], "running")                   # nothing half-committed
        self.assertIsNone(self.child(tid))
        restarted = Daemon(self.cfg)
        try:
            restarted.recover()
            restarted.recover()                                      # idempotent
        finally:
            restarted.conn.close()
        self.assertEqual(db.get(self.conn, tid)["status"], "failed")
        kids = self.conn.execute("SELECT id, source FROM tasks WHERE parent_id=?", (tid,)).fetchall()
        self.assertEqual([k["source"] for k in kids], ["auto-continue"])
        # Refusal conditions still apply on the replay: a held step is never continued.
        held = self.turns_out()
        with patch.object(Daemon, "_auto_continue", side_effect=RuntimeError("daemon died here")):
            with self.assertRaises(RuntimeError):
                self.d.finalize(db.get(self.conn, held), 0)
        db.update(self.conn, held, hold="safety stop")
        restarted = Daemon(self.cfg)
        try:
            restarted.recover()
        finally:
            restarted.conn.close()
        self.assertIsNone(self.child(held))

    def test_a_cancellation_accepted_before_an_extension_wins(self):
        """Review #248 R7: cancel lands after finalize's last check while an extension is due."""
        self.on()
        tid = self.turns_out()
        db.update(self.conn, tid, extensions=0)
        other = db.connect(self.cfg.db_path)
        real = budget.extension

        def cancel_then_extend(*args):        # just before schedule() would requeue the row
            db.request_cancel(other, tid)
            return real(*args)

        try:
            with patch("echo_daemon.runner.budget.extension", side_effect=cancel_then_extend):
                self.d.finalize(db.get(self.conn, tid), 0)
        finally:
            other.close()
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["phase"], t["next_turns"]), ("cancelled", None, None))
        kinds = [e["kind"] for e in db.events_for(self.conn, tid)]
        self.assertIn("cancel_requested", kinds)
        self.assertNotIn("budget_extension", kinds)
        self.assertIsNone(self.child(tid))
        self.d.tick()                                                # nothing launches
        self.assertEqual(db.get(self.conn, tid)["status"], "cancelled")
        self.assertEqual(self.launches(tid), [])

    def at_deadline(self, held=False):
        """A productive voice step killed at its deadline (no result event), max_attempts=1."""
        import subprocess, sys
        from pathlib import Path
        from echo_daemon.runner import Running
        tid = self.turns_out(source="voice")
        log = Path(db.get(self.conn, tid)["log_path"])
        log.write_text("".join(l + "\n" for l in log.read_text().splitlines()
                               if '"type": "result"' not in l))      # killed: no result
        db.update(self.conn, tid, max_attempts=1, extensions=0, hold="safety stop" if held else None)
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        running = Running(tid, proc.pid, proc, time.time() - 1, log, None,
                          kill_sent_at=time.time(), kill_reason="timed out")
        return tid, running

    def restart(self):
        fresh = Daemon(self.cfg)
        try:
            fresh.recover()
            fresh.recover()                                          # idempotent
        finally:
            fresh.conn.close()

    def test_an_interrupted_timeout_stays_a_timeout_after_restart(self):
        """Review #248 R6: both reap paths persist the timeout, so recovery admits exactly one
        continuation (not an ordinary interrupted exit), and refusals still hold."""
        from echo_daemon.workers import Workers
        self.on()
        for mode in ("synchronous", "slow_workers"):
            for held in (False, True):
                with self.subTest(mode=mode, held=held):
                    tid, running = self.at_deadline(held=held)
                    if mode == "synchronous":    # the daemon dies inside finalize's close
                        self.d.running[tid] = running
                        with patch.object(Daemon, "_auto_continue", side_effect=RuntimeError("daemon died")):
                            with self.assertRaises(RuntimeError):
                                self.d.reap()
                    else:                        # intent saved by Workers.submit; dies before it runs
                        self.d.workers = Workers(self.d)
                        try:
                            with patch.object(Workers, "_drain_finalizations"):
                                self.d.running[tid] = running
                                self.d.reap()
                            self.d.workers.finalizations.clear()   # in-memory queue dies with the process
                        finally:
                            self.d.workers.close()
                            self.d.workers = None
                    self.assertEqual(db.get(self.conn, tid)["status"], "running")
                    saved = self.events(tid, "finalization_queued")[-1]["args"][1]
                    self.assertEqual(saved["forced"], "timed_out")
                    self.restart()
                    t = db.get(self.conn, tid)
                    self.assertEqual(t["status"], "failed")
                    kids = self.conn.execute("SELECT source FROM tasks WHERE parent_id=?", (tid,)).fetchall()
                    if held:
                        self.assertEqual(kids, [])
                        self.assertIn("safety stop or hold", self.events(tid, "auto_continue_refused")[-1]["refused"])
                    else:
                        self.assertEqual([k["source"] for k in kids], ["voice-auto-continue"])
                        self.assertIn("ran out of time", self.child(tid)["objective"])

    def test_gated_profiles_continue_turn_stops_but_not_unverified_time_stops(self):
        self.on()
        self.cfg.raw["profiles"]["read_only"]["approvals"] = True   # as force_dev
        good = lambda: codex([(f"rg p{i}", f"hit {i}", 0) for i in range(12)])
        tid, child = self.stop(good(), why="ran out of time")
        self.assertIsNone(child)
        self.assertIn("process cleanup after a time stop is unverified",
                      self.events(tid, "auto_continue_refused")[0]["refused"])
        _, child = self.stop(good(), why="ran out of turns")
        self.assertIsNotNone(child)

    def test_approvals_never_carry_over_and_voice_chains_keep_their_slot(self):
        self.on()
        good = lambda: codex([(f"rg p{i}", f"hit {i}", 0) for i in range(12)])
        plan = json.dumps([{"id": "1", "requirement": "tests pass"}])
        _, child = self.stop(good(), approval_id=7, outcome_plan=plan)
        self.assertIsNone(child["approval_id"])
        self.assertEqual(child["outcome_plan"], plan)                 # same objective, same checklist
        _, child = self.stop(good(), source="voice")
        self.assertEqual(child["source"], "voice-auto-continue")
        # Counted by [mcp.voice].max_active (source LIKE 'voice%') ...
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE id=? AND source LIKE 'voice%'",
                                           (child["id"],)).fetchone()[0], 1)
        # ... and its own continuation counts toward the same per-instruction limit.
        db.update(self.conn, child["id"], session_id="s-1", turns_used=10, status="running")
        self.d.continue_budget(db.get(self.conn, child["id"]), adapters.RunOutcome(session_id="s-1"),
                               good(), "ran out of time", allow_extension=False)
        second = self.child(child["id"])
        self.assertIn("continuation 2 of 2", second["objective"])
        db.update(self.conn, second["id"], session_id="s-1", turns_used=10, status="running")
        self.d.continue_budget(db.get(self.conn, second["id"]), adapters.RunOutcome(session_id="s-1"),
                               good(), "ran out of time", allow_extension=False)
        self.assertIsNone(self.child(second["id"]))

    def test_config_check_and_the_live_config(self):
        self.assertEqual(budget.max_auto_continuations(self.cfg), 0)    # absent = off
        for bad in (9, -1, "2", 1.5):
            with self.subTest(value=bad):
                self.cfg.raw["budgets"]["max_auto_continuations"] = bad
                self.assertIn("max_auto_continuations must be an integer from 0 to 5", " | ".join(budget.check(self.cfg)))
        self.cfg.raw["budgets"]["max_auto_continuations"] = 2
        self.assertEqual(budget.check(self.cfg), [])
        real = config_mod.load(fixtures.DAEMON / "config" / "echo.toml")
        self.assertEqual(budget.max_auto_continuations(real), 2)
        self.assertEqual(budget.check(real), [])


if __name__ == "__main__":
    unittest.main()


class CleanupRecoveryTests(unittest.TestCase):
    """Review #495 (Dec 10, 2026) of PR #113: forced finalization, cleanup holds and deferred
    continuations. Each test drives finalize, process reconciliation and resume_deferred."""
    setUp = fixtures.BudgetTests.setUp
    tearDown = fixtures.BudgetTests.tearDown
    submit = fixtures.BudgetTests.submit
    on = AutoContinueTests.on
    events = AutoContinueTests.events
    child = AutoContinueTests.child
    TRIPWIRE = "'publish' files changed during this step without approval: added Builds/index.html"

    def timeout(self, gated, prepare=None, **patches):
        """A productive Claude run (root pid 100) killed at its deadline, through finalize."""
        self.cfg.raw["profiles"]["read_only"]["approvals"] = gated
        tid = self.submit("unfinished work")
        log = self.tmp / f"run-{tid}.jsonl"
        events = [{"type": "system", "subtype": "init", "session_id": "s-1"}]
        for i in range(4):
            events += [{"type": "assistant", "message": {"id": f"m{i}", "content": [
                           {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {"file_path": f"/f{i}"}}]}},
                       {"type": "user", "message": {"content": [
                           {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"contents {i}"}]}}]
        log.write_text("".join(json.dumps(e) + "\n" for e in events))
        db.update(self.conn, tid, status="running", started_at=time.time() - 5, log_path=str(log),
                  session_id="s-1", attempts=1, pid=100, pid_started="root")
        _launch_watch(self.cfg, self.conn, tid, log, gated)
        self.conn.execute("INSERT INTO claims(root_task, task_id, workspace, path, created_at) VALUES (?,?,?,?,?)",
                          (tid, tid, "ws", "/ws/Assets/a.cs", time.time()))
        # The monitor observed the run's root while it ran: evidence for this run.
        self.conn.execute("INSERT INTO process_inventory VALUES (?,?,?,?,?,?,?,?,?)",
                          (tid, str(log), 100, "root", 1, 100, 1, 1, "alive"))
        if prepare:
            prepare(tid, str(log))
        with patch.multiple(self.d, **patches) if patches else _nothing():
            self.d.finalize(db.get(self.conn, tid), -15, forced="timed_out")
        return tid

    def reconcile(self, snapshot=None):
        from echo_daemon import approvals, execution, operations, procinfo
        with patch.object(procinfo.os, "kill", side_effect=ProcessLookupError):
            execution.reconcile_held(self.conn, procinfo.ProcessSnapshot(snapshot or {}), time.time())
        approvals.reconcile_claims(self.conn)

    def resume(self):
        self.d._deferred_at = 0
        self.d.resume_deferred()

    def claims(self, tid):
        return self.conn.execute("SELECT COUNT(*) FROM claims WHERE root_task=? AND released_at IS NULL",
                                 (tid,)).fetchone()[0]

    def test_r1_a_security_stop_survives_forced_finalization_and_reconciliation(self):
        """An unauthorized publication change on a timed-out gated step stays held after every
        process is gone; only the cleanup flag lifts, and nothing resumes or releases claims."""
        self.on()
        tid = self.timeout(True, check_gates=lambda t: [self.TRIPWIRE])
        hold = db.get(self.conn, tid)["hold"]
        self.assertIn(self.TRIPWIRE, hold)
        self.assertIn("Process cleanup unverified after stop", hold)
        follow = db.create_followup(self.conn, db.get(self.conn, tid), "next", source="voice-reply")
        self.reconcile()
        self.assertEqual(db.get(self.conn, tid)["hold"], self.TRIPWIRE)
        self.resume()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE parent_id=? AND source LIKE '%auto%'",
                                           (tid,)).fetchone()[0], 0)
        self.assertEqual(self.claims(tid), 1)
        from echo_daemon import scheduling
        self.assertEqual(scheduling.wait(self.cfg, self.conn, db.get(self.conn, follow), []),
                         "workstream safety hold")

    def test_r1_model_mismatch_and_integration_holds_survive_a_cleanup_flag(self):
        tid = self.submit("x")
        db.update(self.conn, tid, hold="asset integration #7 needs reconciliation; retain claims and main_project lease")
        db.add_hold(self.conn, tid, "Process cleanup unverified after stop; retain claims until reconciled")
        db.add_hold(self.conn, tid, "Process cleanup unverified after stop; retain claims until reconciled")   # once
        self.assertEqual(db.get(self.conn, tid)["hold"], "asset integration #7 needs reconciliation; retain claims "
                         "and main_project lease; Process cleanup unverified after stop; retain claims until reconciled")

    def test_r3_a_failed_resume_keeps_the_deferral_and_retries(self):
        """Fault injection between the consumed marker and the continuation: nothing is
        consumed, the claims stay for the deferred work, and the next pass queues it once."""
        self.on()
        tid = self.timeout(True)
        self.assertEqual(len(self.events(tid, "auto_continue_deferred")), 1)
        self.reconcile()                                            # root gone: hold lifts
        self.assertIsNone(db.get(self.conn, tid)["hold"])
        self.assertEqual(self.claims(tid), 1)                       # kept for the deferred work
        with patch.object(db, "create_followup", side_effect=RuntimeError("interrupted")):
            self.resume()
        self.assertEqual(self.events(tid, "auto_continue_resumed"), [])
        self.assertIsNone(self.child(tid))
        self.reconcile()
        self.assertEqual(self.claims(tid), 1)                       # still deferred, still claimed
        self.resume()
        child = self.child(tid)
        self.assertEqual((child["source"], child["resume_session"]), ("auto-continue", "s-1"))
        self.assertEqual(self.events(tid, "auto_continue_resumed")[0]["task"], child["id"])
        self.resume()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE parent_id=?", (tid,)).fetchone()[0], 1)

    def test_r3_a_refused_resume_records_its_disposition_with_the_marker(self):
        self.on(cap=1)
        tid = self.timeout(True)
        self.reconcile()
        db.create_followup(self.conn, db.get(self.conn, tid), "owner's reply", source="voice-reply")
        self.resume()
        self.assertEqual(len(self.events(tid, "auto_continue_resumed")), 1)
        self.assertIn("already queued", self.events(tid, "auto_continue_refused")[-1]["refused"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE parent_id=?", (tid,)).fetchone()[0], 1)

    def test_r5_a_productive_leased_timeout_resumes_after_reconciliation(self):
        """End to end, ungated: the run timed out holding the Unity lease. The lease flag is
        cleanup, not a safety stop: the continuation is deferred, reconciliation releases the
        lease with the hold, and the same session resumes."""
        self.on()
        def lease(tid, log):
            self.conn.execute("INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) "
                              "VALUES (?,?,?,?,?)", (tid, tid, "host", "unity_batch", 1))
        tid = self.timeout(False, lease)
        t = db.get(self.conn, tid)
        self.assertIn("unity_batch", t["hold"])
        self.assertEqual(t["status"], "failed")                     # Echo's checkpoint close, not a decision
        self.assertIsNone(self.child(tid))
        self.assertEqual(len(self.events(tid, "auto_continue_deferred")), 1)
        self.reconcile({100: dict(pid=100, parent=1, group=100, identity="root", state="S")})   # root alive
        self.assertIn("unity_batch", db.get(self.conn, tid)["hold"])
        self.resume()
        self.assertIsNone(self.child(tid))
        self.reconcile()
        self.assertIsNone(db.get(self.conn, tid)["hold"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM resource_leases WHERE released_at IS NULL")
                         .fetchone()[0], 0)
        self.resume()
        child = self.child(tid)
        self.assertEqual((child["source"], child["resume_session"]), ("auto-continue", "s-1"))

    def test_r5_a_productive_timeout_with_registered_children_resumes_after_they_exit(self):
        from echo_daemon import operations, procinfo
        self.on()
        self.cfg.raw["execution"]["process_inventory"] = True
        helper = dict(pid=101, parent=100, group=100, identity="unity helper", state="S")
        def child_seen(tid, log):
            self.conn.execute("INSERT INTO process_inventory VALUES (?,?,?,?,?,?,?,?,?)",
                              (tid, log, 101, "unity helper", 100, 100, 1, 1, "alive"))
        with patch.object(operations, "process_snapshot", return_value=procinfo.ProcessSnapshot({101: helper})):
            tid = self.timeout(True, child_seen)
        hold = db.get(self.conn, tid)["hold"]
        self.assertIn(operations.PROCESS_HOLD, hold)
        self.assertEqual(operations.without_flags(hold, operations.cleanup_flags(hold)), None)
        self.assertEqual(len(self.events(tid, "auto_continue_deferred")), 1)
        self.reconcile({101: dict(helper, parent=1)})               # helper outlived the agent
        self.assertIn(operations.PROCESS_HOLD, db.get(self.conn, tid)["hold"])
        self.reconcile()
        self.assertIsNone(db.get(self.conn, tid)["hold"])
        self.resume()
        self.assertEqual(self.child(tid)["resume_session"], "s-1")

    def test_r5_an_agent_report_is_never_continued_over(self):
        """Control: a cleanup flag alone does not turn the agent's own answer into a continuation."""
        self.on()
        def lease(tid, log):
            self.conn.execute("INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) "
                              "VALUES (?,?,?,?,?)", (tid, tid, "host", "unity_batch", 1))
        report = {"status": "done", "summary": "built", "questions": [], "changed": [], "verification": "ok"}
        with patch("echo_daemon.runner.parse_report", return_value=report):
            tid = self.timeout(False, lease)
        self.assertIn("unity_batch", db.get(self.conn, tid)["hold"])
        self.assertEqual(self.events(tid, "auto_continue_deferred"), [])
        self.reconcile()
        self.resume()
        self.assertIsNone(self.child(tid))


class _nothing:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
