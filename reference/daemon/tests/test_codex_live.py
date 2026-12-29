"""Exercise the real runner, bridge, guard environment, log reader and steering store."""
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import adapters, budget, db, steering


class LiveCodexTests(unittest.TestCase):
    tearDown = fixtures.DaemonTests.tearDown
    submit = fixtures.ApprovalTests.submit

    def setUp(self):
        fixtures.ApprovalTests.setUp(self)
        self.addCleanup(self.conn.close)
        cli = self.tmp / "test codex"
        cli.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("fake_codex_server.py").read_text())
        cli.chmod(0o755)
        raw = self.cfg.raw
        raw["daemon"]["scrub_env"].append("OPENAI_API_KEY")
        raw["steering"] = {"live_codex": True}
        raw["execution"] = {"disable_children": True}
        raw["agents"]["fake"] = dict(kind="codex", command=str(cli), models=["gpt-6.3-astra"],
                                    default_model="gpt-6.3-astra", default_effort="high", efforts=["high"],
                                    sessions_dir=str(self.tmp / "sessions"),
                                    model_min_cli={"gpt-6.3-astra": "0.177.3"})

    def task(self):
        return db.get(self.conn, self.tid)

    def wait(self, condition):
        end = time.monotonic() + 12
        while time.monotonic() < end:
            if condition():
                return
            if self.task()["status"] in db.TERMINAL:
                break
            self.d.tick()
            time.sleep(.04)
        t = self.task()
        self.fail((t["status"], t["error"], Path(t["log_path"]).read_text()[-1000:] if t["log_path"] else ""))

    def start(self, mode):
        (self.tmp / "scenario").write_text(mode)
        self.tid = self.submit("verify steering")
        if mode == "resume":
            db.update(self.conn, self.tid, resume_session="thread-544")
        self.wait(lambda: (self.tmp / "ready").exists())
        self.assertTrue(steering.channel_open(self.conn, self.task()))

    def send(self, text="blue Ω"):
        self.conn.execute("BEGIN IMMEDIATE")
        result = steering.steer(self.cfg, self.conn, self.tid, text, source="voice-steer")
        self.conn.execute("COMMIT")
        self.assertEqual((result["state"], result["route"]), ("pending", "live"))
        return result["steering"]

    def finish(self):
        self.wait(lambda: self.task()["status"] in db.TERMINAL)
        self.assertFalse(steering.channel_open(self.conn, self.task()))
        return steering.describe(self.conn, self.tid)

    def requests(self):
        return [json.loads(line) for line in (self.tmp / "requests").read_text().splitlines()]

    def test_multiple_steers_confirm_in_order_on_original_turn_and_account_for_commands(self):
        with patch.dict(os.environ, OPENAI_API_KEY="fixture"):
            self.start("two")
        self.send()
        self.send("second")
        rows = self.finish()
        self.assertEqual([r["state"] for r in rows], ["delivered", "delivered"])
        t = self.task()
        self.assertEqual((t["status"], t["session_id"], t["model_used"]), ("done", "thread-544", "gpt-6.3-astra"))
        self.assertLess(t["result_summary"].index("blue Ω"), t["result_summary"].index("second"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        log = Path(t["log_path"])
        self.assertEqual(adapters.for_agent(self.cfg, "fake").read(log).stats["usage"]["output_tokens"], 123)
        tracker = budget.Tracker.from_log(log, "codex")
        self.assertEqual((tracker.tool_calls, tracker.errors, tracker.turns), (1, 0, 0))
        self.assertFalse(tracker.pending_calls)

    def test_resume_pins_thread_model_and_effort(self):
        self.start("resume")
        self.send()
        self.assertEqual(self.finish()[0]["state"], "delivered")
        self.assertEqual(self.task()["status"], "done")

    def test_stale_turn_never_retargets_and_defers_once(self):
        self.start("stale")
        self.send()
        row, = self.finish()
        self.assertEqual((row["state"], row["route"]), ("deferred", "followup"))
        nxt = db.get(self.conn, row["carried_by"])
        self.assertEqual(nxt["parent_id"], self.tid)
        self.assertIsNone(nxt["approval_id"])
        self.assertEqual(sum(x.get("method") == "turn/steer" for x in self.requests()), 1)

    def test_lost_response_reconciles_native_history(self):
        self.start("history")
        self.send()
        self.assertEqual(self.finish()[0]["state"], "delivered")
        self.assertEqual(self.requests()[-1]["method"], "thread/turns/list")

    def test_ack_wrong_turn_client_and_changed_text_are_not_receipts(self):
        self.start("uncertain")
        self.send()
        self.assertEqual(self.finish()[0]["state"], "uncertain")
        self.assertIn("Steering #1 unconfirmed", self.task()["result_summary"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)

    def test_disconnect_after_send_does_not_duplicate_on_retry(self):
        self.start("disconnect")
        db.update(self.conn, self.tid, max_attempts=2)
        self.send()
        with patch.object(self.d, "start_ready"):
            self.wait(lambda: self.task()["status"] == "queued")
        self.assertEqual(steering.describe(self.conn, self.tid)[0]["state"], "uncertain")
        self.assertEqual(self.task()["resume_session"], "thread-544")
        self.assertEqual(steering.for_launch(self.conn, self.task()), ([], ""))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)

    def test_exact_launch_receipt_allows_locked_quota_wait_before_first_tool(self):
        self.cfg.raw["execution"]["quota_admission"] = True
        (self.tmp / "scenario").write_text("quota")
        self.tid = self.submit("quota fixture")
        steering.steer(self.cfg, self.conn, self.tid, "one launch only", source="cli-steer")
        self.wait(lambda: self.task()["status"] == "waiting_quota")
        self.assertEqual(self.task()["phase"], "extension")
        self.assertEqual(steering.describe(self.conn, self.tid)[0]["state"], "delivered")
        self.assertEqual(steering.for_launch(self.conn, self.task()), ([], ""))

    def test_approved_quota_recovery_drops_unlock_and_original_action(self):
        from echo_daemon import approvals
        self.cfg.raw["execution"]["quota_admission"] = True
        (self.tmp / "scenario").write_text("approved-quota")
        parent = self.submit("request approval")
        db.update(self.conn, parent, status="needs_approval")
        aid = approvals.request(self.cfg, self.conn, db.get(self.conn, parent),
                                {"approval": {"category": "server", "action": "unique fixture instruction"}})
        self.tid = approvals.decide(self.cfg, self.conn, aid, True, source="fixture")
        self.wait(lambda: self.task()["status"] == "waiting_quota")
        (self.tmp / "scenario").write_text("resume")
        self.conn.execute("UPDATE reviewer_quota SET blocked_until=?", (time.time()-1,))
        self.wait(lambda: (self.tmp / "ready").exists())
        self.send()
        self.finish()
        self.assertEqual(self.task()["status"], "done")
        self.assertEqual([json.loads(r["detail"])["unlocked"] for r in db.events_for(self.conn, self.tid)
                          if r["kind"] == "started"], [["server"], []])
        prompt = Path(self.task()["log_path"]).with_suffix(".prompt.md").read_text()
        self.assertNotIn("unique fixture instruction", prompt)
        self.assertIn("All actions are locked again", prompt)

    def test_mismatched_launch_receipt_cannot_authorize_retry(self):
        self.cfg.raw["execution"]["quota_admission"] = True
        (self.tmp / "scenario").write_text("quota-mismatch")
        self.tid = self.submit("quota fixture")
        steering.steer(self.cfg, self.conn, self.tid, "one launch only", source="cli-steer")
        self.assertEqual(self.finish()[0]["state"], "uncertain")
        self.assertIn("may already have run", self.task()["hold"])

    def test_partial_turn_cannot_replay_launch_over_newer_live_correction(self):
        (self.tmp / "scenario").write_text("partial")
        self.tid = self.submit("verify steering")
        db.update(self.conn, self.tid, max_attempts=2)
        steering.steer(self.cfg, self.conn, self.tid, "old instruction", source="cli-steer")
        self.wait(lambda: (self.tmp / "ready").exists())
        self.send("corrected instruction")
        rows = self.finish()
        self.assertEqual([r["state"] for r in rows], ["uncertain", "delivered"])
        self.assertEqual(self.task()["attempts"], 1)
        self.assertIn("may already have run", self.task()["hold"])
        self.assertNotIn("old instruction", steering.for_launch(self.conn, self.task())[1])

    def test_report_before_interrupted_stream_cannot_complete_task(self):
        self.start("partial")
        self.send()
        self.finish()
        self.assertNotEqual(self.task()["status"], "done")

    def test_wrong_thread_settings_rejected_before_prompt(self):
        for mode in ("wrong", "wrong-effort", "wrong-sandbox"):
            with self.subTest(mode=mode):
                (self.tmp / "scenario").write_text(mode)
                self.tid = self.submit("never send")
                self.finish()
                self.assertNotIn("turn/start", [x.get("method") for x in self.requests()])
                self.assertNotEqual(self.task()["status"], "done")

    def test_rerouted_model_aborts_the_turn(self):
        (self.tmp / "scenario").write_text("rerouted")
        self.tid = self.submit("no silent substitution")
        self.finish()
        self.assertIn("rerouted", Path(self.task()["log_path"]).read_text())
        self.assertNotEqual(self.task()["status"], "done")

    def test_claim_lost_before_steer_moves_to_one_followup_across_restart(self):
        self.tid = self.submit("queue")
        log = str(self.tmp / "attempt.jsonl")
        Path(log).write_text('{"type":"echo.codex"}\n')
        db.update(self.conn, self.tid, status="running", log_path=log)
        steering.mark_launched(self.cfg, self.conn, self.task(), [], log, True)
        rid = self.send()
        pump = steering.Pump(self.cfg, self.tid, log, None, "", codex=True)
        self.assertTrue(pump._claim(self.conn, rid))
        steering.recover(self.cfg, self.conn)
        self.assertEqual(steering.describe(self.conn, self.tid)[0]["state"], "pending")
        for _ in range(2):
            steering.finish_codex(self.cfg, self.conn, self.tid, log)
        self.assertEqual(steering.describe(self.conn, self.tid)[0]["state"], "deferred")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 2)

    def test_restart_closes_pipe_but_preserves_written_receipt(self):
        self.start("restart")
        self.send()
        self.wait(lambda: '"confirmed"' in Path(self.task()["log_path"]).read_text())
        steering.recover(self.cfg, self.conn)
        self.d.running[self.tid].proc.stdin.close()
        (self.tmp / "finish").touch()
        self.assertEqual(self.finish()[0]["state"], "delivered")
        self.assertEqual(self.task()["status"], "done")

    def test_owner_cancellation_stops_process_group_and_never_resumes(self):
        self.start("cancel")
        pid = int((self.tmp / "ready").read_text())
        self.assertEqual(os.getpgid(pid), self.task()["pid"])
        self.send()
        db.request_cancel(self.conn, self.tid)
        self.finish()
        self.assertEqual(self.task()["status"], "cancelled")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)

    def test_unsupported_launches_stay_on_exec(self):
        ad = adapters.for_agent(self.cfg, "fake")
        self.tid = self.submit("policy")
        ws = self.cfg.workspace("dev")
        task = dict(self.task())
        self.assertTrue(ad.supports_live(task, ws))
        self.assertFalse(ad.supports_live(dict(task, source="automerge-review"), ws))
        self.assertFalse(ad.supports_live(task, dict(ws, extra_dirs=[self.tmp])))
        with patch.object(adapters, "cli_version", return_value="codex-cli 0.177.3"):
            self.assertFalse(ad.supports_live(task, ws))
            self.assertIn("exec", ad.build(task, ws))
        self.cfg.raw["steering"]["live_codex"] = False
        self.assertFalse(steering.live_supported(self.cfg, "codex", task))
