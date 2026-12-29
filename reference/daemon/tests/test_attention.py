"""What still needs the owner (db.attention), the briefing's waiting list and
`echoctl close`. Stale records (Dec 14, 2026): 153 steps looked open while about
70 were; every needs_approval step's approval had been used or denied, and 78
had been continued by a follow-up.

Run from the repo root:  python3 -m unittest discover -s daemon/tests -v
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

DAEMON = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DAEMON))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from echo_daemon import cli, db, mcp_server  # noqa: E402
from test_daemon import make_config  # noqa: E402

os.environ.pop("ECHO_STATE_DIR", None)


class AttentionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.conn = db.connect(self.cfg.db_path)
        os.environ.pop("ECHO_TASK_ID", None)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def step(self, status, parent=None, finished=None, **fields):
        tid = db.create_task(self.conn, objective=f"step {status}", agent="fake", workspace="dev",
                             profile="dev", parent_id=parent, max_attempts=1, timeout_seconds=30)
        db.update(self.conn, tid, status=status, finished_at=finished or time.time(),
                  result_json=json.dumps({"status": status, "questions": [f"question of a {status} step"]}),
                  **fields)
        return tid

    def approval(self, task_id, status):
        now = time.time()
        return self.conn.execute("INSERT INTO approvals(task_id, category, action, status, created_at, updated_at) "
                                 "VALUES (?,?,?,?,?,?)", (task_id, "server", "restart it", status, now, now)).lastrowid

    def why(self, tid):
        return db.attention(self.conn, db.get(self.conn, tid))

    def test_open_question_counts_until_a_follow_up_continues_it(self):
        asked = self.step("needs_decision")
        self.assertEqual(self.why(asked), "needs_decision")
        answer = self.step("queued", parent=asked)
        self.assertIsNone(self.why(asked))
        db.update(self.conn, answer, status="needs_decision")
        self.assertIsNone(self.why(asked))              # the follow-up carries what is still open
        self.assertEqual(self.why(answer), "needs_decision")
        db.update(self.conn, answer, status="done")
        self.assertIsNone(self.why(answer))

    def test_a_failed_follow_up_hides_nothing(self):
        for outcome in ("failed", "timed_out", "cancelled"):
            asked = self.step("needs_decision")
            self.step(outcome, parent=asked)
            self.assertEqual(self.why(asked), "needs_decision", outcome)
        blocked = self.step("blocked")
        self.step("failed", parent=blocked)
        self.step("done", parent=blocked)               # a later follow-up that worked does settle it
        self.assertIsNone(self.why(blocked))

    def test_a_successful_retry_of_a_failed_answer_settles_the_question(self):
        asked = self.step("needs_decision")
        answer = self.step("failed", parent=asked)
        self.assertEqual(self.why(asked), "needs_decision")
        retry = self.step("queued", parent=answer)
        self.assertIsNone(self.why(asked))
        db.update(self.conn, retry, status="timed_out")
        self.assertEqual(self.why(asked), "needs_decision")     # every attempt failed: still open

    def test_concurrent_first_connections_tolerate_the_same_migration(self):
        other = db.connect(self.cfg.db_path)
        try:
            db._add_column(other, "tasks", "migrated_twice", "TEXT")
            db._add_column(self.conn, "tasks", "migrated_twice", "TEXT")   # lost the race: no error
            with self.assertRaises(Exception):
                db._add_column(self.conn, "no_such_table", "x", "TEXT")
        finally:
            other.close()

    def test_safety_stop_and_pending_approval_always_count(self):
        held = self.step("needs_decision", hold="'echo_security' files changed")
        self.step("done", parent=held)
        self.assertTrue(self.why(held).startswith("safety stop:"))
        cancelled = self.step("cancelled", hold="'publish' files changed")
        self.assertTrue(self.why(cancelled).startswith("safety stop:"))
        asking = self.step("needs_approval")
        aid = self.approval(asking, "pending")
        self.step("done", parent=asking)
        self.assertEqual(self.why(asking), f"approval #{aid} pending")
        self.assertIsNone(self.why(self.step("done")))

    def test_a_decided_approval_settles_the_step_that_asked(self):
        for decided in ("used", "denied"):
            asking = self.step("needs_approval")
            self.approval(asking, decided)
            self.assertIsNone(self.why(asking), decided)
        lapsed = self.step("needs_approval")
        self.approval(lapsed, "expired")
        self.assertEqual(self.why(lapsed), "needs_approval")
        self.assertEqual(self.why(self.step("needs_approval")), "needs_approval")

    def test_waiting_list_keeps_old_safety_stops_but_not_old_questions(self):
        month = time.time() - 30 * 86400
        old_question = self.step("needs_decision", finished=month)
        old_hold = self.step("needs_decision", finished=month, hold="'publish' files changed")
        old_approval = self.step("needs_approval", finished=month)
        self.approval(old_approval, "pending")
        new_question = self.step("blocked")
        settled = self.step("needs_decision")
        self.step("done", parent=settled)
        ids = [t["id"] for t, _ in db.waiting_on_owner(self.conn, since=time.time() - 14 * 86400)]
        self.assertEqual(ids, [new_question, old_approval, old_hold])
        everything = [t["id"] for t, _ in db.waiting_on_owner(self.conn)]
        self.assertEqual(everything, [new_question, old_approval, old_hold, old_question])

    def test_briefing_uses_the_same_rule(self):
        settled = self.step("needs_decision")
        self.step("done", parent=settled)
        open_ = self.step("needs_decision")
        for _ in range(6):
            self.step("blocked")
        brief = json.loads(mcp_server.Tools(self.cfg).echo_briefing())
        listed = [w["task"] for w in brief["waiting_on_owner"]]
        self.assertNotIn(settled, listed)
        self.assertEqual(len(listed), 5)
        self.assertEqual(brief["more_waiting_on_owner"], 2)
        self.assertTrue(all(w["why"] for w in brief["waiting_on_owner"]))
        self.assertIn(open_, [t["id"] for t, _ in db.waiting_on_owner(self.conn)])

    def close(self, tid, reason="settled elsewhere", ready_docs=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_close(self.cfg, self.conn, SimpleNamespace(id=tid, reason=reason, ready_docs=ready_docs))
        return out.getvalue()

    def test_close_keeps_history_and_stops_waiting(self):
        root = self.step("needs_decision")
        child = self.step("blocked", parent=root)
        out = self.close(child, "work verified in main; flag was a false alarm")
        self.assertIn(f"closed workstream #{root}", out)
        for tid, status in ((root, "needs_decision"), (child, "blocked")):
            t = db.get(self.conn, tid)
            self.assertEqual(t["status"], status)                 # history kept
            self.assertTrue(t["closed_at"])
            self.assertIsNone(self.why(tid))
        kinds = [e["kind"] for e in db.events_for(self.conn, child)]
        self.assertIn("owner_closed", kinds)
        self.assertIn("nothing was waiting", self.close(root))   # idempotent

    def test_close_refuses_live_steps_safety_stops_and_pending_approvals(self):
        cases = []
        live = self.step("needs_decision"); self.step("running", parent=live); cases.append((live, "running"))
        held = self.step("needs_decision", hold="'echo_security' files changed"); cases.append((held, "safety stop"))
        asking = self.step("needs_approval"); self.approval(asking, "pending"); cases.append((asking, "pending"))
        for tid, words in cases:
            with self.assertRaises(SystemExit) as raised:
                self.close(tid)
            self.assertIn(words, str(raised.exception))
            self.assertFalse(db.get(self.conn, tid)["closed_at"])
        with self.assertRaises(SystemExit):
            self.close(self.step("needs_decision"), reason="   ")

    def test_close_is_owner_only(self):
        tid = self.step("needs_decision")
        os.environ["ECHO_TASK_ID"] = "1"
        try:
            with self.assertRaises(ValueError):
                self.close(tid)
        finally:
            os.environ.pop("ECHO_TASK_ID", None)
        self.assertFalse(db.get(self.conn, tid)["closed_at"])

    def test_close_ready_docs_touches_only_its_own_updates_and_no_permission_block(self):
        now = time.time()
        mine, theirs = self.step("needs_decision"), self.step("needs_decision")
        doc = "CodexAssistance/ECHO_CHANGELOG.md"
        ids = {}
        for owner in (mine, theirs):
            ids[owner] = self.conn.execute(
                "INSERT INTO doc_updates(root_task, task_id, workspace, doc, mode, base, proposed, status, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (owner, owner, "dev", doc, "entry", "", "x", "staged", now, now)).lastrowid
        self.conn.execute("INSERT INTO doc_access_blocks VALUES (?,?,?)", (doc, "permission denied", now))
        self.close(mine, ready_docs=True)
        state = dict(self.conn.execute("SELECT id, status FROM doc_updates").fetchall())
        self.assertEqual((state[ids[mine]], state[ids[theirs]]), ("ready", "staged"))
        self.assertTrue(self.conn.execute("SELECT 1 FROM doc_access_blocks WHERE doc=?", (doc,)).fetchone())

    def test_close_reports_staged_docs_and_can_ready_them(self):
        now = time.time()
        for close_with_docs in (False, True):
            tid = self.step("needs_decision")
            uid = self.conn.execute(
                "INSERT INTO doc_updates(root_task, task_id, workspace, doc, mode, base, proposed, status, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tid, tid, "dev", "CodexAssistance/ECHO_CHANGELOG.md", "entry", "", "x", "staged", now, now)).lastrowid
            out = self.close(tid, ready_docs=close_with_docs)
            self.assertIn(f"#{uid}", out)
            status = self.conn.execute("SELECT status FROM doc_updates WHERE id=?", (uid,)).fetchone()[0]
            self.assertEqual(status, "ready" if close_with_docs else "staged")


if __name__ == "__main__":
    unittest.main()
