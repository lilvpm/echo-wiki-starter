"""An accepted cancellation is final: the task ends `cancelled` and never runs again, whatever
finalization path it was on (quota recovery, extension, retry, automatic continuation, a
consultation's wrap-up), and a cancel aimed at a step Echo already continued reaches the
continuation. Disposable databases and the fake agent only.

Run from the repo root:  python3 -m unittest discover -s daemon/tests -v
"""
import json
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import adapters, budget, db, execution
from echo_daemon.runner import Daemon

LIVE = ("queued", "waiting_quota", "running")


class CancellationTests(unittest.TestCase):
    setUp = fixtures.BudgetTests.setUp
    tearDown = fixtures.BudgetTests.tearDown
    submit = fixtures.BudgetTests.submit
    launches = fixtures.BudgetTests.launches

    def kinds(self, tid):
        return [e["kind"] for e in db.events_for(self.conn, tid)]

    def child(self, tid):
        return self.conn.execute("SELECT * FROM tasks WHERE parent_id=?", (tid,)).fetchone()

    def run_until(self, tid, statuses=db.TERMINAL, limit=20):
        end = time.time() + limit
        while time.time() < end:
            self.d.tick()
            t = db.get(self.conn, tid)
            if t["status"] in statuses:
                return t
            time.sleep(0.05)
        self.fail(f"task {tid} stuck in {db.get(self.conn, tid)['status']}")

    # ---- the invariant, at the database ------------------------------------------
    def test_no_writer_can_requeue_or_rerun_a_cancelled_task(self):
        for cancelled in ("cancel_requested", "cancelled"):
            for live in LIVE:
                tid = self.submit("stop me")
                db.update(self.conn, tid, status=cancelled)
                changed = self.conn.execute("UPDATE tasks SET status=?, error='revived' WHERE id=?",
                                            (live, tid)).rowcount
                t = db.get(self.conn, tid)
                self.assertEqual((changed, t["status"], t["error"]), (0, cancelled, None), (cancelled, live))
                db.update(self.conn, tid, status=live, resume_after=time.time())      # the daemon's own helper
                self.assertEqual(db.get(self.conn, tid)["status"], cancelled)
        tid = self.submit("normal work")              # every other transition is untouched
        for status in ("running", "waiting_quota", "queued", "running", "cancel_requested", "cancelled"):
            db.update(self.conn, tid, status=status)
            self.assertEqual(db.get(self.conn, tid)["status"], status)
        other = self.submit("stopped without ever running")
        db.update(self.conn, other, status="cancel_requested", error="kept")          # other columns still write
        self.assertEqual(db.get(self.conn, other)["error"], "kept")

    def test_the_rule_is_installed_on_an_existing_database(self):
        self.conn.execute("DROP TRIGGER cancelled_tasks_never_resume")               # a database from before it
        tid = self.submit("old row")
        db.update(self.conn, tid, status="cancelled")
        again = db.connect(self.cfg.db_path)
        try:
            again.execute("UPDATE tasks SET status='queued' WHERE id=?", (tid,))
            self.assertEqual(db.get(again, tid)["status"], "cancelled")
        finally:
            again.close()

    # ---- review #254 R8: quota recovery ------------------------------------------
    def quota_cancel(self):
        """A real run that ends on a native quota rejection, cancelled while Echo reads that
        telemetry (after finalize's last cancellation check)."""
        self.cfg.raw["execution"] = {"quota_admission": True, "deterministic_recovery": True}
        tid = self.submit("NATIVEQUOTAONCE")
        other = db.connect(self.cfg.db_path)
        self.addCleanup(other.close)
        real = execution.routing.task_quota
        fired = []

        def cancel_then_read(task, cfg):
            if task["id"] == tid and not fired:
                fired.append(1)
                db.request_cancel(other, tid, source="voice")
            return real(task, cfg)
        with patch.object(execution.routing, "task_quota", side_effect=cancel_then_read):
            t = self.run_until(tid, statuses=db.TERMINAL | {"waiting_quota"})
        self.assertTrue(fired)
        return tid, t

    def test_a_cancellation_accepted_during_quota_finalization_wins(self):
        tid, t = self.quota_cancel()
        self.assertEqual((t["status"], t["quota_retries"] or 0, t["resume_after"]), ("cancelled", 0, None))
        kinds = self.kinds(tid)
        self.assertIn("cancel_requested", kinds)
        self.assertNotIn("quota_deferred", kinds)
        self.assertNotIn("requeued", kinds)
        # After the quota resets, nothing admits or launches it again.
        self.conn.execute("UPDATE reviewer_quota SET blocked_until=?", (time.time() - 60,))
        self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, tid)))
        for _ in range(5):
            self.d.tick()
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["attempts"], len(self.launches(tid))), ("cancelled", 1, 1))
        self.assertIsNone(self.child(tid))

    def test_without_a_cancellation_the_quota_wait_still_resumes(self):
        self.cfg.raw["execution"] = {"quota_admission": True, "deterministic_recovery": True}
        tid = self.submit("NATIVEQUOTAONCE")
        waiting = self.run_until(tid, statuses={"waiting_quota"})
        self.assertIn("quota_deferred", self.kinds(tid))
        db.request_cancel(self.conn, tid)             # cancelled while it waits for the reset
        self.conn.execute("UPDATE reviewer_quota SET blocked_until=?", (time.time() - 60,))
        t = self.run_until(tid)
        self.assertEqual((t["status"], t["attempts"]), ("cancelled", waiting["attempts"]))
        self.assertEqual(len(self.launches(tid)), 1)

    # ---- every way a step is recorded as ended -----------------------------------
    def test_an_accepted_cancellation_is_never_overwritten_by_another_ending(self):
        for status in ("failed", "done", "blocked", "needs_decision", "timed_out"):
            tid = self.submit("ending " + status)
            db.update(self.conn, tid, status="running", started_at=time.time())
            db.request_cancel(self.conn, tid)
            self.d.close(tid, status, summary="what the step was about to be recorded as")
            t = db.get(self.conn, tid)
            self.assertEqual((t["status"], t["result_status"]), ("cancelled", "cancelled"), status)
            self.assertIsNone(self.child(tid))

    def test_a_cancelled_question_gets_no_wrap_up_run(self):
        self.cfg.raw.pop("budgets", None)             # the old consultation path: failed, then a wrap-up
        tid = db.create_task(self.conn, objective="a spoken question", agent="fake", workspace="ws",
                             profile="read_only", max_attempts=1, timeout_seconds=30, max_turns=3,
                             source="voice-consult")
        log = self.tmp / "consult.jsonl"
        log.write_text("".join(json.dumps(e) + "\n" for e in (
            {"type": "system", "subtype": "init", "session_id": "s-9"},
            {"type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": "s-9"})))
        db.update(self.conn, tid, status="running", started_at=time.time() - 2, log_path=str(log),
                  session_id="s-9", attempts=1)
        other = db.connect(self.cfg.db_path)
        self.addCleanup(other.close)
        real = self.d.budgeted

        def cancel_late(task):                        # after finalize's last cancellation check
            db.request_cancel(other, tid, source="voice")
            return real(task)
        with patch.object(self.d, "budgeted", side_effect=cancel_late):
            self.d.finalize(db.get(self.conn, tid), 0)
        self.assertEqual(db.get(self.conn, tid)["status"], "cancelled")
        self.assertIsNone(self.child(tid))            # no "answer from what you found" follow-up
        # Not cancelled: the wrap-up still happens.
        again = db.create_task(self.conn, objective="another question", agent="fake", workspace="ws",
                               profile="read_only", max_attempts=1, timeout_seconds=30, max_turns=3,
                               source="voice-consult")
        db.update(self.conn, again, status="running", started_at=time.time() - 2, log_path=str(log),
                  session_id="s-9", attempts=1)
        self.d.finalize(db.get(self.conn, again), 0)
        self.assertEqual((db.get(self.conn, again)["status"], self.child(again)["source"]), ("failed", "voice-consult"))

    # ---- cancelling the step the owner saw, after Echo continued it ---------------
    def continued(self):
        self.cfg.raw["budgets"]["max_auto_continuations"] = 2
        self.cfg.raw["execution"] = {"deterministic_recovery": True}
        tid = self.submit("unfinished work", source="voice")
        db.update(self.conn, tid, session_id="s-1", turns_used=10, status="running")
        tracker = budget.Tracker("claude")
        for i in range(4):
            tracker.feed({"type": "assistant", "message": {"id": f"m{i}", "content": [
                {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {"file_path": f"/f{i}"}}]}})
            tracker.feed({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"contents {i}"}]}})
        self.assertTrue(self.d.continue_budget(db.get(self.conn, tid), adapters.RunOutcome(session_id="s-1"),
                                               tracker, "ran out of time", allow_extension=False))
        child = self.child(tid)
        self.assertEqual((db.get(self.conn, tid)["status"], child["source"], child["status"]),
                         ("failed", "voice-auto-continue", "queued"))
        return tid, child["id"]

    def test_cancelling_an_ended_step_stops_its_automatic_continuation(self):
        tid, cid = self.continued()
        db.request_cancel(self.conn, tid, source="voice")             # "stop task <the one I was told about>"
        self.assertEqual((db.get(self.conn, tid)["status"], db.get(self.conn, cid)["status"]),
                         ("failed", "cancel_requested"))
        detail = [json.loads(e["detail"]) for e in db.events_for(self.conn, cid) if e["kind"] == "cancel_requested"]
        self.assertIn(f"automatic continuation of #{tid}", detail[0]["source"])
        self.d.tick()
        self.assertEqual((db.get(self.conn, cid)["status"], self.launches(cid)), ("cancelled", []))
        with self.assertRaisesRegex(ValueError, "not active"):        # nothing left to stop
            db.request_cancel(self.conn, tid)
        with self.assertRaisesRegex(ValueError, "not active"):
            db.request_cancel(self.conn, cid)

    def test_cancelling_an_ended_step_does_not_touch_the_owners_own_follow_ups(self):
        tid = self.submit("finished")
        db.update(self.conn, tid, status="done", session_id="s-2")
        reply = db.create_followup(self.conn, db.get(self.conn, tid), "and now this", source="voice-reply")
        with self.assertRaisesRegex(ValueError, "not active"):
            db.request_cancel(self.conn, tid)
        self.assertEqual(db.get(self.conn, reply)["status"], "queued")


if __name__ == "__main__":
    unittest.main()
