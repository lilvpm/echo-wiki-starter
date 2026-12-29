"""Voice submission limits (mcp_server.Tools._check_caps): no daily cap on owner voice tasks
and replies, a short-window runaway guard, no cap on how many voice tasks are queued or running
(removed Dec 8, 2026; conflicts are coordinated by the scheduler, not refused at submission),
and corrections that still queue in order behind their workstream's live step.

Run from the repo root:  python3 -m unittest discover -s daemon/tests -v
"""

import inspect
import json
import os
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest import mock
from contextlib import closing
from pathlib import Path

DAEMON = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DAEMON))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from echo_daemon import db, mcp_server  # noqa: E402
from echo_daemon.runner import Daemon  # noqa: E402
from test_daemon import make_config  # noqa: E402

os.environ.pop("ECHO_STATE_DIR", None)


class VoiceLimitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(Path(self._tmp.name))
        v = self.cfg.raw["mcp"]["voice"]
        v.pop("max_per_day", None)          # as shipped: no daily cap
        v.update(max_per_burst=15, burst_window_seconds=600)
        self.v = v
        self.tools = mcp_server.Tools(self.cfg)
        self.conn = db.connect(self.cfg.db_path)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def add(self, n, source="voice", age=0, status="done", session="s"):
        ids = []
        for i in range(n):
            tid = db.create_task(self.conn, objective=f"t{i}", agent="fake", workspace="ws",
                                 profile="read_only", max_attempts=1, timeout_seconds=9, source=source)
            self.conn.execute("UPDATE tasks SET created_at=?, status=?, session_id=? WHERE id=?",
                              (time.time() - age, status, session, tid))
            ids.append(tid)
        self.conn.commit()
        return ids

    def start(self, objective="x"):
        return self.tools.start_echo_task(objective=objective, workspace="ws", agent="fake")

    # ------------------------------------------------------------ daily cap
    def test_no_daily_cap_on_voice_tasks_and_replies(self):
        self.add(30, "voice", age=3600)
        done = self.add(30, "voice-reply", age=7200)
        self.assertIn("queued", json.loads(self.start()))       # 60 in 24 h: still accepted
        self.assertIn("queued", json.loads(self.tools.reply_to_echo_task(done[0], "a correction")))

    def test_max_per_day_still_honoured_when_configured(self):
        self.v["max_per_day"] = 5
        self.add(5, "voice", age=3600)
        with self.assertRaisesRegex(ValueError, "daily voice task limit"):
            self.start()

    def test_ask_claude_keeps_its_daily_cap(self):
        self.v["consults_per_day"] = 3
        self.add(3, "voice-consult", age=3600)
        with closing(db.connect(self.cfg.db_path)) as c:
            with self.assertRaisesRegex(ValueError, "daily ask_claude limit"):
                self.tools._check_caps(c, self.v, consult=True)

    # ------------------------------------------------------------ runaway guard
    def test_runaway_guard_refuses_a_burst_and_clears(self):
        ids = self.add(10, "voice") + self.add(5, "voice-reply")   # 15 within the window
        with self.assertRaisesRegex(ValueError, "runaway guard"):
            self.start()
        with self.assertRaisesRegex(ValueError, "runaway guard"):
            self.tools.reply_to_echo_task(ids[0], "again")
        self.conn.execute("UPDATE tasks SET created_at=?", (time.time() - 601,))
        self.conn.commit()
        self.assertIn("queued", json.loads(self.start()))      # window passed

    def test_runaway_guard_ignores_cli_tasks(self):
        self.add(40, "cli")
        self.assertIn("queued", json.loads(self.start()))

    def test_runaway_guard_can_be_turned_off(self):
        self.v["max_per_burst"] = 0
        self.add(30, "voice")
        self.assertIn("queued", json.loads(self.start()))

    # ------------------------------------------------------------ concurrency
    def test_no_cap_on_queued_or_running_voice_tasks(self):
        self.add(12, "voice", status="running", age=3600)     # outside the runaway window
        self.add(6, "voice-reply", status="queued", age=3600)
        self.v["max_active"] = 1      # a stale key from an old config is ignored, never a gate
        self.assertIn("queued", json.loads(self.start()))
        (live,) = self.add(1, "voice", status="running")
        self.assertIn("queued", json.loads(self.tools.reply_to_echo_task(live, "also this")))
        (finished,) = self.add(1, "voice", status="done")
        self.assertIn("queued", json.loads(self.tools.reply_to_echo_task(finished, "carry on")))

    def test_independent_start_while_a_workstream_is_active_is_a_separate_root(self):
        (live,) = self.add(1, "voice", status="running")
        out = json.loads(self.start("an unrelated objective"))
        new = db.get(self.conn, out["queued"])
        self.assertEqual((new["parent_id"], new["depends_on"]), (None, None))

    def test_correction_to_a_live_step_queues_behind_it_in_order(self):
        live, other = self.add(2, "voice", status="running")
        first = json.loads(self.tools.reply_to_echo_task(live, "use the blue variant instead"))["queued"]
        second = json.loads(self.tools.reply_to_echo_task(live, "second fix"))["queued"]
        self.assertEqual((db.get(self.conn, first)["depends_on"], db.get(self.conn, first)["status"]),
                         (live, "queued"))
        self.assertEqual(db.get(self.conn, second)["depends_on"], first)   # chained, not parallel

    def _launchable(self, d):
        """Task ids start_ready would launch now (launching stubbed out)."""
        started = []
        self.cfg.daemon["max_concurrent"] = 10
        with mock.patch.object(d, "launch", lambda t, ws: started.append(t["id"])):
            d.start_ready()
        return started

    def test_scheduler_still_serializes_a_workstream_and_honours_its_hold(self):
        d = Daemon(self.cfg)                    # before the rows below, so nothing is re-adopted
        (live,) = self.add(1, "voice", status="running")
        first = json.loads(self.tools.reply_to_echo_task(live, "first fix"))["queued"]
        json.loads(self.tools.reply_to_echo_task(live, "second fix"))
        self.assertEqual(self._launchable(d), [])   # both wait behind the live step
        db.update(self.conn, live, status="needs_decision", session_id="s", hold="safety stop")
        self.assertEqual(self._launchable(d), [])   # held: nothing behind it launches
        db.update(self.conn, live, hold=None)
        self.assertEqual(self._launchable(d), [first])   # released: `first` launches, `second` waits

    def test_reply_receipt_states_environment_and_what_it_waits_for(self):
        (live,) = self.add(1, "voice", status="running")
        out = json.loads(self.tools.reply_to_echo_task(live, "a correction"))
        self.assertEqual((out["agent"], out["workspace"], out["profile"]), ("fake", "ws", "read_only"))
        self.assertEqual(out["steps_ahead"], 1)
        self.assertIn(f"#{live} (running)", out["note"])
        (ended,) = self.add(1, "voice", status="done")
        out = json.loads(self.tools.reply_to_echo_task(ended, "carry on"))
        self.assertEqual(out["steps_ahead"], 0)
        self.assertNotIn("runs now", out["note"])
        self.assertIn("conflicting files", out["note"])

    # ------------------------------------------------------------ concurrent calls
    def _race(self, calls):
        """Run calls on threads at once, with every insert slowed so an unserialized check and
        insert would interleave. Returns (outputs, errors)."""
        real = db.create_task

        def slow(*a, **kw):
            time.sleep(0.2)
            return real(*a, **kw)
        results, errors, gate = [], [], threading.Barrier(len(calls))

        def run(fn):
            gate.wait()
            try:
                results.append(fn())
            except ValueError as e:
                errors.append(str(e))
        with mock.patch.object(db, "create_task", slow):
            threads = [threading.Thread(target=run, args=(fn,)) for fn in calls]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        return results, errors

    def test_concurrent_starts_cannot_overshoot_the_runaway_guard(self):
        self.add(14, "voice")                     # one below the limit
        results, errors = self._race([lambda i=i: self.start(f"s{i}") for i in range(4)])
        self.assertEqual(len(results), 1, errors)
        self.assertTrue(all("runaway guard" in e for e in errors), errors)

    def test_concurrent_replies_chain_in_order(self):
        (live,) = self.add(1, "voice", status="running")
        results, errors = self._race([lambda i=i: self.tools.reply_to_echo_task(live, f"fix {i}")
                                      for i in range(3)])
        self.assertFalse(errors)
        steps = sorted((db.get(self.conn, json.loads(r)["queued"]) for r in results),
                       key=lambda s: s["id"])
        # Each reply waits for the one before it, not all three for the same parent.
        self.assertEqual([s["depends_on"] for s in steps], [live, steps[0]["id"], steps[1]["id"]])

    def ask(self, q):
        return self.tools.ask_claude(question=q, about="force")

    def test_concurrent_questions_cannot_overshoot_the_daily_question_cap(self):
        self.v.update(consults_per_day=3, consult_wait_seconds=0)
        self.add(2, "voice-consult", age=3600)
        results, errors = self._race([lambda i=i: self.ask(f"q{i}") for i in range(4)])
        self.assertEqual(len(results), 1, errors)
        self.assertTrue(all("daily ask_claude limit" in e for e in errors), errors)

    def test_question_and_task_at_once_are_both_accepted(self):
        self.v["consult_wait_seconds"] = 0
        self.add(4, "voice", status="running")
        results, errors = self._race([lambda: self.start("s"), lambda: self.ask("q")])
        self.assertEqual((len(results), errors), (2, []))

    def test_ask_claude_refuses_an_explicit_other_project_for_a_conversation(self):
        self.v.update(consult_wait_seconds=0, consult_workspaces={"force": "ws", "echo": "echo_ws"})
        root = json.loads(self.ask("first question"))["queued"]
        db.update(self.conn, root, status="done", session_id="s")
        n = self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "is about force, not echo"):
            self.tools.ask_claude(question="and Echo?", about="echo", conversation=root)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], n)   # nothing asked
        out = json.loads(self.tools.ask_claude(question="go on", conversation=root))      # omitted: its own
        self.assertEqual(db.get(self.conn, out["queued"])["parent_id"], root)
        out = json.loads(self.tools.ask_claude(question="same project", about="force", conversation=root))
        self.assertEqual(db.get(self.conn, out["queued"])["workspace"], "ws")

    def test_ask_claude_releases_the_lock_before_waiting(self):
        self.v["consult_wait_seconds"] = 3
        waiting = threading.Thread(target=self.ask, args=("slow question",))
        waiting.start()
        time.sleep(0.5)                                  # now inside _wait_answer
        t0 = time.time()
        self.assertIn("queued", json.loads(self.start("meanwhile")))
        self.assertLess(time.time() - t0, 1.5)
        waiting.join(10)

    def test_wrapped_tools_keep_their_signatures(self):
        # handle_rpc checks arguments with inspect.signature on the instance's method.
        for name in (n for n in mcp_server.ADMITTING_TOOLS if hasattr(mcp_server.Tools, n)):
            unbound = list(inspect.signature(getattr(mcp_server.Tools, name)).parameters)[1:]
            self.assertEqual(list(inspect.signature(getattr(self.tools, name)).parameters), unbound)

    # ------------------------------------------------------------ shipped config
    def test_shipped_config(self):
        v = tomllib.loads((DAEMON / "config" / "echo.toml").read_text())["mcp"]["voice"]
        self.assertNotIn("max_per_day", v)
        self.assertNotIn("max_active", v)          # no cap on queued or running voice tasks
        self.assertNotIn("single_workstream", v)   # independent objectives are separate roots
        self.assertEqual((v["max_per_burst"], v["burst_window_seconds"]), (15, 600))
        self.assertIn("consults_per_day", v)


if __name__ == "__main__":
    unittest.main()
