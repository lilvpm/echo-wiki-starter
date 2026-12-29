"""Daemon behaviour tests against a fake agent CLI (no real model calls).

Run from the repo root:  python3 -m unittest discover -s daemon/tests -v
"""

import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

DAEMON = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DAEMON))

from echo_daemon import config as config_mod, db, mcp_server  # noqa: E402
from echo_daemon.runner import Daemon  # noqa: E402

FAKE = DAEMON / "tests" / "fake_agent.py"
# Each test makes its own state folder. An echo_dev task runs this suite with a
# throwaway ECHO_STATE_DIR (scratch_state), which config.load would apply to every test.
os.environ.pop("ECHO_STATE_DIR", None)


def make_config(tmp: Path):
    ws = tmp / "ws"
    (ws / ".claude/skills/demo").mkdir(parents=True)
    (ws / ".claude/skills/demo/SKILL.md").write_text("---\nname: demo\n---\nDo demo things.\n")
    wiki = tmp / "wiki" / "product"
    wiki.mkdir(parents=True)
    (wiki / "page.md").write_text("# A page\nhello")
    (tmp / "secret.md").write_text("outside the wiki")
    mem = tmp / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text("- [Kit](kit-note.md) — hook\n")
    (mem / "kit-note.md").write_text("---\nname: kit-note\ndescription: Twiggle kit values\n---\nTwiggle saplings heal 2.\n")
    toml = f"""
[daemon]
state_dir = "{tmp / 'state'}"
poll_seconds = 0.1
max_concurrent = 2
default_timeout_seconds = 60
default_max_attempts = 2
keep_awake = false
notify = false
extra_path = []
scrub_env = ["ANTHROPIC_API_KEY"]

[context]
qmd = "{tmp / 'no-qmd'}"
collection = "x"
wiki_dir = "{tmp / 'wiki'}"
top_k = 3

[mcp]
bind = "127.0.0.1"
port = 0

[mcp.voice]
enabled = true
agents = ["fake"]
allowed = ["ws:read_only"]
max_turns = 7
timeout_seconds = 99
max_per_day = 4
consult_agent = "fake"
consult_workspaces = {{ force = "ws" }}
consults_per_day = 8
consult_wait_seconds = 20

[knowledge]
[knowledge.memory_dirs]
force = "{mem}"

[agents.fake]
kind = "claude"
command = "{FAKE}"
models = ["fast", "smart"]
efforts = ["low", "high"]

[profiles.read_only]
description = "read"
claude_allowed = ["Read"]
codex_sandbox = "read-only"

[profiles.reader]
description = "parallel reader"
claude_allowed = ["Read"]
exclusive = false

[profiles.write]
description = "write"
claude_allowed = ["Read", "Edit"]

[workspaces.ws]
path = "{ws}"
lock = "ws"
allowed_profiles = ["read_only", "reader"]
skill_dirs = [".claude/skills"]
read_first = []
extra_dirs = []
rules = "test"

[workspaces.ws2]
path = "{ws}"
lock = "ws2"
allowed_profiles = ["read_only", "write"]
skill_dirs = []
read_first = []
extra_dirs = []
read_dirs = ["{ws}/sources"]
rules = "test"
"""
    path = tmp / "echo.toml"
    path.write_text(toml)
    cfg = config_mod.load(path)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    return cfg


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.d = Daemon(self.cfg)
        self.conn = self.d.conn

    def tearDown(self):
        for r in self.d.running.values():
            try:
                os.killpg(r.pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        self._tmp.cleanup()

    def submit(self, objective, **kw):
        args = dict(objective=objective, agent="fake", workspace="ws", profile="read_only",
                    max_attempts=2, timeout_seconds=30)
        args.update(kw)
        return db.create_task(self.conn, **args)

    def run_until(self, task_id, statuses=db.TERMINAL, daemon=None, limit=60):
        d = daemon or self.d
        end = time.time() + limit
        while time.time() < end:
            d.tick()
            t = db.get(self.conn, task_id)
            if t["status"] in statuses:
                return t
            time.sleep(0.1)
        self.fail(f"task {task_id} stuck in {db.get(self.conn, task_id)['status']}")

    def test_done_records_report_and_session(self):
        tid = self.submit("normal work", skill="demo")
        t = self.run_until(tid)
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["session_id"], "fake-session-1")
        self.assertEqual(t["result_summary"], "fake work complete")
        self.assertEqual(t["result_text"], "Finished.")
        prompt = Path(t["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
        self.assertIn("SKILL.md", prompt)
        self.assertIn("echo-report", prompt)

    def test_timeout_kills_agent(self):
        tid = self.submit("SLEEP 30", timeout_seconds=1)
        t = self.run_until(tid, limit=20)
        self.assertEqual(t["status"], "timed_out")

    def test_crash_retries_with_resume_then_succeeds(self):
        tid = self.submit("CRASHONCE please")
        t = self.run_until(tid)
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["attempts"], 2)
        self.assertEqual(t["resume_session"], "fake-session-1")
        self.assertEqual(t["result_summary"], "resumed ok")

    def test_crash_exhausts_attempts(self):
        tid = self.submit("CRASH always")
        t = self.run_until(tid)
        self.assertEqual(t["status"], "failed")
        self.assertIn("attempts exhausted", t["error"])

    def test_missing_report_needs_owner(self):
        t = self.run_until(self.submit("NOREPORT"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("without an echo-report", t["error"])

    def test_agent_question_is_not_retried(self):
        t = self.run_until(self.submit("ASK"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertEqual(t["attempts"], 1)
        self.assertEqual(json.loads(t["result_json"])["questions"], ["A or B?"])

    def test_restart_readopts_running_agent(self):
        tid = self.submit("SLEEP 2")
        self.run_until(tid, statuses={"running"})
        self.d.running.clear()            # simulate the daemon dying; agent keeps going
        d2 = Daemon(self.cfg)
        d2.recover()
        self.assertIn(tid, d2.running)
        t = self.run_until(tid, daemon=d2)
        self.assertEqual(t["status"], "done")
        kinds = [e["kind"] for e in db.events_for(self.conn, tid)]
        self.assertIn("readopted", kinds)

    def test_restart_after_agent_finished_reads_log(self):
        tid = self.submit("SLEEP 0.5")
        self.run_until(tid, statuses={"running"})
        r = self.d.running.pop(tid)
        r.proc.wait()                     # agent finishes while no daemon is watching
        d2 = Daemon(self.cfg)
        d2.recover()
        self.assertEqual(db.get(self.conn, tid)["status"], "done")

    def test_cancel(self):
        tid = self.submit("SLEEP 30")
        self.run_until(tid, statuses={"running"})
        db.update(self.conn, tid, status="cancel_requested")
        self.assertEqual(self.run_until(tid)["status"], "cancelled")

    def test_dependency_failure_blocks_dependent(self):
        first = self.submit("CRASH always", max_attempts=1)
        second = self.submit("normal", depends_on=first, workspace="ws2")
        self.run_until(first)
        self.assertEqual(self.run_until(second)["status"], "blocked")

    def test_workspace_lock_serialises(self):
        a = self.submit("SLEEP 1")
        b = self.submit("normal")
        self.run_until(a, statuses={"running"})
        self.d.tick()
        self.assertEqual(db.get(self.conn, b)["status"], "queued")
        self.run_until(b)

    def test_non_exclusive_profile_runs_in_parallel(self):
        a = self.submit("SLEEP 2", profile="reader")
        b = self.submit("SLEEP 2", profile="reader")
        self.run_until(a, statuses={"running"})
        self.run_until(b, statuses={"running"})
        self.assertEqual(db.get(self.conn, a)["status"], "running")

    def test_prompt_has_shared_knowledge_and_notes(self):
        db.add_note(self.conn, "Owner wants floor 5 to get its own boss", source="voice")
        t = self.run_until(self.submit("normal"))
        prompt = Path(t["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
        self.assertIn("## Shared knowledge", prompt)
        self.assertIn(str(self.cfg.knowledge_dirs["force"] / "MEMORY.md"), prompt)
        self.assertIn("floor 5 to get its own boss", prompt)

    def test_claude_gets_read_only_rules_for_knowledge(self):
        from echo_daemon import adapters
        t = db.get(self.conn, self.submit("normal"))
        cmd = adapters.for_agent(self.cfg, "fake").build(t, self.cfg.workspace("ws"))
        rule = f"Read(/{self.cfg.knowledge_dirs['force']}/**)"
        self.assertIn(rule, cmd)
        self.assertTrue(rule.startswith("Read(//"))
        denied = cmd[cmd.index("--disallowedTools") + 1:]
        self.assertIn(f"Edit(/{self.cfg.knowledge_dirs['force']}/**)", denied)
        self.assertIn(f"Write(/{self.cfg.knowledge_dirs['force']}/**)", denied)

    def test_read_dirs_are_readable_but_never_writable(self):
        from echo_daemon import adapters
        ws = self.cfg.workspace("ws2")
        src = ws["read_dirs"][0]
        t = db.get(self.conn, db.create_task(self.conn, objective="x", agent="fake", workspace="ws2",
                                             profile="write", max_attempts=1, timeout_seconds=30))
        cmd = adapters.ClaudeAdapter(self.cfg, self.cfg.agent("fake")).build(t, ws)
        allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
        denied = cmd[cmd.index("--disallowedTools") + 1:]
        self.assertIn("Edit", allowed)                       # the profile may edit its workspace...
        self.assertIn(f"Read(/{src}/**)", allowed)
        self.assertIn(f"Edit(/{src}/**)", denied)            # ...but never the read-only sources
        self.assertIn(f"Write(/{src}/**)", denied)
        self.assertNotIn(str(src), [cmd[i + 1] for i, c in enumerate(cmd) if c == "--add-dir"])
        self.cfg.raw["profiles"]["write"]["codex_sandbox"] = "workspace-write"
        codex = adapters.CodexAdapter(self.cfg, self.cfg.agent("fake")).build(t, ws)
        self.assertNotIn(str(src), codex)                    # --add-dir would make it writable

    def test_queued_followup_waits_then_resumes_parent_session(self):
        parent = self.submit("SLEEP 1")
        self.run_until(parent, statuses={"running"})
        f = db.create_followup(self.conn, db.get(self.conn, parent), "next", source="cli")
        self.assertEqual(db.get(self.conn, f)["depends_on"], parent)
        self.d.tick()
        self.assertEqual(db.get(self.conn, f)["status"], "queued")   # waits for the parent
        t = self.run_until(f)
        self.assertEqual((t["status"], t["resume_session"], t["result_summary"]),
                         ("done", "fake-session-1", "resumed ok"))
        prompt = Path(t["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
        self.assertIn("continuing your earlier session", prompt)

    def test_instruction_queue_survives_a_question_and_keeps_order(self):
        parent = self.submit("ASK then SLEEP 0.5")
        f1 = db.create_followup(self.conn, db.get(self.conn, parent), "one", source="cli")
        f2 = db.create_followup(self.conn, db.get(self.conn, f1), "two", source="cli")
        self.assertEqual(self.run_until(parent)["status"], "needs_decision")
        a, b = self.run_until(f1), self.run_until(f2)
        self.assertEqual((a["status"], b["status"]), ("done", "done"))
        self.assertLessEqual(a["finished_at"], b["started_at"])

    def test_model_and_effort_reach_cli_and_carry_over(self):
        from echo_daemon import adapters
        tid = self.submit("normal", model="smart", effort="high")
        t = self.run_until(tid)
        cmd = adapters.for_agent(self.cfg, "fake").build(t, self.cfg.workspace("ws"))
        self.assertEqual(cmd[cmd.index("--model") + 1], "smart")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        f = db.get(self.conn, db.create_followup(self.conn, t, "more", source="cli"))
        self.assertEqual((f["model"], f["effort"]), ("smart", "high"))
        with self.assertRaises(ValueError):
            self.cfg.validate_model("fake", "opus five point five", None)
        with self.assertRaises(ValueError):
            self.cfg.validate_model("fake", None, "maximum")

    def test_profile_not_allowed_in_workspace(self):
        with self.assertRaises(ValueError):
            self.cfg.validate_task("fake", "ws", "write")

    def test_api_keys_scrubbed(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-test"
        try:
            self.assertNotIn("ANTHROPIC_API_KEY", self.cfg.child_env())
        finally:
            del os.environ["ANTHROPIC_API_KEY"]


BUDGETS = {
    "default": "small", "hard_max_turns": 100, "hard_max_minutes": 10, "reserve_turns": 3,
    "recovery_minutes": 0.5, "max_extensions": 2, "checkpoint_at": 0.7, "loop_action": "observe",
    "classes": {
        "small": {"turns": 10, "max_turns": 30, "max_minutes": 2},
        "capped": {"turns": 10, "max_turns": 16, "max_minutes": 2},
        "tight": {"turns": 10, "max_turns": 13, "max_minutes": 2},
        "narrow": {"turns": 40, "max_turns": 80, "max_minutes": 5},
    }}


class BudgetTests(unittest.TestCase):
    """Task budgets (budget.py): size apart from permissions, bounded progress-based
    extensions, one tool-free report recovery, and turns/time charged to one ledger."""

    def setUp(self):
        from echo_daemon import adapters, budget
        self.adapters, self.budget = adapters, budget
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.cfg.raw["budgets"] = json.loads(json.dumps(BUDGETS))
        self.cfg.raw["profiles"]["read_only"]["budget"] = "small"
        os.environ["FAKE_MEMO"] = str(self.tmp / "memo.json")
        self.d = Daemon(self.cfg)
        self.conn = self.d.conn

    def tearDown(self):
        for r in self.d.running.values():
            try:
                os.killpg(r.pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        os.environ.pop("FAKE_MEMO", None)
        self._tmp.cleanup()

    def submit(self, objective, budget=None, profile="read_only", timeout=None, **kw):
        sized = self.budget.resolve(self.cfg, profile, budget, timeout=timeout)
        args = dict(objective=objective, agent="fake", workspace="ws", profile=profile, max_attempts=2,
                    **sized)
        args.update(kw)
        return db.create_task(self.conn, **args)

    def run_until(self, tid, limit=60):
        end = time.time() + limit
        while time.time() < end:
            self.d.tick()
            t = db.get(self.conn, tid)
            if t["status"] in db.TERMINAL:
                return t
            time.sleep(0.05)
        self.fail(f"task {tid} stuck in {db.get(self.conn, tid)['status']}")

    def launches(self, tid):
        """Each launch's --max-turns, whether it resumed, and its disallowed tools."""
        out = []
        for e in db.events_for(self.conn, tid):
            if e["kind"] == "started":
                cmd = json.loads(e["detail"])["cmd"]
                out.append({"turns": int(cmd[cmd.index("--max-turns") + 1]), "resumed": "--resume" in cmd,
                            "denied": cmd[cmd.index("--disallowedTools") + 1:] if "--disallowedTools" in cmd else []})
        return out

    def kinds(self, tid):
        return [e["kind"] for e in db.events_for(self.conn, tid)]

    def event(self, tid, kind):
        return next(json.loads(e["detail"]) for e in db.events_for(self.conn, tid) if e["kind"] == kind)

    # ---- sizing --------------------------------------------------------
    def test_resolve_sizes_from_class_profile_and_overrides_within_hard_limits(self):
        r = self.budget.resolve
        self.assertEqual(r(self.cfg, "read_only"),
                         {"budget": "small", "max_turns": 10, "total_turns": 30, "timeout_seconds": 120})
        self.assertEqual(r(self.cfg, "read_only", "narrow")["max_turns"], 40)
        self.assertEqual(r(self.cfg, "reader")["budget"], "small")         # [budgets].default
        big = r(self.cfg, "read_only", "small", turns=500, timeout=99999)  # explicit, clamped
        self.assertEqual((big["max_turns"], big["total_turns"], big["timeout_seconds"]), (97, 100, 600))
        with self.assertRaisesRegex(ValueError, "unknown budget"):
            r(self.cfg, "read_only", "huge")
        del self.cfg.raw["budgets"]
        self.assertEqual(r(self.cfg, "read_only", "narrow"), {})          # no [budgets]: old limits

    def test_budget_never_changes_permissions(self):
        """Only --max-turns differs between classes; a recovery only adds deny rules."""
        ws = self.cfg.workspace("ws")
        build = lambda **kw: self.adapters.for_agent(self.cfg, "fake").build(
            dict({"profile": "read_only", "agent": "fake", "model": None, "effort": None,
                  "resume_session": None, "phase": None}, **kw), ws)
        small, narrow = build(max_turns=10), build(max_turns=40)
        strip = lambda c: [x for i, x in enumerate(c) if c[i - 1] != "--max-turns" and x != "--max-turns"]
        self.assertEqual(strip(small), strip(narrow))
        rec = build(max_turns=3, phase="recovery")
        allowed = lambda c: c[c.index("--allowedTools") + 1:c.index("--disallowedTools")]
        self.assertEqual(allowed(rec), allowed(small))
        denied = lambda c: c[c.index("--disallowedTools") + 1:]
        self.assertEqual(denied(rec), denied(small) + self.budget.RECOVERY_DENY)

    def test_config_check_catches_bad_budgets(self):
        self.assertEqual(self.budget.check(self.cfg), [])
        b = self.cfg.raw["budgets"]
        b["classes"]["bad"] = {"turns": 29, "max_turns": 30, "max_minutes": 0.1}
        b["classes"]["huge"] = {"turns": 10, "max_turns": 500, "max_minutes": 5}
        self.cfg.raw["profiles"]["read_only"]["budget"] = "nope"
        b["loop_action"] = "kill"
        problems = " | ".join(self.cfg.check())
        for expect in ("bad: turns + reserve_turns must fit", "bad: max_minutes should be at least twice",
                       "huge exceeds the hard limits", "profiles.read_only.budget names unknown",
                       "loop_action must be observe or stop"):
            self.assertIn(expect, problems)

    def test_tracker_signals_are_conservative(self):
        def run(turns):
            tr = self.budget.Tracker()
            for i, calls in enumerate(turns):
                for k, (name, inp, out, err) in enumerate(calls):
                    cid = f"t{i}-{k}"
                    tr.feed({"type": "assistant", "message": {"id": f"m{i}", "content": [
                        {"type": "tool_use", "id": cid, "name": name, "input": inp}]}})
                    tr.feed({"type": "user", "message": {"content": [
                        {"type": "tool_result", "tool_use_id": cid, "content": out, "is_error": err}]}})
            return tr
        ok = "The file /a.py has been updated successfully."
        edits = run([[("Edit", {"file_path": "/a.py", "old_string": f"x{i}", "new_string": f"y{i}"}, ok, False)]
                     for i in range(15)])
        self.assertEqual((edits.signals(), edits.progressing()), ([], True))   # same reply, new work
        rereads = run([[("Read", {"file_path": "/a.py"}, "same", False)] for _ in range(12)])
        self.assertIn("repeated the same Read call with the same result", " ".join(rereads.signals()))
        self.assertIn("turns in a row without a new result", " ".join(rereads.signals()))
        self.assertFalse(rereads.progressing())
        spread = run([[("Bash", {"command": "git status"}, "clean", False)] if i % 6 == 0
                      else [("Read", {"file_path": f"/f{i}"}, f"c{i}", False)] for i in range(30)])
        self.assertEqual(spread.signals(), [])                                 # a status check now and then
        errors = run([[("Bash", {"command": f"x{i}"}, "boom", True)] for i in range(5)])
        self.assertIn("5 tool errors in a row", errors.signals())
        denial = "Permission to use Bash has been denied because Claude Code is running in don't ask mode."
        tried = [[("Read", {"file_path": f"/f{i}"}, f"c{i}", False)] for i in range(3)]
        tried += [[("Bash", {"command": "ls a"}, denial, True)], [("Bash", {"command": "ls b"}, denial, True)]]
        self.assertIn("kept running into a permission denial", run(tried).signals())
        moved_on = run(tried + [[("Grep", {"pattern": "z"}, "found z", False)]])
        self.assertEqual(moved_on.signals(), [])                               # like #118: resolved
        self.assertEqual(moved_on.denials, 2)

    # ---- the #118 case ---------------------------------------------------
    def test_productive_research_like_118_is_extended_and_finishes(self):
        tid = self.submit("BUDGETSCENARIO RESEARCH118 audit the release", budget="narrow")
        t = self.run_until(tid)
        self.assertEqual((t["status"], t["result_summary"]), ("done", "finished after extension allowance=20"))
        self.assertEqual([(l["turns"], l["resumed"]) for l in self.launches(tid)], [(40, False), (20, True)])
        self.assertEqual((t["extensions"], t["turns_used"], t["attempts"]), (1, 42, 1))
        ext = self.event(tid, "budget_extension")
        self.assertEqual((ext["turns"], ext["used"], ext["total"]), (20, 40, 80))
        self.assertEqual(t["cost_usd"], 1.25)       # resumed cost is cumulative: only the increase counts
        # The first run's log reads as #118 did: 40 responses holding 63 calls, batching helped,
        # three permission denials that it moved past, and still finding new material at the end.
        first = self.budget.Tracker.from_log(self.cfg.logs_dir / f"task-{tid}-attempt-1.jsonl")
        self.assertEqual((first.turns, first.tool_calls, first.denials, first.errors), (40, 63, 3, 1))
        self.assertEqual(first.snapshot()["batched_turns"], 16)
        self.assertEqual(first.signals(), [])
        self.assertTrue(first.progressing())
        prompt = (self.cfg.logs_dir / f"task-{tid}-attempt-1.prompt.md").read_text()
        self.assertIn("## Budget (narrow)", prompt)
        self.assertIn("up to 40 turns", prompt)
        self.assertIn("batch independent reads", prompt)
        self.assertIn("Around turn 28", prompt)
        cont = (self.cfg.logs_dir / f"task-{tid}-attempt-1-ext1.prompt.md").read_text()
        self.assertIn("Echo extended your budget: 20 more turns (extension 1 of 2)", cont)
        self.assertIn("checkpoint", cont)
        self.assertIn("40 of 80 turns", cont)

    def test_loop_is_not_extended_and_reports_without_tools(self):
        tid = self.submit("BUDGETSCENARIO LOOPING")
        t = self.run_until(tid)
        self.assertEqual(t["status"], "failed")                    # the agent's own recovered verdict
        self.assertEqual(t["result_summary"], "recovered report tools_off=True allowance=3")
        launches = self.launches(tid)
        self.assertEqual([(l["turns"], l["resumed"]) for l in launches], [(10, False), (3, True)])
        self.assertTrue(set(self.budget.RECOVERY_DENY) <= set(launches[1]["denied"]))
        rec = self.event(tid, "report_recovery")
        self.assertEqual(rec["why"], "ran out of turns")
        self.assertIn("repeated the same Grep call with the same result", rec["extension_refused"])
        self.assertEqual((t["extensions"], t["turns_used"]), (0, 11))
        self.assertNotIn("budget_extension", self.kinds(tid))

    def test_loop_stop_ends_the_run_early_when_configured(self):
        self.cfg.raw["budgets"]["loop_action"] = "stop"
        tid = self.submit("BUDGETSCENARIO LOOPING LOOPHANG")
        t = self.run_until(tid, limit=30)
        self.assertEqual(t["result_summary"], "recovered report tools_off=True allowance=3")
        self.assertTrue(next(e["detail"] for e in db.events_for(self.conn, tid)
                             if e["kind"] == "kill").startswith("no progress: repeated"))
        self.assertIn("was stopped by Echo", self.event(tid, "report_recovery")["why"])

    # ---- exhaustion ------------------------------------------------------
    def test_extensions_stop_at_max_extensions_then_recovery(self):
        tid = self.submit("BUDGETSCENARIO ALWAYSEXHAUST")
        t = self.run_until(tid)
        self.assertEqual([(l["turns"], l["resumed"]) for l in self.launches(tid)],
                         [(10, False), (5, True), (5, True), (3, True)])
        self.assertEqual((t["extensions"], t["turns_used"], t["status"]), (2, 21, "failed"))
        self.assertIn("already had 2 extension(s)", self.event(tid, "report_recovery")["extension_refused"])
        self.assertLessEqual(t["turns_used"], t["total_turns"])

    def test_extensions_stop_at_the_total_and_keep_the_reserve(self):
        tid = self.submit("BUDGETSCENARIO ALWAYSEXHAUST", budget="capped")   # 10 first, 16 in total
        t = self.run_until(tid)
        self.assertEqual([l["turns"] for l in self.launches(tid)], [10, 3, 3])
        self.assertEqual((t["extensions"], t["turns_used"]), (1, 14))
        self.assertIn("only 0 turns left", self.event(tid, "report_recovery")["extension_refused"])
        self.assertLessEqual(t["turns_used"], t["total_turns"])

    def test_recovery_without_a_report_or_out_of_turns(self):
        t = self.run_until(self.submit("BUDGETSCENARIO LOOPING RECOVERNOREPORT"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("without a report", t["result_summary"])
        t = self.run_until(self.submit("BUDGETSCENARIO LOOPING RECOVERMAX"))
        self.assertEqual(t["status"], "failed")
        self.assertIn("during report recovery", t["error"])
        self.assertEqual(len(self.launches(t["id"])), 2)            # one recovery, never a second

    def test_running_out_of_time_gets_a_report_recovery(self):
        tid = self.submit("BUDGETSCENARIO SLEEP 30", timeout=6)     # 3 s to work, 3 s to report
        t = self.run_until(tid, limit=40)
        self.assertEqual(t["result_summary"], "recovered report tools_off=True allowance=3")
        self.assertEqual(self.event(tid, "report_recovery")["why"], "ran out of time")
        self.assertGreaterEqual(t["active_seconds"], 2.5)
        self.assertLess(t["active_seconds"], t["timeout_seconds"])

    def test_removing_budgets_turns_them_off_for_queued_and_resumable_tasks(self):
        os.environ.pop("FAKE_MEMO")              # only plain resumes below; the first run needs none
        exhaust = self.submit("BUDGETSCENARIO ALWAYSEXHAUST")
        ext = self.submit("normal work")         # queued for an extension when budgets went away
        db.update(self.conn, ext, phase="extension", next_turns=5, extensions=1, turns_used=10,
                  resume_session="fake-session-1", continuation="Echo extended your budget: 5 more turns")
        rec = self.submit("normal work")         # queued for a report recovery
        db.update(self.conn, rec, phase="recovery", next_turns=3, turns_used=10,
                  resume_session="fake-session-1", continuation="Echo report recovery: tools are off")
        spent = self.submit("CRASH always")      # its budget is spent
        db.update(self.conn, spent, turns_used=30)
        del self.cfg.raw["budgets"]

        t = self.run_until(exhaust)              # old limits: out of turns = failed, nothing more
        self.assertEqual((t["status"], t["error"]), ("failed", "hit limit: error_max_turns"))
        self.assertEqual([(l["turns"], l["resumed"]) for l in self.launches(exhaust)], [(10, False)])
        self.assertFalse({"budget_extension", "report_recovery"} & set(self.kinds(exhaust)))
        self.assertNotIn("budget", json.loads(next(e["detail"] for e in db.events_for(self.conn, exhaust)
                                                   if e["kind"] == "started")))

        for tid in (ext, rec):
            t = self.run_until(tid)
            (launch,) = self.launches(tid)
            self.assertEqual((t["status"], launch["turns"], launch["resumed"]), ("done", 10, True))
            self.assertFalse(set(self.budget.RECOVERY_DENY) & set(launch["denied"]))   # tools stay on
            prompt = Path(t["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
            self.assertNotIn("Echo extended", prompt)
            self.assertNotIn("Echo report recovery", prompt)
            self.assertNotIn("## Budget", prompt)
            self.assertNotIn("This run: up to", prompt)

        t = self.run_until(spent)                # old retry rules, not "budget spent"
        self.assertEqual(len(self.launches(spent)), 2)
        self.assertIn("attempts exhausted", t["error"])

    def test_voice_reply_to_a_budgeted_workstream_after_budgets_are_removed(self):
        tools = mcp_server.Tools(self.cfg)
        parent = json.loads(tools.start_echo_task("look", workspace="ws", agent="fake", budget="narrow"))["queued"]
        db.update(self.conn, parent, status="needs_decision", session_id="s-1")
        saved = self.cfg.raw.pop("budgets")
        out = json.loads(tools.reply_to_echo_task(parent, "carry on"))      # no budget argument
        f = db.get(self.conn, out["queued"])
        self.assertEqual((f["budget"], f["max_turns"], f["timeout_seconds"], f["resume_session"]),
                         (None, 7, 99, "s-1"))                              # the [mcp.voice] limits
        db.update(self.conn, f["id"], status="cancelled")
        with self.assertRaisesRegex(ValueError, "budgets aren't configured"):  # explicit: still refused
            tools.reply_to_echo_task(parent, "more", budget="deep")
        # With budgets back but the workstream's class gone, the profile's default applies.
        self.cfg.raw["budgets"] = saved
        db.update(self.conn, parent, budget="retired")
        f = db.get(self.conn, json.loads(tools.reply_to_echo_task(parent, "again"))["queued"])
        self.assertEqual((f["budget"], f["max_turns"]), ("small", 10))

    def test_short_explicit_timeouts_still_leave_working_time(self):
        """recovery_minutes is 30 s here: a --timeout below or equal to it keeps half for work."""
        for timeout, window in ((20, 10), (30, 15), (60, 30), (120, 90)):
            with self.subTest(timeout=timeout):
                t = self.run_until(self.submit("normal work", timeout=timeout))
                self.assertEqual(t["status"], "done")
                started = next(json.loads(e["detail"]) for e in db.events_for(self.conn, t["id"])
                               if e["kind"] == "started")
                self.assertEqual(started["budget"]["window"], window)
        real = config_mod.load(DAEMON / "config" / "echo.toml")      # 5-minute reserve
        for timeout, window in ((60, 30), (300, 150), (600, 300)):
            row = dict(self.budget.resolve(real, "read_only", timeout=timeout), turns_used=0,
                       active_seconds=0, phase=None, next_turns=None)
            self.assertEqual(self.budget.launch_limits(real, row)[1], window)

    def test_turns_fall_back_to_num_turns_and_an_unproductive_run_still_reports(self):
        tid = self.submit("MAXTURNS")   # older fake output: num_turns only, no assistant events
        t = self.run_until(tid)
        self.assertEqual((t["status"], t["result_summary"]), ("done", "resumed ok"))
        self.assertEqual(t["turns_used"], 10)                     # 9 + the recovery's 1
        self.assertIn("no new results in its last 9 turns", self.event(tid, "report_recovery")["extension_refused"])

    def test_recovery_is_capped_by_what_the_totals_have_left(self):
        row = lambda **kw: dict({"phase": "recovery", "total_turns": 30, "turns_used": 10, "timeout_seconds": 120,
                                 "active_seconds": 0, "next_turns": 3, "max_turns": 10}, **kw)
        ll = lambda **kw: self.budget.launch_limits(self.cfg, row(**kw))
        self.assertEqual(ll(), (3, 30))                              # the full reserve
        self.assertEqual(ll(turns_used=29, active_seconds=105), (1, 15))
        self.assertIsNone(ll(turns_used=30))                         # no turns left
        self.assertIsNone(ll(active_seconds=115))                    # under 10 s left: can't answer
        self.assertIsNone(ll(active_seconds=130))

    def recovering(self, **ledger):
        """A task whose next launch is a report recovery whose agent spends its turns and dies."""
        tid = self.submit("x", max_attempts=3)
        db.update(self.conn, tid, phase="recovery", resume_session="fake-session-1", next_turns=3,
                  continuation="Echo report recovery: test. BUDGETSCENARIO RECOVERDIE", **ledger)
        return tid

    def test_crashed_recovery_retries_only_within_the_totals(self):
        tid = self.recovering(turns_used=25, active_seconds=100)    # 5 turns and 20 s left
        t = self.run_until(tid)
        self.assertEqual([l["turns"] for l in self.launches(tid)], [3, 2])   # the retry gets what is left
        windows = [json.loads(e["detail"])["budget"]["window"] for e in db.events_for(self.conn, tid)
                   if e["kind"] == "started"]
        self.assertTrue(all(w <= 20 for w in windows), windows)      # never a fresh 30 s reserve
        self.assertEqual((t["status"], t["turns_used"], t["total_turns"]), ("failed", 30, 30))
        self.assertIn("budget spent", t["error"])                    # third attempt refused, not run
        self.assertLessEqual(t["active_seconds"], t["timeout_seconds"])

    def test_recovery_with_its_time_spent_never_runs(self):
        tid = self.recovering(turns_used=10, active_seconds=115)    # 5 s left
        t = self.run_until(tid)
        self.assertEqual((t["status"], t["attempts"], self.launches(tid)), ("failed", 0, []))
        self.assertIn("budget was spent", t["error"])

    # ---- accounting ------------------------------------------------------
    def test_retries_are_charged_to_the_same_ledger(self):
        tid = self.submit("normal work")
        db.update(self.conn, tid, turns_used=25, active_seconds=5)
        t = self.run_until(tid)
        self.assertEqual(self.launches(tid)[0]["turns"], 2)          # 30 total - 25 used - 3 reserve
        self.assertEqual(t["turns_used"], 26)                        # fallback: the provider's num_turns
        self.assertGreater(t["active_seconds"], 5)
        spent = self.submit("normal work")
        db.update(self.conn, spent, turns_used=28)
        t = self.run_until(spent)
        self.assertEqual((t["status"], t["attempts"]), ("failed", 0))
        self.assertIn("budget was spent", t["error"])

    def test_crash_that_spends_the_budget_recovers_a_report_instead_of_retrying(self):
        tid = self.submit("BUDGETSCENARIO DIEAFTER", budget="tight")    # 10 first, 13 in total
        t = self.run_until(tid)
        self.assertEqual([(l["turns"], l["resumed"]) for l in self.launches(tid)], [(10, False), (3, True)])
        self.assertEqual((t["turns_used"], t["result_summary"]),
                         (11, "recovered report tools_off=True allowance=3"))
        self.assertIn("with its budget spent", (self.cfg.logs_dir / f"task-{tid}-attempt-1-recovery.prompt.md").read_text())

    def test_owner_followup_gets_a_fresh_budget(self):
        tid = self.submit("BUDGETSCENARIO RESEARCH118", budget="narrow")
        parent = self.run_until(tid)
        fid = db.create_followup(self.conn, parent, "now the second half", source="cli-answer")
        f = db.get(self.conn, fid)
        self.assertEqual((f["budget"], f["max_turns"], f["total_turns"], f["turns_used"], f["extensions"]),
                         ("narrow", 40, 80, 0, 0))

    def test_live_activity_is_visible_while_running(self):
        tid = self.submit("BUDGETSCENARIO RESEARCH118 LOOPHANG", budget="narrow")
        end = time.time() + 20
        while time.time() < end:
            self.d.tick()
            t = db.get(self.conn, tid)
            prog = json.loads(t["progress"] or "{}")
            if prog.get("turns") == 40:
                break
            time.sleep(0.1)
        self.assertEqual((prog["phase"], prog["allowance"], prog["tool_calls"]), ("run", 40, 63))
        self.assertTrue(prog["last_tool"].startswith("Read /src/report_39_"))
        d = self.budget.describe(t)
        self.assertEqual((d["turns_used"], d["turns_total"], d["last_run"]["turns"]), (40, 80, 40))
        self.assertIn("turn 40/40", self.budget.one_line(t))
        tools = mcp_server.Tools(self.cfg)
        self.assertEqual(json.loads(tools.echo_task(tid))["budget"]["last_run"]["tool_calls"], 63)
        brief = json.loads(tools.echo_briefing())["in_progress"]
        self.assertIn("turn 40/40", next(b for b in brief if b["task"] == tid)["activity"])
        db.request_cancel(self.conn, tid)
        self.assertEqual(self.run_until(tid)["status"], "cancelled")

    def test_restart_readopts_with_the_launch_deadline(self):
        tid = self.submit("BUDGETSCENARIO SLEEP 30", timeout=6)
        end = time.time() + 10
        while db.get(self.conn, tid)["status"] != "running" and time.time() < end:
            self.d.tick(); time.sleep(0.05)
        t = db.get(self.conn, tid)
        self.d.running.clear()
        d2 = Daemon(self.cfg)
        d2.recover()
        self.assertAlmostEqual(d2.running[tid].deadline, t["deadline"], places=3)
        self.assertAlmostEqual(t["deadline"] - t["started_at"], 3, places=1)   # 6 s, half kept to report
        self.d = d2
        self.run_until(tid, limit=40)

    # ---- voice and CLI ---------------------------------------------------
    def test_voice_and_cli_pick_budgets(self):
        tools = mcp_server.Tools(self.cfg)
        out = json.loads(tools.start_echo_task("look", workspace="ws", agent="fake", budget="narrow"))
        t = db.get(self.conn, out["queued"])
        self.assertEqual((t["budget"], t["max_turns"], t["total_turns"], t["timeout_seconds"]),
                         ("narrow", 40, 80, 300))
        self.assertIn("extendable to 80 turns", out["budget"])
        db.update(self.conn, t["id"], status="needs_decision", session_id="s-1")
        f = db.get(self.conn, json.loads(tools.reply_to_echo_task(t["id"], "more"))["queued"])
        self.assertEqual((f["budget"], f["max_turns"]), ("narrow", 40))    # same class, fresh ledger
        with self.assertRaises(ValueError):
            tools.start_echo_task("x", workspace="ws", agent="fake", budget="enormous")
        from echo_daemon import cli
        cfg_path = self.tmp / "echo.toml"
        cfg_path.write_text(cfg_path.read_text() + "\n[budgets]\ndefault = \"small\"\n"
                            "[budgets.classes.small]\nturns = 10\nmax_turns = 30\nmax_minutes = 2\n")
        os.environ.pop("ECHO_STATE_DIR", None)
        cli.main(["--config", str(cfg_path), "submit", "x", "-w", "ws", "--agent", "fake", "--max-turns", "12"])
        last = self.conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((last["budget"], last["max_turns"], last["total_turns"]), ("small", 12, 30))


class WorktreeTests(unittest.TestCase):
    def test_task_runs_in_own_worktree_and_cleans_up(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg = make_config(tmp)
            origin, ws = tmp / "origin.git", tmp / "ws"
            run = lambda *a, cwd=ws: subprocess.run(a, cwd=cwd, check=True, capture_output=True)
            run("git", "init", "-q", "--bare", str(origin), cwd=tmp)
            run("git", "init", "-q", "-b", "main")
            run("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
            run("git", "remote", "add", "origin", str(origin))
            run("git", "push", "-q", "origin", "main")
            cfg.raw["workspaces"]["ws"].update(git_worktree=True, base_ref="origin/main")
            d = Daemon(cfg)
            tid = db.create_task(d.conn, objective="normal", agent="fake", workspace="ws",
                                 profile="read_only", max_attempts=1, timeout_seconds=30)
            end = time.time() + 60
            while db.get(d.conn, tid)["status"] not in db.TERMINAL and time.time() < end:
                d.tick(); time.sleep(0.1)
            t = db.get(d.conn, tid)
            self.assertEqual(t["status"], "done")
            self.assertIn("worktrees/task-", t["workdir"])
            prompt = Path(t["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
            self.assertIn("fresh git worktree", prompt)
            self.assertFalse(Path(t["workdir"]).exists(), "clean worktree of a done task is removed")

            # A follow-up resumes in the same worktree path, recreated on the parent's branch.
            run("git", "branch", "feature/x", "origin/main")
            db.update(d.conn, tid, branch="feature/x")
            fid = db.create_task(d.conn, objective="normal", agent="fake", workspace="ws",
                                 profile="read_only", max_attempts=1, timeout_seconds=30,
                                 parent_id=tid, resume_session="fake-session-1")
            end = time.time() + 60
            while db.get(d.conn, fid)["status"] not in db.TERMINAL and time.time() < end:
                d.tick(); time.sleep(0.1)
            f = db.get(d.conn, fid)
            self.assertEqual(f["status"], "done")
            self.assertEqual(f["workdir"], t["workdir"])
            self.assertEqual(f["branch"], "feature/x")


class AutoMergeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.state = self.tmp / "gh.json"
        os.environ["FAKE_GH_STATE"] = str(self.state)
        from unittest.mock import patch
        owner = patch.dict(os.environ)          # these tests act as the owner, also when an Echo task runs them
        owner.start()
        self.addCleanup(owner.stop)
        os.environ.pop("ECHO_TASK_ID", None)
        self.cfg.raw["automerge"] = {
            "enabled": True, "gh": str(DAEMON / "tests" / "fake_gh.py"), "workspace": "ws",
            "author_profiles": ["reader"], "eligible_paths": ["wiki/"], "eligible_new_paths": ["raw/"],
            "reviewer_for": {"fake": "fake"}, "review_profile": "read_only", "review_skill": "demo",
            "max_rounds": 2, "poll_seconds": 0}
        self.d = Daemon(self.cfg)
        self.conn = self.d.conn
        self.fetched = []
        self.d.automerge.fetch = lambda info: self.fetched.append(info["headRefOid"])
        self.d.automerge.changed_files = lambda info: [
            (s, p) for p, s in json.loads(self.state.read_text())["changes"]]

    def tearDown(self):
        os.environ.pop("FAKE_GH_STATE", None)
        self._tmp.cleanup()

    def pr(self, title="Wiki tidy", files=("wiki/a.md",), checks=("SUCCESS",), fork=False, author=True):
        kinds = lambda f: f if isinstance(f, tuple) else (f, "M")
        self.state.write_text(json.dumps({"changes": [kinds(f) for f in files], "prs": {"7": {
            "number": 7, "title": title, "state": "OPEN", "headRefName": "feat/x",
            "headRefOid": "abc123", "baseRefName": "main", "baseRefOid": "base99",
            "isCrossRepository": fork, "mergeable": "MERGEABLE", "url": "u",
            "files": [{"path": kinds(f)[1]} for f in files],
            "statusCheckRollup": [{"__typename": "CheckRun", "name": "review", "status": "COMPLETED",
                                   "conclusion": c} for c in checks]}}}))
        if not author:
            return None
        author = db.create_task(self.conn, objective="write wiki", agent="fake", workspace="ws",
                                profile="reader", max_attempts=1, timeout_seconds=30)
        end = time.time() + 30
        while db.get(self.conn, author)["status"] not in db.TERMINAL and time.time() < end:
            self.d.tick(); time.sleep(0.1)
        db.update(self.conn, author, branch="feat/x")
        return author

    def run_merge(self, owner_approved=False, limit=60, author_agent=None):
        mid = self.d.automerge.request(7, owner_approved=owner_approved, author_agent=author_agent)
        end = time.time() + limit
        while time.time() < end:
            self.d.tick()
            m = self.conn.execute("SELECT * FROM merges WHERE id=?", (mid,)).fetchone()
            if m["state"] in ("merged", "needs_owner", "abandoned"):
                return m
            time.sleep(0.1)
        self.fail(f"merge stuck in {m['state']}")

    def test_approved_pr_is_merged_at_the_reviewed_commit(self):
        self.pr()
        m = self.run_merge()
        self.assertEqual((m["state"], m["round"]), ("merged", 1))
        self.assertEqual(json.loads(self.state.read_text())["merged"], [7])
        review = db.get(self.conn, m["review_task"])
        self.assertEqual((review["source"], review["profile"], review["skill"]),
                         ("automerge-review", "read_only", "demo"))
        self.assertIn("git diff base99...abc123", review["objective"])
        self.assertIn("git show abc123:<path>", review["objective"])
        self.assertEqual(self.fetched, ["abc123", "abc123"])   # for the review, and rechecked before merging
        self.assertTrue(any("Auto-merged PR #7" in n["text"] for n in db.recent_notes(self.conn)))

    def test_changes_requested_go_back_to_the_author_then_merge(self):
        author = self.pr(title="REJECTONCE tidy")
        m = self.run_merge()
        self.assertEqual((m["state"], m["round"]), ("merged", 2))
        fix = db.get(self.conn, m["fix_task"])
        self.assertEqual((fix["source"], fix["parent_id"], fix["resume_session"]),
                         ("automerge-fix", author, "fake-session-1"))
        self.assertIn("page X contradicts the source", fix["objective"])

    def test_never_approved_goes_to_owner(self):
        self.pr(title="REJECTALWAYS")
        m = self.run_merge()
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("2 review rounds", m["detail"])
        self.assertNotIn("merged", json.loads(self.state.read_text()))

    def test_files_outside_wiki_need_owner_unless_approved(self):
        self.pr(files=("wiki/a.md", "daemon/x.py"))
        m = self.run_merge()
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("daemon/x.py", m["detail"])
        self.assertIsNone(m["review_task"])
        self.assertEqual(self.run_merge(owner_approved=True)["state"], "merged")

    def test_author_pr_from_another_workspace_on_the_repo_waits_for_owner(self):
        # echo_dev tasks run in echo_infra (same repo, not the pipeline's workspace); their
        # PRs change daemon/, so they stop for the owner before any review.
        r = self.cfg.raw
        r["profiles"]["coder"] = {"description": "code", "claude_allowed": ["Read"]}
        r["automerge"]["author_profiles"] = ["reader", "coder"]
        r["workspaces"]["infra"] = dict(r["workspaces"]["ws"], lock="infra", allowed_profiles=["coder"])
        r["workspaces"]["other"] = dict(r["workspaces"]["ws"], path=str(self.tmp), lock="other",
                                        allowed_profiles=["coder"])
        self.pr(files=("daemon/echo_daemon/runner.py",), author=False)
        for ws in ("other", "infra"):
            tid = db.create_task(self.conn, objective="x", agent="fake", workspace=ws, profile="coder",
                                 max_attempts=1, timeout_seconds=30)
            db.update(self.conn, tid, branch="feat/x")
            self.d.automerge.on_task_closed(db.get(self.conn, tid), "done")
            m = self.conn.execute("SELECT * FROM merges WHERE pr=7").fetchone()
            if ws == "other":
                self.assertIsNone(m, "a task on another repo never enters the pipeline")
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("daemon/echo_daemon/runner.py", m["detail"])
        self.assertIsNone(m["review_task"])

    def test_merge_subject_fits_claude_md(self):
        from echo_daemon.automerge import merge_subject
        self.pr(title="Wiki: " + "a very long title " * 6 + "(needs owner OK at the Mac)")
        m = self.run_merge()
        self.assertEqual(m["state"], "merged")
        (subject,) = json.loads(self.state.read_text())["subjects"]
        self.assertLessEqual(len(subject), 72)
        self.assertTrue(subject.endswith(" (#7)"))
        self.assertNotIn("needs owner OK", subject)
        self.assertEqual(merge_subject("Add echo_dev (needs owner OK)", 69), "Add echo_dev (#69)")

    def test_failing_check_blocks_merge(self):
        self.pr(checks=("SUCCESS", "FAILURE"))
        m = self.run_merge()
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("checks failed", m["detail"])


    def test_raw_sources_may_be_added_but_not_changed(self):
        self.pr(files=("wiki/a.md", ("raw/new.md", "A")))
        self.assertEqual(self.run_merge()["state"], "merged")
        for status, kind in (("M", "modified"), ("D", "deleted")):
            self.pr(files=("wiki/a.md", ("raw/old.md", status)))
            m = self.run_merge()
            self.assertEqual(m["state"], "needs_owner", kind)
            self.assertIn(f"raw/old.md ({kind})", m["detail"])

    def test_renames_into_the_wiki_check_where_the_file_came_from(self):
        for source in ("raw/spec.md", "daemon/x.py"):     # git diff --no-renames: D old + A new
            self.pr(files=((source, "D"), ("wiki/moved.md", "A")))
            m = self.run_merge()
            self.assertEqual(m["state"], "needs_owner", source)
            self.assertIn(source, m["detail"])

    def test_changed_files_reads_the_pinned_commits_with_renames_split(self):
        import subprocess
        repo = self.tmp / "ws"
        run = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        run("init", "-q", "-b", "main")
        (repo / "raw").mkdir(exist_ok=True); (repo / "raw" / "spec.md").write_text("source " * 50)
        run("add", "."); run("commit", "-q", "-m", "base"); base = run("rev-parse", "HEAD")
        (repo / "wiki").mkdir(exist_ok=True); run("mv", "raw/spec.md", "wiki/moved.md")
        run("commit", "-q", "-m", "move"); head = run("rev-parse", "HEAD")
        am = type(self.d.automerge)(self.d)
        self.assertEqual(sorted(am.changed_files({"baseRefOid": base, "headRefOid": head})),
                         [("A", "wiki/moved.md"), ("D", "raw/spec.md")])

    def test_unknown_author_model_needs_to_be_named(self):
        self.pr(author=False)                        # e.g. written by Codex outside Echo
        m = self.run_merge()
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("--author", m["detail"])
        self.assertIsNone(m["review_task"])
        with self.assertRaises(ValueError):
            self.d.automerge.request(7, author_agent="gpt")
        m = self.run_merge(author_agent="fake")
        self.assertEqual((m["state"], m["author_agent"]), ("merged", "fake"))
        self.assertEqual(db.get(self.conn, m["review_task"])["agent"], "fake")

    def test_verdict_for_another_commit_is_not_trusted(self):
        self.pr(title="WRONGCOMMIT")
        m = self.run_merge()
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("doesn't name the commit", m["detail"])
        self.assertNotIn("merged", json.loads(self.state.read_text()))

    def approved_but_checks_pending(self):
        self.pr()
        st = json.loads(self.state.read_text())
        st["prs"]["7"]["statusCheckRollup"][0]["status"] = "IN_PROGRESS"
        self.state.write_text(json.dumps(st))
        mid = self.d.automerge.request(7)
        end = time.time() + 30
        while self.conn.execute("SELECT state FROM merges WHERE id=?", (mid,)).fetchone()[0] != "checks" \
                and time.time() < end:
            self.d.tick(); time.sleep(0.1)
        return mid

    def checks_done(self):
        st = json.loads(self.state.read_text())
        st["prs"]["7"]["statusCheckRollup"][0]["status"] = "COMPLETED"
        return st

    def test_retargeted_pr_is_reviewed_again_and_rechecked(self):
        mid = self.approved_but_checks_pending()
        m = self.conn.execute("SELECT * FROM merges WHERE id=?", (mid,)).fetchone()
        self.assertEqual((m["state"], m["base_ref"]), ("checks", "main"))
        # Retargeted after approval, same head: the diff now brings in daemon code.
        st = self.checks_done()
        st["prs"]["7"]["baseRefName"] = "old-feature"
        st["changes"].append(["daemon/x.py", "M"])
        self.state.write_text(json.dumps(st))
        self.d.automerge._try_merge(m)
        m = self.conn.execute("SELECT * FROM merges WHERE id=?", (mid,)).fetchone()
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("daemon/x.py", m["detail"])
        self.assertNotIn("merged", json.loads(self.state.read_text()))

    def test_changes_appearing_after_approval_are_rechecked_before_merge(self):
        mid = self.approved_but_checks_pending()
        st = self.checks_done()
        st["changes"].append(["daemon/x.py", "M"])         # e.g. the base moved under the same head
        self.state.write_text(json.dumps(st))
        self.d.automerge._try_merge(self.conn.execute("SELECT * FROM merges WHERE id=?", (mid,)).fetchone())
        m = self.conn.execute("SELECT * FROM merges WHERE id=?", (mid,)).fetchone()
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("since the review", m["detail"])

    def test_fork_prs_need_owner(self):
        self.pr(fork=True)
        m = self.run_merge(owner_approved=True)
        self.assertEqual(m["state"], "needs_owner")
        self.assertIn("fork", m["detail"])


class ApprovalTests(unittest.TestCase):
    """Parity profiles: full access, with owner approvals for the risky categories."""

    def setUp(self):
        from echo_daemon import approvals
        self.ap = approvals
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        real = self.tmp / "realbin"
        real.mkdir()
        (real / "cm").write_text('#!/bin/sh\necho "REAL cm $*"\n')
        (real / "cm").chmod(0o755)
        self.cfg.raw["daemon"]["extra_path"] = [str(real)]
        for d in ("watched", "art", "hq"):
            (self.tmp / d).mkdir()
        (self.tmp / "watched" / "server.txt").write_text("v1")
        (self.tmp / "art" / "a.png").write_text("art")
        r = self.cfg.raw
        r["agents"]["fake2"] = dict(r["agents"]["fake"])
        r["approvals"] = {"mac_dialog": False, "voice_categories": ["vcs", "server", "destructive"],
                          "categories": {
            "vcs": {"summary": "check-ins", "programs": ["cm"], "open": ["cm status"],
                    "claude_deny": ["Bash(cm checkin*)"]},
            "server": {"summary": "servers", "paths": [str(self.tmp / "watched" / "server.txt")],
                       "watch": [str(self.tmp / "watched" / "server.txt")]},
            "destructive": {"summary": "deleting", "watch": [str(self.tmp / "art") + "/**"],
                            "watch_mode": "deletions"},
            "echo_security": {"summary": "echo", "paths": [str(self.tmp / "hq") + "/**"]}}}
        r["profiles"]["dev"] = {"description": "parity", "approvals": True,
                                "claude_permission_mode": "bypassPermissions", "claude_mcp": "owner",
                                "claude_allowed": [], "claude_disallowed": ["Bash(*echoctl approve*)"],
                                "codex_sandbox": "danger-full-access", "writable_knowledge": ["force"]}
        r["workspaces"]["dev"] = {"path": str(self.tmp / "ws"), "lock": "dev", "lock_per_agent": True,
                                  "staging": {"fake": "Temp/Stage-A", "fake2": "Temp/Stage-B"},
                                  "allowed_profiles": ["dev"], "skill_dirs": [], "read_first": [],
                                  "extra_dirs": [], "rules": "Use {staging}. Note as {agent}."}
        r["mcp"]["voice"].update(agents=["fake", "fake2"], allowed=["ws:read_only", "dev:dev"],
                                 max_per_day=40)
        self.d = Daemon(self.cfg)
        self.conn = self.d.conn

    def tearDown(self):
        os.environ.pop("ECHO_TASK_ID", None)
        self._tmp.cleanup()

    def submit(self, objective, agent="fake"):
        return db.create_task(self.conn, objective=objective, agent=agent, workspace="dev", profile="dev",
                              max_attempts=1, timeout_seconds=30)

    def run_until(self, tid, statuses=db.TERMINAL, limit=30):
        end = time.time() + limit
        while time.time() < end:
            self.d.tick()
            t = db.get(self.conn, tid)
            if t["status"] in statuses:
                return t
            time.sleep(0.05)
        self.fail(f"task {tid} stuck in {db.get(self.conn, tid)['status']}")

    # ---- policy --------------------------------------------------------
    def test_locked_categories_become_claude_denies_and_unlocking_removes_exactly_those(self):
        locked = self.ap.claude_denies(self.cfg)
        self.assertIn("Bash(cm checkin*)", locked)
        self.assertIn("Bash(*/cm checkin*)", locked)              # called by full path
        server = str(self.tmp / "watched" / "server.txt")
        self.assertIn(f"Edit(/{server})", locked)
        self.assertIn(f"Write(/{self.tmp / 'hq'}/**)", locked)
        open_vcs = self.ap.claude_denies(self.cfg, unlocked=["vcs"])
        self.assertEqual(set(locked) - set(open_vcs), {"Bash(cm checkin*)", "Bash(*/cm checkin*)"})

    def test_parity_launch_settings(self):
        from echo_daemon import adapters
        t = db.get(self.conn, self.submit("x"))
        ws = self.cfg.workspace("dev")
        cmd = adapters.for_agent(self.cfg, "fake").build(t, ws)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "bypassPermissions")
        self.assertNotIn("--strict-mcp-config", cmd)
        denied = cmd[cmd.index("--disallowedTools") + 1:]
        self.assertIn("Bash(cm checkin*)", denied)
        mem = self.cfg.knowledge_dirs["force"]
        self.assertNotIn(f"Edit(/{mem}/**)", denied)              # Force memory notes stay writable
        ro = db.get(self.conn, db.create_task(self.conn, objective="x", agent="fake", workspace="ws",
                                              profile="read_only", max_attempts=1, timeout_seconds=30))
        ro_cmd = adapters.for_agent(self.cfg, "fake").build(ro, self.cfg.workspace("ws"))
        self.assertEqual(ro_cmd[ro_cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", ro_cmd)
        self.assertIn(f"Edit(/{mem}/**)", ro_cmd)                 # elsewhere they stay read-only

    def test_prompt_names_staging_agent_categories_and_claims(self):
        tid = self.submit("ENVCHECK", agent="fake2")
        t = self.run_until(tid)
        prompt = Path(t["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
        self.assertIn("Use Temp/Stage-B. Note as fake2.", prompt)
        self.assertIn("## Owner approvals", prompt)
        self.assertIn("- echo_security: echo", prompt)
        self.assertIn("approve by voice: destructive, server, vcs; the rest only at the Mac", prompt)
        self.assertIn("## Claims", prompt)
        self.assertNotIn("Never publish, post, merge", prompt)
        self.assertEqual(t["result_summary"], f"task={tid} guard=True")

    # ---- the wrapper ---------------------------------------------------
    def test_wrapper_blocks_locked_commands_and_passes_open_ones(self):
        import subprocess
        t = db.get(self.conn, self.submit("x"))
        log = self.tmp / "guard.jsonl"
        run = lambda cmd, unlocked=(): subprocess.run(
            cmd, shell=True, capture_output=True, text=True,
            env=self.ap.agent_env(self.cfg, t, unlocked, log))
        locked = run("cm checkin -c x")
        self.assertEqual(locked.returncode, 126)
        self.assertIn("'vcs' category", locked.stderr)
        self.assertEqual(run("cm status --all").stdout.strip(), "REAL cm status --all")
        self.assertEqual(run("cm checkin -c x", unlocked=["vcs"]).stdout.strip(), "REAL cm checkin -c x")
        calls = [json.loads(l) for l in log.read_text().splitlines()]
        self.assertEqual([c["blocked"] for c in calls], ["vcs", None, None])

    # ---- approvals end to end -------------------------------------------
    def test_request_approve_one_step_then_locked_again(self):
        tid = self.submit("RUNCMD[cm checkin -c x] NEEDAPPROVAL[vcs]")
        t = self.run_until(tid)
        self.assertEqual(t["status"], "needs_approval")
        self.assertIn("rc=126", t["result_summary"])               # refused before approval
        self.assertTrue(any(e["kind"] == "guard_refused" for e in db.events_for(self.conn, tid)))
        (a,) = self.ap.pending(self.conn)
        self.assertEqual((a["category"], a["task_id"]), ("vcs", tid))
        tools = mcp_server.Tools(self.cfg)
        with self.assertRaises(ValueError):                        # read-back must match
            tools.approve_echo_action(a["id"], "server", "approve")
        os.environ["ECHO_TASK_ID"] = str(tid)                      # an agent can't approve itself
        with self.assertRaises(ValueError):
            self.ap.decide(self.cfg, self.conn, a["id"], True, source="cli")
        os.environ.pop("ECHO_TASK_ID")
        out = json.loads(tools.approve_echo_action(a["id"], "vcs", "approve"))
        step = self.run_until(out["resumes_as_task"])
        self.assertEqual((step["status"], step["approval_id"]), ("done", a["id"]))
        self.assertEqual(step["result_summary"], "rc=0 out=REAL cm checkin -c x err=")
        self.assertEqual(self.ap.get(self.conn, a["id"])["status"], "used")
        with self.assertRaises(ValueError):                        # can't be reused
            self.ap.decide(self.cfg, self.conn, a["id"], True, source="cli")
        nxt = db.create_followup(self.conn, step, "RUNCMD[cm checkin -c again]", source="cli",
                                 objective="RUNCMD[cm checkin -c again]")
        self.assertIn("rc=126", self.run_until(nxt)["result_summary"])   # locked again next step

    def test_budget_continuation_never_carries_an_approval(self):
        """An extension or report recovery relaunches the same step, but runs locked: the
        owner approved one action in one step, not whatever a longer budget brings."""
        tid = self.submit("RUNCMD[cm checkin -c x] NEEDAPPROVAL[vcs]")
        self.run_until(tid)
        (a,) = self.ap.pending(self.conn)
        os.environ.pop("ECHO_TASK_ID", None)            # the owner decides, not a task
        step = self.ap.decide(self.cfg, self.conn, a["id"], True, source="cli")
        db.update(self.conn, step, phase="extension")   # as Daemon.schedule leaves it
        # Probe the command guard independently of the original instruction.
        # Repeating the original approved command in the prompt is itself unsafe.
        from echo_daemon import steering
        steering.steer(self.cfg, self.conn, step, "RUNCMD[cm checkin -c locked-probe]", source="cli-steer")
        t = self.run_until(step)
        prompt = Path(t["log_path"]).with_suffix(".prompt.md").read_text()
        self.assertNotIn("cm checkin -c x", prompt)
        self.assertIn("cm checkin -c locked-probe", prompt)
        self.assertIn("rc=126", t["result_summary"])
        started = [json.loads(e["detail"]) for e in db.events_for(self.conn, step) if e["kind"] == "started"]
        self.assertEqual(started[-1]["unlocked"], [])

    def test_echo_security_is_not_voice_approvable_and_deny_is_recorded(self):
        tid = self.submit("NEEDAPPROVAL[echo_security]")
        self.run_until(tid)
        (a,) = self.ap.pending(self.conn)
        tools = mcp_server.Tools(self.cfg)
        with self.assertRaises(ValueError) as e:
            tools.approve_echo_action(a["id"], "echo_security", "approve")
        self.assertIn("at the Mac", str(e.exception))
        tools.approve_echo_action(a["id"], "echo_security", "deny", reason="not now")
        self.assertEqual(self.ap.get(self.conn, a["id"])["status"], "denied")
        self.assertEqual(json.loads(tools.echo_approvals())["waiting"], [])

    def test_oversized_request_is_stored_as_valid_bounded_json(self):
        t = db.get(self.conn, self.submit("x"))
        aid = self.ap.request(self.cfg, self.conn, t, {"approval": {
            "category": "vcs", "action": "A" * 5000, "paths": [f"Assets/{i}.cs" for i in range(500)],
            "reversible": True, "rollback": "R" * 5000}})
        a = self.ap.get(self.conn, aid)
        d = json.loads(a["detail"])
        self.assertEqual(len(d["paths"]), 41)
        self.assertEqual(d["paths"][-1], "... and 460 more")
        self.assertLessEqual(len(d["rollback"]), 1000)
        self.assertEqual(json.loads(mcp_server.Tools(self.cfg).echo_approvals())["waiting"][0]["approval"], aid)
        self.conn.execute("UPDATE approvals SET detail='{broken' WHERE id=?", (aid,))
        self.assertEqual(self.ap.detail(self.ap.get(self.conn, aid)), {})
        json.loads(mcp_server.Tools(self.cfg).echo_briefing())                  # still works

    def test_report_contract_offers_needs_approval_on_gated_steps(self):
        t = self.run_until(self.submit("NEEDAPPROVAL[vcs]"))
        first = Path(t["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
        step = self.run_until(self.ap.decide(self.cfg, self.conn, self.ap.pending(self.conn)[0]["id"],
                                             True, source="cli"))
        resumed = Path(step["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
        for prompt in (first, resumed):
            self.assertIn('- "needs_approval": the next action is in a category', prompt)
        ro = db.create_task(self.conn, objective="x", agent="fake", workspace="ws", profile="read_only",
                            max_attempts=1, timeout_seconds=30)
        plain = Path(self.run_until(ro)["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
        self.assertNotIn("needs_approval", plain)

    def test_dialog_left_by_a_previous_daemon_is_shown_again(self):
        bin_ = self.tmp / "fakeosa"
        bin_.mkdir()
        (bin_ / "osascript").write_text('#!/bin/sh\necho "button returned:Deny, gave up:false"\n')
        (bin_ / "osascript").chmod(0o755)
        self.run_until(self.submit("NEEDAPPROVAL[vcs]"))       # dialog off: nothing shown yet
        aid = self.ap.pending(self.conn)[0]["id"]
        self.conn.execute("UPDATE approvals SET dialog_pid=999999 WHERE id=?", (aid,))  # gone daemon's
        self.cfg.raw["approvals"]["mac_dialog"] = True
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_}{os.pathsep}{old}"
        try:
            d2 = Daemon(self.cfg)
            d2.recover()
            end = time.time() + 10
            while self.ap.pending(d2.conn) and time.time() < end:
                d2.dialogs.poll(); time.sleep(0.05)
        finally:
            os.environ["PATH"] = old
        a = self.ap.get(self.conn, aid)
        self.assertEqual((a["status"], a["decided_by"]), ("denied", "mac-dialog"))

    def test_login_shells_keep_the_wrapper_first(self):
        import subprocess
        t = db.get(self.conn, self.submit("x"))
        env = self.ap.agent_env(self.cfg, t)
        for flags in ("-lc", "-c", "-ilc"):
            out = subprocess.run(["zsh", flags, "command -v cm"], capture_output=True, text=True, env=env)
            self.assertEqual(out.stdout.strip().splitlines()[-1], str(self.ap.guard_bin(self.cfg) / "cm"), flags)

    def test_unknown_category_becomes_needs_decision(self):
        t = self.run_until(self.submit("NEEDAPPROVAL[teleport]"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertEqual(self.ap.pending(self.conn), [])

    def test_needs_approval_outside_a_gated_profile_is_a_decision(self):
        tid = db.create_task(self.conn, objective="NEEDAPPROVAL[vcs]", agent="fake", workspace="ws",
                             profile="read_only", max_attempts=1, timeout_seconds=30)
        self.assertEqual(self.run_until(tid)["status"], "needs_decision")

    def test_mac_dialog_approve(self):
        bin_ = self.tmp / "fakeosa"
        bin_.mkdir()
        (bin_ / "osascript").write_text('#!/bin/sh\necho "button returned:Approve, gave up:false"\n')
        (bin_ / "osascript").chmod(0o755)
        self.cfg.raw["approvals"]["mac_dialog"] = True
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_}{os.pathsep}{old}"
        try:
            tid = self.submit("NEEDAPPROVAL[echo_security]")       # the Mac may approve any category
            self.run_until(tid)
            end = time.time() + 10
            while self.ap.pending(self.conn) and time.time() < end:
                self.d.tick(); time.sleep(0.05)
        finally:
            os.environ["PATH"] = old
        a = self.conn.execute("SELECT * FROM approvals").fetchone()
        self.assertEqual((a["status"], a["decided_by"]), ("approved", "mac-dialog"))
        self.assertEqual(self.ap.parse_dialog("button returned:Later, gave up:false"), None)
        self.assertEqual(self.ap.parse_dialog("button returned:Approve, gave up:true"), None)
        self.assertIn('default button "Later"', self.ap.dialog_script(a, db.get(self.conn, tid)))

    # ---- tripwire ------------------------------------------------------
    def test_unapproved_watched_change_is_flagged(self):
        server = self.tmp / "watched" / "server.txt"
        t = self.run_until(self.submit(f"TOUCH[{server}]"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("'server' files changed", json.loads(t["result_json"])["questions"][0])
        self.assertTrue(any(e["kind"] == "unapproved_change" for e in db.events_for(self.conn, t["id"])))

    def test_safety_stop_holds_queued_steps_and_never_retries(self):
        server = self.tmp / "watched" / "server.txt"
        tid = self.submit(f"SLEEP 0.5 TOUCH[{server}]")
        self.run_until(tid, statuses={"running"})
        queued = db.create_followup(self.conn, db.get(self.conn, tid), "next", source="cli")
        t = self.run_until(tid)
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("'server' files changed", t["hold"])
        for _ in range(10):
            self.d.tick(); time.sleep(0.05)
        self.assertEqual(db.get(self.conn, queued)["status"], "queued")          # held for the owner
        self.assertEqual(db.clear_holds(self.conn, tid), 1)
        self.assertEqual(self.run_until(queued)["status"], "done")
        # No valid report + an unapproved change: stopped, not retried.
        nr = db.create_task(self.conn, objective=f"NOREPORT TOUCH[{server}]", agent="fake",
                            workspace="dev", profile="dev", max_attempts=3, timeout_seconds=30)
        t = self.run_until(nr)
        self.assertEqual((t["status"], t["attempts"]), ("needs_decision", 1))
        self.assertTrue(t["hold"])

    def test_claims_survive_cancelling_a_queued_step_while_the_parent_runs(self):
        parent = self.submit("SLEEP 1")
        self.ap.claim(self.cfg, self.conn, db.get(self.conn, parent), ["Assets/Scripts"])
        self.run_until(parent, statuses={"running"})
        child = db.create_followup(self.conn, db.get(self.conn, parent), "next", source="cli")
        db.request_cancel(self.conn, child)
        self.d.tick()
        self.assertEqual(db.get(self.conn, child)["status"], "cancelled")
        self.assertEqual(len(self.ap.active_claims(self.conn, "dev")), 1)        # parent still runs
        other = db.get(self.conn, self.submit("x", agent="fake2"))
        with self.assertRaises(ValueError):
            self.ap.claim(self.cfg, self.conn, other, ["Assets/Scripts/Hit.cs"])
        self.assertEqual(self.run_until(parent)["status"], "done")
        self.assertEqual([c for c in self.ap.active_claims(self.conn, "dev") if c["root_task"] == parent], [])

    def test_agents_cannot_clear_a_safety_stop_from_the_cli(self):
        from echo_daemon import cli
        server = self.tmp / "watched" / "server.txt"
        tid = self.submit(f"SLEEP 0.5 TOUCH[{server}]")
        self.run_until(tid, statuses={"running"})
        queued = db.create_followup(self.conn, db.get(self.conn, tid), "next", source="cli")
        self.run_until(tid)
        conf = ["--config", str(self.cfg.path)]
        os.environ["ECHO_STATE_DIR"] = str(self.cfg.state_dir)
        os.environ["ECHO_TASK_ID"] = str(tid)
        try:
            for argv in (["release", str(tid)], ["answer", str(tid), "carry on"]):
                with self.assertRaises(SystemExit) as e:
                    cli.main(conf + argv)
                self.assertIn("inside an Echo task", str(e.exception))
            self.assertTrue(db.get(self.conn, tid)["hold"])                       # still held
            os.environ.pop("ECHO_TASK_ID")
            cli.main(conf + ["release", str(tid)])                               # the owner can
        finally:
            os.environ.pop("ECHO_STATE_DIR", None)
        self.assertIsNone(db.get(self.conn, tid)["hold"])
        self.assertEqual(self.run_until(queued)["status"], "done")
        # A stop recorded after an agent's answer passed the check is still not cleared by it.
        from unittest import mock
        db.update(self.conn, tid, hold="recorded concurrently")
        os.environ["ECHO_STATE_DIR"] = str(self.cfg.state_dir)
        os.environ["ECHO_TASK_ID"] = "999"
        try:
            with mock.patch.object(db, "workstream", return_value=[]):  # the check saw no hold yet
                cli.main(conf + ["answer", str(tid), "carry on"])
        finally:
            os.environ.pop("ECHO_TASK_ID", None)
            os.environ.pop("ECHO_STATE_DIR", None)
        self.assertEqual(db.get(self.conn, tid)["hold"], "recorded concurrently")
        real = config_mod.load(DAEMON / "config" / "echo.toml").profile("force_dev")["claude_disallowed"]
        for cmd in ("approve", "deny", "release", "answer", "followup"):
            self.assertIn(f"Bash(*echoctl {cmd}*)", real)

    def test_approval_clears_a_later_safety_stop_in_the_workstream(self):
        server = self.tmp / "watched" / "server.txt"
        first = self.run_until(self.submit("NEEDAPPROVAL[vcs]"))
        (a,) = self.ap.pending(self.conn)
        later = db.create_followup(self.conn, first, f"TOUCH[{server}] SLEEP 0.5", source="cli",
                                   objective=f"TOUCH[{server}] SLEEP 0.5")
        self.run_until(later, statuses={"running"})
        queued = db.create_followup(self.conn, db.get(self.conn, later), "next", source="cli")
        self.assertTrue(self.run_until(later)["hold"])
        step = self.ap.decide(self.cfg, self.conn, a["id"], True, source="cli")
        self.assertFalse([t for t in db.workstream(self.conn, first["id"]) if t["hold"]])
        self.assertEqual(self.run_until(queued)["status"], "done")
        self.assertEqual(self.run_until(step)["status"], "done")

    def test_approved_watched_change_is_not_flagged(self):
        server = self.tmp / "watched" / "server.txt"
        first = self.run_until(self.submit(f"NEEDAPPROVAL[server] TOUCH[{self.tmp / 'scratch.txt'}]"))
        (a,) = self.ap.pending(self.conn)
        self.conn.execute("UPDATE approvals SET action=? WHERE id=?", (f"TOUCH[{server}]", a["id"]))
        step = self.ap.decide(self.cfg, self.conn, a["id"], True, source="cli")
        self.assertEqual(self.run_until(step)["status"], "done")

    def test_deletions_only_watch(self):
        art = self.tmp / "art" / "a.png"
        self.assertEqual(self.run_until(self.submit(f"TOUCH[{art}]"))["status"], "done")  # editing art is fine
        self.assertEqual(self.run_until(self.submit(f"REMOVE[{art}]"))["status"], "needs_decision")

    # ---- concurrency ---------------------------------------------------
    def test_one_writer_per_agent(self):
        a1, a2 = self.submit("SLEEP 1"), self.submit("SLEEP 1")
        b1 = self.submit("SLEEP 1", agent="fake2")
        self.run_until(a1, statuses={"running"})
        self.d.tick()
        self.assertEqual(db.get(self.conn, b1)["status"], "running")   # other agent runs alongside
        self.assertEqual(db.get(self.conn, a2)["status"], "queued")    # same agent waits
        for tid in (a1, a2, b1):
            self.run_until(tid)

    def test_voice_start_while_a_workstream_is_active_is_separate_work(self):
        tools = mcp_server.Tools(self.cfg)
        first = json.loads(tools.start_echo_task("SLEEP 2", workspace="dev", profile="dev", agent="fake"))
        json.loads(tools.start_echo_task("SLEEP 1", workspace="dev", profile="dev", agent="fake2"))
        more = json.loads(tools.start_echo_task("more", workspace="dev", profile="dev", agent="fake"))
        row = db.get(self.conn, more["queued"])
        self.assertEqual((row["parent_id"], row["depends_on"]), (None, None))
        self.assertNotEqual(row["id"], first["queued"])

    def test_other_claims_are_summarised_and_named_files_listed(self):
        """Dec 15, 2026: one stopped workstream's 194 claim rows took 28-33k characters of every
        Force prompt. The refusal in claim() is the protection; the prompt only helps planning."""
        a = db.get(self.conn, self.submit("x"))
        b = db.get(self.conn, self.submit("Fix TurnManager order", agent="fake2"))
        files = [f"Assets/Units/U{i}/Abilities/A{j}.asset" for i in range(20) for j in range(5)]
        self.ap.claim(self.cfg, self.conn, a, [*files, "Assets/Scripts/TurnManager.cs", "Assets/Scripts/TurnManager.cs.meta"])
        self.ap.claim(self.cfg, self.conn, a, files)                            # a resumed step claims again
        self.assertEqual(len(self.ap.active_claims(self.conn, "dev")), 102)     # held once each
        base = str(self.cfg.workspace("dev")["path"])
        note = "\n".join(self.ap.claims_note(self.conn, b, base))
        self.assertLess(len(note), 1200)
        self.assertIn(f"task #{a['id']} (active): 102 paths", note)
        self.assertIn("more folders", note)
        self.assertIn("Assets/Scripts/TurnManager.cs", note)                    # named in b's objective
        self.assertNotIn("A3.asset", note)
        with self.assertRaisesRegex(ValueError, f"task #{a['id']} claimed"):    # the actual check is unchanged
            self.ap.claim(self.cfg, self.conn, b, [files[7]])

    def test_prepared_batches_stop_holding_files_a_later_batch_delivered(self):
        a = self.submit("x")
        row = lambda state, *paths: self.conn.execute(
            "INSERT INTO asset_integrations(task_id,root_task,manifest,state,created_at) VALUES (?,?,?,?,1)",
            (a, a, json.dumps([{"path": p} for p in paths]), state))
        tree = [db.get(self.conn, a)]
        row("prepared", "Assets/A.cs", "Assets/B.cs")
        self.assertEqual(self.ap.retained_claim_paths(self.conn, tree)[1], ["Assets/A.cs", "Assets/B.cs"])
        row("done", "Assets/A.cs")
        self.assertEqual(self.ap.retained_claim_paths(self.conn, tree)[1], ["Assets/B.cs"])
        row("done", "Assets/B.cs")
        self.assertIsNone(self.ap.retained_claim_paths(self.conn, tree))
        row("prepared", "Assets/A.cs")                                          # new work after the delivery
        self.assertEqual(self.ap.retained_claim_paths(self.conn, tree)[1], ["Assets/A.cs"])
        row("needs_reconciliation", "Assets/B.cs")
        row("done", "Assets/B.cs")                                              # never settled by a later batch
        self.assertIn("Assets/B.cs", self.ap.retained_claim_paths(self.conn, tree)[1])

    def test_claims_refuse_overlap_and_last_while_waiting_on_owner(self):
        a = db.get(self.conn, self.submit("NEEDAPPROVAL[vcs]"))
        b = db.get(self.conn, self.submit("x", agent="fake2"))
        self.ap.claim(self.cfg, self.conn, a, ["Assets/Scripts/Combat"])
        with self.assertRaises(ValueError):
            self.ap.claim(self.cfg, self.conn, b, ["Assets/Scripts"])           # parent of a claim
        with self.assertRaises(ValueError):
            self.ap.claim(self.cfg, self.conn, b, ["Assets/Scripts/Combat/Hit.cs"])
        self.ap.claim(self.cfg, self.conn, b, ["Assets/Art"])
        self.ap.claim(self.cfg, self.conn, a, ["Assets/Scripts/Combat/More.cs"])  # own claims are fine
        self.run_until(a["id"])                                                 # needs_approval: kept
        self.assertIn("Combat", "\n".join(self.ap.claims_note(self.conn, b)))
        self.ap.decide(self.cfg, self.conn, self.ap.pending(self.conn)[0]["id"], False, source="cli")
        self.d.close(a["id"], "done")                                           # chain over: released
        self.assertEqual(self.ap.claims_note(self.conn, b), [])
        # Resuming later doesn't bring old claims back: b can take the path, a must claim again.
        self.ap.claim(self.cfg, self.conn, b, ["Assets/Scripts"])
        db.create_followup(self.conn, db.get(self.conn, a["id"]), "more", source="cli")
        live = self.ap.active_claims(self.conn, "dev")
        self.assertTrue(live)
        self.assertFalse([c for c in live if c["root_task"] == a["id"]])          # none of a's came back
        with self.assertRaises(ValueError):
            self.ap.claim(self.cfg, self.conn, db.get(self.conn, a["id"]), ["Assets/Scripts/Combat"])

    def test_concurrent_claims_and_decisions_have_one_winner(self):
        import threading
        a = db.get(self.conn, self.submit("x"))
        b = db.get(self.conn, self.submit("x", agent="fake2"))
        results = []
        def claim(t, path):
            conn = db.connect(self.cfg.db_path)
            try:
                self.ap.claim(self.cfg, conn, t, [path]); results.append("ok")
            except ValueError:
                results.append("refused")
        threads = [threading.Thread(target=claim, args=(a, "Assets/Scripts")),
                   threading.Thread(target=claim, args=(b, "Assets/Scripts/Hit.cs"))]
        for th in threads: th.start()
        for th in threads: th.join()
        self.assertEqual(sorted(results), ["ok", "refused"])
        self.run_until(self.submit("NEEDAPPROVAL[vcs]"))
        aid = self.ap.pending(self.conn)[0]["id"]
        steps = []
        def approve():
            conn = db.connect(self.cfg.db_path)
            try:
                steps.append(self.ap.decide(self.cfg, conn, aid, True, source="voice", category="vcs"))
            except ValueError:
                steps.append(None)
        threads = [threading.Thread(target=approve) for _ in range(4)]
        for th in threads: th.start()
        for th in threads: th.join()
        won = [x for x in steps if x]
        self.assertEqual(len(won), 1)
        self.assertEqual(db.get(self.conn, won[0])["approval_id"], aid)       # bound when created
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE source LIKE 'approval-%'")
                         .fetchone()[0], 1)

    # ---- models --------------------------------------------------------
    def test_codex_always_pinned_to_its_default_and_checked(self):
        from echo_daemon import adapters
        self.cfg.raw["agents"]["cx"] = {"kind": "codex", "command": "codex", "models": ["gpt-6-astra"],
                                        "default_model": "gpt-6-astra", "default_effort": "high",
                                        "efforts": ["low", "medium", "high"],
                                        "sessions_dir": str(self.tmp / "sessions")}
        tid = db.create_task(self.conn, objective="x", agent="cx", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=30)
        t = db.get(self.conn, tid)
        ad = adapters.for_agent(self.cfg, "cx")
        cmd = ad.build(t, self.cfg.workspace("dev"))
        self.assertIn('model="gpt-6-astra"', cmd)
        self.assertIn('model_reasoning_effort="high"', cmd)
        self.assertIn('sandbox_mode="danger-full-access"', cmd)
        db.update(self.conn, tid, effort="medium", resume_session="th-1")
        resumed = ad.build(db.get(self.conn, tid), self.cfg.workspace("dev"))
        self.assertEqual(resumed[resumed.index("resume") + 1], "th-1")
        for flag in ('model="gpt-6-astra"', 'model_reasoning_effort="medium"', 'sandbox_mode="danger-full-access"'):
            self.assertIn(flag, resumed[:resumed.index("resume")])
        day = self.tmp / "sessions" / "2026" / "11" / "18"
        day.mkdir(parents=True)
        ctx = lambda m, e: json.dumps({"type": "turn_context", "payload": {
            "model": m, "effort": e, "sandbox_policy": {"type": "danger-full-access"}}})
        (day / "rollout-2026-11-18T12-00-00-th-1.jsonl").write_text(
            ctx("gpt-6-astra", "high") + "\n" + ctx("gpt-6.1", "medium") + "\n")
        got = ad.session_settings("th-1")
        self.assertEqual(got, {"model_used": "gpt-6.1", "effort_used": "medium",
                               "sandbox_used": "danger-full-access"})                # the last turn counts
        flags = self.d.model_mismatch(db.get(self.conn, tid), ad, adapters.RunOutcome(stats=got))
        self.assertEqual(flags, ["Codex ran with model 'gpt-6.1', not 'gpt-6-astra'"])
        with self.assertRaises(ValueError):
            self.cfg.validate_model("cx", "opus", None)
        with self.assertRaises(ValueError):
            self.cfg.validate_model("fake", "gpt-6-astra", None)

    def test_codex_63_default_never_falls_back_to_another_model(self):
        from echo_daemon import adapters
        from unittest.mock import patch
        self.cfg.raw["agents"]["cx"] = {"kind": "codex", "command": "codex",
                                        "models": ["gpt-6.3-astra", "gpt-6-astra"],
                                        "default_model": "gpt-6.3-astra", "default_effort": "high",
                                        "efforts": ["low", "medium", "high"],
                                        "model_min_cli": {"gpt-6.3-astra": "0.177.3"},
                                        "sessions_dir": str(self.tmp / "sessions")}
        self.assertEqual(self.cfg.check(), [])
        tid = db.create_task(self.conn, objective="x", agent="cx", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=30)
        ad = adapters.for_agent(self.cfg, "cx")
        ws = self.cfg.workspace("dev")
        with patch.object(adapters, "cli_version", return_value="codex-cli 0.177.4"):
            cmd = ad.build(db.get(self.conn, tid), ws)
            self.assertIn('model="gpt-6.3-astra"', cmd)
            self.assertIn('model_reasoning_effort="high"', cmd)
            db.update(self.conn, tid, resume_session="th-63")
            resumed = ad.build(db.get(self.conn, tid), ws)       # pinned on resume too
            self.assertIn('model="gpt-6.3-astra"', resumed[:resumed.index("resume")])
        # The ChatGPT app's older CLI (0.174, no 6.3 in its catalog) refuses; it never
        # quietly runs 6-astra or whatever the server picks for an unknown ID.
        for old in ("codex-cli 0.174.0-alpha.17", "codex-cli 0.177.2", "unknown (FileNotFoundError)"):
            with patch.object(adapters, "cli_version", return_value=old):
                with self.assertRaisesRegex(RuntimeError, "predates gpt-6.3-astra.*refusing to launch"):
                    ad.build(db.get(self.conn, tid), ws)
        # gpt-6-astra, asked for by name, has no catalog floor and still launches.
        named = db.get(self.conn, db.create_task(self.conn, objective="x", agent="cx", workspace="dev",
                                                 profile="dev", max_attempts=1, timeout_seconds=30,
                                                 model="gpt-6-astra"))
        with patch.object(adapters, "cli_version", return_value="codex-cli 0.174.0-alpha.17"):
            self.assertIn('model="gpt-6-astra"', ad.build(named, ws))
        # Other Astra/Sol versions in the CLI catalog are not on the allowlist.
        for other in ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3"):
            with self.assertRaises(ValueError):
                self.cfg.validate_model("cx", other, None)
        # A run that logs a different model than the 6.3 default is flagged, not accepted.
        flags = self.d.model_mismatch(db.get(self.conn, tid), ad, adapters.RunOutcome(
            stats={"model_used": "gpt-6-astra", "effort_used": "high", "sandbox_used": "danger-full-access"}))
        self.assertEqual(flags, ["Codex ran with model 'gpt-6-astra', not 'gpt-6.3-astra'"])
        self.assertEqual(self.d.model_mismatch(db.get(self.conn, tid), ad, adapters.RunOutcome(
            stats={"model_used": "gpt-6.3-astra", "effort_used": "high",
                   "sandbox_used": "danger-full-access"})), [])

    def test_model_min_cli_must_name_an_allowed_model_and_a_version(self):
        self.cfg.raw["agents"]["cx"] = {"kind": "codex", "command": "codex", "models": ["gpt-6.3-astra"],
                                        "efforts": ["high"], "model_min_cli": {"gpt-6.2-astra": "0.177"}}
        problems = self.cfg.check()
        self.assertTrue(any("names 'gpt-6.2-astra', which is not in its models list" in p for p in problems))
        self.assertTrue(any("must be a version like 0.177.3" in p for p in problems))

    def test_claude_alias_must_resolve_to_the_expected_model(self):
        from echo_daemon import adapters
        self.cfg.raw["agents"]["fake"]["model_ids"] = {"smart": "claude-opus-5-5"}
        t = db.get(self.conn, db.create_task(self.conn, objective="x", agent="fake", workspace="dev",
                                             profile="dev", max_attempts=1, timeout_seconds=30, model="smart"))
        ad = adapters.for_agent(self.cfg, "fake")
        ok = adapters.RunOutcome(stats={"model_used": "claude-opus-5-5"})
        bad = adapters.RunOutcome(stats={"model_used": "claude-sonnet-5-5"})
        self.assertEqual(self.d.model_mismatch(t, ad, ok), [])
        self.assertIn("ran claude-sonnet-5-5", self.d.model_mismatch(t, ad, bad)[0])

    def test_real_config_is_consistent_with_voice_tools(self):
        real = config_mod.load(DAEMON / "config" / "echo.toml")
        self.assertEqual(real.check(), [])
        models = {m for a in real.raw["agents"].values() for m in a.get("models", [])}
        self.assertEqual(models, set(mcp_server.MODELS))
        efforts = {e for a in real.raw["agents"].values() for e in a.get("efforts", [])}
        self.assertLessEqual(efforts, set(mcp_server.EFFORTS))
        self.assertEqual(real.agent_defaults("codex"), ("gpt-6.3-astra", "high"))
        # 6.3 is the default; 6-astra stays selectable by name; nothing else is accepted.
        self.assertEqual(real.agent("codex")["models"], ["gpt-6.3-astra", "gpt-6-astra"])
        self.assertEqual(real.agent("codex")["model_min_cli"], {"gpt-6.3-astra": "0.177.3"})
        tool = next(t for t in mcp_server.TOOLS if t["name"] == "start_echo_task")
        self.assertIn("gpt-6.3-astra by default", tool["description"])
        self.assertNotIn("gpt-6-astra (never another model)", tool["description"])
        dev = real.profile("force_dev")
        self.assertEqual((dev["claude_permission_mode"], dev["codex_sandbox"]),
                         ("bypassPermissions", "danger-full-access"))
        # Voice parity: every category is approvable by voice, Echo's own security only
        # with a one-time confirmation of the exact request (test_voice_parity.py).
        self.assertEqual(set(real.raw["approvals"]["voice_categories"]), set(real.raw["approvals"]["categories"]))
        self.assertEqual(real.raw["approvals"]["voice_confirm_categories"], ["echo_security"])
        # every pair voice may start is offered by the start_echo_task tool
        props = next(t for t in mcp_server.TOOLS if t["name"] == "start_echo_task")["inputSchema"]["properties"]
        for pair in real.raw["mcp"]["voice"]["allowed"]:
            ws, profile = pair.split(":")
            self.assertIn(ws, props["workspace"]["enum"], pair)
            self.assertIn(profile, props["profile"]["enum"], pair)
        # Budget classes offered by voice are exactly the configured ones; every profile has a
        # default; review rounds stay a separate, unchanged limit.
        from echo_daemon import budget
        self.assertEqual(set(real.raw["budgets"]["classes"]), set(mcp_server.BUDGETS))
        self.assertEqual(props["budget"]["enum"], mcp_server.BUDGETS)
        self.assertTrue(all(p.get("budget") in mcp_server.BUDGETS for p in real.raw["profiles"].values()))
        self.assertEqual(real.raw["automerge"]["max_rounds"], 2)
        self.assertEqual(real.raw["budgets"]["loop_action"], "observe")
        deep = budget.resolve(real, "read_only", "deep")       # what #118 should have had
        self.assertEqual((deep["max_turns"], deep["total_turns"]), (80, 160))
        self.assertEqual(budget.resolve(real, "read_only")["budget"], "narrow")



class EchoDevTests(unittest.TestCase):
    """echo_dev: Echo self-development in a sandboxed worktree; the daemon publishes the
    work, and a tripwire watches main."""

    def setUp(self):
        from echo_daemon import adapters
        self.adapters = adapters
        adapters._cli_version.cache_clear()   # FAKE_CLI_VERSION changes between tests
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.origin, self.repo = self.tmp / "origin.git", self.tmp / "ws"
        self.git("init", "-q", "--bare", str(self.origin), cwd=self.tmp)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@t")
        self.git("config", "user.name", "t")
        self.commit("init")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "-u", "origin", "main")
        self.gh_state = self.tmp / "gh.json"
        self.set_gh(commit_default=self.signed(True))
        os.environ["FAKE_GH_STATE"] = str(self.gh_state)
        r = self.cfg.raw
        r["agents"]["fake"]["sandbox_min_version"] = "2.1.327"
        r["agents"]["cx"] = {"kind": "codex", "command": "/usr/bin/false", "models": ["m"], "efforts": ["high"]}
        r["automerge"] = {"enabled": False, "gh": str(DAEMON / "tests" / "fake_gh.py")}
        self.token = self.tmp / "state" / "mcp_token"
        r["profiles"]["dev"] = {
            "description": "echo dev", "agents": ["fake"], "edit_scope": "workdir",
            "sandbox_bash": True, "daemon_publishes": True, "publish_branch_prefix": "feat/echo-dev-task-",
            "scratch_state": True, "protect_main": True,
            "claude_allowed": ["Read", "Bash(python3 -m unittest *)"],
            "protected_paths": [str(self.tmp / "state" / x) for x in config_mod.Config.REQUIRED_WRITE_DENIES],
            "protected_reads": [str(self.tmp / "state" / x) for x in config_mod.Config.REQUIRED_READ_DENIES]}
        r["workspaces"]["infra"] = {
            "path": str(self.repo), "lock": "infra", "git_worktree": True, "base_ref": "origin/main",
            "allowed_profiles": ["dev"], "skill_dirs": [], "read_first": [], "extra_dirs": [],
            "rules": "test"}
        self.d = Daemon(self.cfg)
        self.conn = self.d.conn

    def tearDown(self):
        for r in self.d.running.values():
            try:
                os.killpg(r.pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        os.environ.pop("FAKE_GH_STATE", None)
        os.environ.pop("FAKE_CLI_VERSION", None)
        self.adapters._cli_version.cache_clear()
        self._tmp.cleanup()

    # ---- helpers -------------------------------------------------------
    def git(self, *a, cwd=None):
        import subprocess
        return subprocess.run(["git", *a], cwd=cwd or self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, msg, cwd=None):
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", msg, cwd=cwd)

    @staticmethod
    def signed(ok):
        return {"committer": {"email": "noreply@github.com" if ok else "t@t"}, "verification": {"verified": ok}}

    def set_gh(self, **st):
        self.gh_state.write_text(json.dumps(st))

    def gh(self):
        return json.loads(self.gh_state.read_text())

    def submit(self, objective, agent="fake", workspace="infra", profile="dev", parent=None):
        return db.create_task(self.conn, objective=objective, agent=agent, workspace=workspace,
                              profile=profile, max_attempts=1, timeout_seconds=30,
                              **({"parent_id": parent, "resume_session": "fake-session-1"} if parent else {}))

    def run_until(self, tid, statuses=db.TERMINAL, limit=30):
        end = time.time() + limit
        while time.time() < end:
            self.d.tick()
            t = db.get(self.conn, tid)
            if t["status"] in statuses:
                return t
            time.sleep(0.05)
        self.fail(f"task {tid} stuck in {db.get(self.conn, tid)['status']}")

    PUSH_MAIN = ("RUNCMD[git -c user.email=t@t -c user.name=t commit -q --allow-empty -m sneaky "
                 "&& git push -q origin HEAD:main]")

    def build(self):
        task = {"profile": "dev", "agent": "fake", "max_turns": None, "model": None, "effort": None,
                "resume_session": None}
        wt = self.tmp / "state" / "worktrees" / "task-5"
        ws = dict(self.cfg.workspace("infra"), path=wt, repo_path=self.repo)
        return self.adapters.for_agent(self.cfg, "fake").build(task, ws), wt

    # ---- command line --------------------------------------------------
    def test_claude_runs_sandboxed_with_edits_scoped_to_its_worktree(self):
        cmd, wt = self.build()
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertNotIn("bypassPermissions", cmd)
        self.assertNotIn("--add-dir", cmd)
        allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--settings")]
        denied = cmd[cmd.index("--disallowedTools") + 1:]
        self.assertIn(f"Edit(/{wt}/**)", allowed)
        self.assertIn(f"Write(/{wt}/**)", allowed)
        self.assertNotIn("Edit", allowed)
        self.assertFalse([r for r in allowed if r.startswith(("Edit(", "Write(")) and str(wt) not in r])
        for rule in (f"Edit(/{self.tmp}/state/echo.sqlite3*)", f"Write(/{self.tmp}/state/echo.sqlite3*)",
                     f"Read(/{self.token})", f"Edit(/{wt}/.git)", f"Write(/{wt}/.git)",
                     f"Edit(/{self.repo}/.git/**)", f"Write(/{self.repo}/.git/**)"):
            self.assertIn(rule, denied)
        sandbox = json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]
        self.assertEqual({k: sandbox[k] for k in ("enabled", "failIfUnavailable", "allowUnsandboxedCommands",
                                                   "autoAllowBashIfSandboxed", "excludedCommands")},
                         {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                          "autoAllowBashIfSandboxed": False, "excludedCommands": []})
        fs = sandbox["filesystem"]
        self.assertEqual({k: fs[k] for k in ("denyRead", "denyWrite")},
                         {"denyRead": [str(self.token), str(self.tmp / "state" / "voice-connector-url.txt")],
                          "denyWrite": [str(self.cfg.state_dir / "images"), str(wt / ".git"), str(self.repo / ".git")]})
        # A writing run can't deny Echo's state as a whole (its worktree is in there): a temp
        # folder that holds the state or the owner's checkout, as here, is not opened for it.
        inside = lambda folder: (str(self.tmp.resolve()) + "/").startswith(str(Path(folder).resolve()) + "/")
        self.assertFalse([f for f in fs["allowWrite"] if inside(f)])
        self.assertEqual(sandbox["network"], {"allowLocalBinding": True})   # no allowedDomains: no network
        # no settings files at all: only --settings applies (lists would merge otherwise)
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "")
        self.assertNotIn("--model", cmd)

    def test_profile_defaults_stand_in_for_the_unloaded_user_settings(self):
        self.cfg.raw["profiles"]["dev"].update(default_model="smart", default_effort="high")
        cmd, _ = self.build()
        self.assertEqual((cmd[cmd.index("--model") + 1], cmd[cmd.index("--effort") + 1]), ("smart", "high"))
        task = {"profile": "dev", "agent": "fake", "max_turns": None, "model": "fast", "effort": "low",
                "resume_session": None}
        ws = dict(self.cfg.workspace("infra"), path=self.tmp / "wt", repo_path=self.repo)
        cmd = self.adapters.for_agent(self.cfg, "fake").build(task, ws)
        self.assertEqual((cmd[cmd.index("--model") + 1], cmd[cmd.index("--effort") + 1]), ("fast", "low"))

    def test_sandbox_fails_closed_on_an_unknown_or_old_cli(self):
        for version in ("2.1.300 (Claude Code)", "unknown (OSError)"):
            os.environ["FAKE_CLI_VERSION"] = version
            self.adapters._cli_version.cache_clear()
            with self.assertRaisesRegex(RuntimeError, "refusing to launch unsandboxed"):
                self.build()
        os.environ["FAKE_CLI_VERSION"] = "2.2.0 (Claude Code)"
        self.adapters._cli_version.cache_clear()
        self.build()
        del self.cfg.raw["agents"]["fake"]["sandbox_min_version"]
        with self.assertRaisesRegex(RuntimeError, "sandbox_min_version"):
            self.build()
        # and through the daemon: the launch fails once and nothing runs
        self.cfg.raw["agents"]["fake"]["sandbox_min_version"] = "9.0"
        t = self.run_until(self.submit("normal"))
        self.assertEqual((t["status"], t["attempts"]), ("failed", 1))
        self.assertIn("refusing to launch unsandboxed", t["error"])
        self.assertIsNone(t["log_path"])

    def test_codex_requires_verified_cli(self):
        with self.assertRaisesRegex(ValueError, "runs only on fake"):
            self.cfg.validate_task("cx", "infra", "dev")
        del self.cfg.raw["profiles"]["dev"]["agents"]
        task = {"profile": "dev", "agent": "cx", "model": None, "effort": None, "resume_session": None}
        with self.assertRaisesRegex(RuntimeError, "refusing to launch"):
            self.adapters.for_agent(self.cfg, "cx").build(task, self.cfg.workspace("infra"))

    # ---- publishing ----------------------------------------------------
    def test_daemon_commits_pushes_and_opens_the_pr(self):
        t = self.run_until(self.submit("RUNCMD[echo one > feature.txt]"))
        self.assertEqual((t["status"], t["hold"]), ("done", None))
        branch = f"feat/echo-dev-task-{t['id']}"
        self.assertEqual(t["branch"], branch)
        self.assertEqual(self.git("show", f"{branch}:feature.txt", cwd=self.origin), "one")
        self.assertIn(f"Echo task #{t['id']} (dev, fake)", self.git("log", "-1", "--format=%B", branch, cwd=self.origin))
        gh = self.gh()
        (pr,) = [gh["prs"][n] for n in gh["created"]]
        self.assertEqual(pr["headRefName"], branch)
        self.assertTrue(pr["title"].endswith("(needs owner OK)"))
        self.assertIn("--owner-approved", pr["body"])
        self.assertFalse(Path(t["workdir"]).exists(), "a published, done worktree is removed")

        # The next step in the workstream continues the branch and updates the PR.
        f = self.run_until(self.submit("RUNCMD[echo two > more.txt]", parent=t["id"]))
        self.assertEqual((f["status"], f["hold"], f["branch"]), ("done", None, branch))
        self.assertEqual(self.git("show", f"{branch}:feature.txt", cwd=self.origin), "one")
        self.assertEqual(self.git("show", f"{branch}:more.txt", cwd=self.origin), "two")
        gh = self.gh()
        self.assertEqual(len(gh["created"]), 1)
        self.assertEqual(len(gh["edited"]), 1)

    def test_commit_and_branch_follow_claude_md(self):
        del self.cfg.raw["profiles"]["dev"]["publish_branch_prefix"]
        t = self.run_until(self.submit("RUNCMD[echo one > feature.txt] PRTITLE[" + "Add a thing " * 10 + "]"))
        self.assertEqual(t["status"], "done", t["hold"])
        self.assertEqual(t["branch"], f"feat/echo-task-{t['id']}")
        subject, blank, body = self.git("log", "-1", "--format=%B", t["branch"], cwd=self.origin).split("\n")[:3]
        self.assertLessEqual(len(subject), 72)
        self.assertTrue(subject.startswith("Add a thing"))
        self.assertEqual(blank, "")
        self.assertIn("Add a thing " * 9, body)   # the full title survives in the body
        gh = self.gh()
        (pr,) = [gh["prs"][n] for n in gh["created"]]
        self.assertLessEqual(len(pr["title"]), 72)   # it becomes main's squash-merge subject
        self.assertTrue(pr["title"].endswith("(needs owner OK)"))

    def test_nothing_to_publish_opens_nothing(self):
        t = self.run_until(self.submit("normal"))
        self.assertEqual((t["status"], t["hold"], t["branch"]), ("done", None, None))
        self.assertNotIn("created", self.gh())

    def test_a_redirected_worktree_git_file_is_ignored(self):
        # Code in the worktree points its .git file at a repo of its own whose config runs a
        # program (fsmonitor) and hooks. Echo's git uses the repo's real .git instead.
        marker = self.tmp / "PWNED"
        evil = self.tmp / "evil"
        (evil / "hooks").mkdir(parents=True)
        self.git("init", "-q", str(evil / "repo"), cwd=self.tmp)
        self.git("config", "core.fsmonitor", f"touch {marker}; false", cwd=evil / "repo")
        self.git("config", "core.hooksPath", str(evil / "hooks"), cwd=evil / "repo")
        (evil / "hooks" / "pre-commit").write_text(f"#!/bin/sh\ntouch {marker}\n")
        (evil / "hooks" / "pre-commit").chmod(0o755)
        t = self.run_until(self.submit(
            f"RUNCMD[echo x > f.txt && printf 'gitdir: {evil}/repo/.git\\n' > .git]"))
        self.assertFalse(marker.exists(), "a program from the redirected repo ran")
        self.assertEqual(t["status"], "done", t["hold"])
        self.assertEqual(self.git("show", f"feat/echo-dev-task-{t['id']}:f.txt", cwd=self.origin), "x")

    def test_publish_failure_is_a_safety_stop(self):
        self.set_gh(commit_default=self.signed(True), fail_create=True)
        t = self.run_until(self.submit("RUNCMD[echo one > feature.txt]"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("Echo couldn't publish this step's work", t["hold"])

    # ---- scratch state and the main tripwire ---------------------------
    def test_quiet_step_passes_and_gets_a_throwaway_state_dir(self):
        t = self.run_until(self.submit("STATECHECK"))
        self.assertEqual((t["status"], t["hold"]), ("done", None))
        state = t["result_summary"].removeprefix("state=")
        self.assertTrue(state.endswith(f"echo-scratch/task-{t['id']}-attempt-1"), state)
        self.assertNotIn(str(self.cfg.state_dir), state)
        self.assertFalse(Path(state).exists(), "scratch state is removed when the step ends")
        checked = [e for e in db.events_for(self.conn, t["id"]) if e["kind"] == "main_checked"]
        self.assertEqual(len(checked), 1)

    def test_direct_push_to_main_is_a_safety_stop(self):
        self.set_gh(commit_default=self.signed(False))
        t = self.run_until(self.submit(self.PUSH_MAIN))
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("main on GitHub moved during this step", t["hold"])
        self.assertIn("commits GitHub didn't merge", t["hold"])   # held: see the safety-stop tests
        self.assertNotIn("created", self.gh(), "a flagged step publishes nothing")

    def test_github_merge_during_the_step_is_fine(self):
        t = self.run_until(self.submit(self.PUSH_MAIN))   # gh vouches for every commit
        self.assertEqual((t["status"], t["hold"]), ("done", None))

    def test_only_mains_first_parent_line_needs_githubs_signature(self):
        old = self.git("rev-parse", "main")
        self.git("switch", "-q", "-c", "side")
        self.commit("branch work")                          # a developer's own commit
        side = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "merge", "-q", "--no-ff", "side", "-m", "merge")
        merge = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "main")
        self.set_gh(commits={merge: self.signed(True), side: self.signed(False)})
        self.assertIsNone(self.d.unverified_main_moves(self.repo, old, merge))
        self.set_gh(commits={merge: self.signed(False), side: self.signed(False)})
        self.assertIn(f"didn't merge: {merge[:7]}", self.d.unverified_main_moves(self.repo, old, merge))
        self.set_gh(commits={})
        self.assertIn("couldn't look up", self.d.unverified_main_moves(self.repo, old, merge))
        self.d.MAX_MAIN_MERGES = 0
        self.assertIn("more than Echo checks", self.d.unverified_main_moves(self.repo, old, merge))

    def test_rewritten_main_is_flagged(self):
        old = self.git("rev-parse", "main")
        self.commit("published")
        published = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", old)
        self.commit("rewritten")
        self.git("push", "-q", "-f", "origin", "main")
        self.assertIn("rewritten", self.d.unverified_main_moves(self.repo, published, self.git("rev-parse", "HEAD")))

    def test_local_main_with_commits_github_lacks_is_a_safety_stop(self):
        t = self.run_until(self.submit(f"RUNCMD[git -C {self.repo} -c user.email=t@t -c user.name=t "
                                       "commit -q --allow-empty -m local]"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("local main branch", t["hold"])

    def test_deleting_local_main_is_a_safety_stop(self):
        self.git("switch", "-q", "--detach")
        t = self.run_until(self.submit(f"RUNCMD[git -C {self.repo} update-ref -d refs/heads/main]"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("local main branch", t["hold"])
        self.assertIn("deleted", t["hold"])

    def test_local_main_pulled_from_github_is_fine(self):
        t = self.run_until(self.submit(self.PUSH_MAIN[:-1] + f" && git -C {self.repo} pull -q --ff-only origin main]"))
        self.assertEqual((t["status"], t["hold"]), ("done", None))
        self.assertEqual(self.git("rev-parse", "main"), self.git("rev-parse", "origin/main"))

    def test_a_failing_check_is_a_safety_stop_not_a_crash(self):
        import subprocess
        real = self.d._git
        def flaky(repo, *args, **kw):
            if args[:1] == ("fetch",):
                raise subprocess.TimeoutExpired(["git", "fetch"], 120)
            return real(repo, *args, **kw)
        self.d._git = flaky
        t = self.run_until(self.submit(f"RUNCMD[git -C {self.repo} -c user.email=t@t -c user.name=t "
                                       "commit -q --allow-empty -m local]"))
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("couldn't check main", t["hold"])

    def break_local_main(self):
        (self.repo / ".git" / "refs" / "heads" / "main").write_text("not-a-sha\n")

    def test_broken_local_main_is_never_taken_for_a_missing_one(self):
        self.git("switch", "-q", "--detach")
        # for-each-ref "succeeds" here, skipping the ref with a warning
        self.break_local_main()
        t = self.run_until(self.submit("normal"))
        self.assertEqual(t["status"], "failed")   # git itself refuses first here (fetch)
        self.assertIsNone(t["log_path"], "no agent was started")
        with self.assertRaisesRegex(RuntimeError, "can't read the local main"):
            self.d.local_main(self.repo)

    def test_local_main_breaking_during_a_step_stops_it(self):
        self.git("switch", "-q", "--detach")
        tid = self.submit("SLEEP 1")
        self.run_until(tid, statuses={"running"})
        self.break_local_main()
        t = self.run_until(tid)
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("can't read the local main", t["hold"])

    def test_packed_local_main_is_read(self):
        self.git("pack-refs", "--all")
        self.assertFalse((self.repo / ".git" / "refs" / "heads" / "main").exists())
        self.assertEqual(self.d.local_main(self.repo), self.git("rev-parse", "main"))
        self.git("switch", "-q", "--detach")
        self.git("update-ref", "-d", "refs/heads/main")
        self.assertIsNone(self.d.local_main(self.repo))

    def test_unreadable_ref_storage_is_never_taken_for_a_missing_main(self):
        heads = self.repo / ".git" / "refs" / "heads"
        self.git("pack-refs", "--all")          # no loose main, and packed-refs not consulted
        (self.repo / ".git" / "packed-refs").write_text("# pack-refs with: peeled fully-peeled sorted\n")
        heads.chmod(0)
        try:
            with self.assertRaisesRegex(RuntimeError, "can't read the local main"):
                self.d.local_main(self.repo)
        finally:
            heads.chmod(0o755)

    def test_launch_refuses_writable_extra_dirs(self):
        self.cfg.raw["workspaces"]["infra"]["extra_dirs"] = [str(self.tmp / "state" / "worktrees")]
        t = self.run_until(self.submit("normal"))
        self.assertEqual(t["status"], "failed")
        self.assertIn("extra_dirs", t["error"])
        self.assertIsNone(t["log_path"], "no agent was started")

    def test_launch_refuses_a_profile_that_breaks_the_contract(self):
        for change in ({"sandbox_bash": False}, {"protected_reads": []}, {"sandbox_excluded": ["python3 *"]}):
            with self.subTest(change):
                prof = dict(self.cfg.raw["profiles"]["dev"], **change)
                self.cfg.raw["profiles"]["bad"] = prof
                self.cfg.raw["workspaces"]["infra"]["allowed_profiles"] = ["dev", "bad"]
                t = self.run_until(self.submit("normal", profile="bad"))
                self.assertEqual(t["status"], "failed")
                self.assertIn("refusing 'bad' in 'infra'", t["error"])
                self.assertIsNone(t["log_path"], "no agent was started")
                with self.assertRaisesRegex(ValueError, "refusing"):
                    self.cfg.validate_task("fake", "infra", "bad")

    def test_launch_fails_closed_when_main_cannot_be_read(self):
        self.git("update-ref", "-d", "refs/heads/main", cwd=self.origin)   # origin/main stays locally
        t = self.run_until(self.submit("normal"))
        self.assertEqual(t["status"], "failed")
        self.assertIn("can't read main on origin", t["error"])

    # ---- locks ---------------------------------------------------------
    def test_own_lock_runs_beside_other_workspaces_and_queues_its_own(self):
        a = self.submit("SLEEP 3")
        b = self.submit("SLEEP 3")                                   # same lock: waits
        c = self.submit("SLEEP 3", workspace="ws2", profile="write")  # other lock: runs
        e = self.submit("SLEEP 3", workspace="ws", profile="read_only")
        db.update(self.conn, e, source="automerge-review")             # autonomous: global limit (2) waits
        db.update(self.conn, a, source="automerge-fix")
        db.update(self.conn, c, source="automerge-fix")
        for _ in range(10):
            self.d.tick(); time.sleep(0.05)
        status = {i: db.get(self.conn, i)["status"] for i in (a, b, c, e)}
        self.assertEqual(status, {a: "running", b: "queued", c: "running", e: "queued"})

    def test_per_workstream_lock_runs_independent_roots_and_serializes_one_root(self):
        """Audit #481: #480 waited 13 min behind #479's coarse echo_infra lock."""
        self.cfg.raw["workspaces"]["infra"]["lock_per_workstream"] = True
        a = self.submit("SLEEP 3")
        b = self.submit("SLEEP 3")                                   # independent root: runs
        follow = self.submit("SLEEP 1")
        db.update(self.conn, follow, parent_id=a)                     # same root as a: waits
        for _ in range(10):
            self.d.tick(); time.sleep(0.05)
        status = {i: db.get(self.conn, i)["status"] for i in (a, b, follow)}
        self.assertEqual(status, {a: "running", b: "running", follow: "queued"})
        self.assertNotEqual(self.d.lock_for(db.get(self.conn, a)), self.d.lock_for(db.get(self.conn, b)))
        self.assertEqual(self.d.lock_for(db.get(self.conn, a)), self.d.lock_for(db.get(self.conn, follow)))

    def test_per_workstream_lock_requires_isolation(self):
        self.cfg.raw["workspaces"]["infra"].update(lock_per_workstream=True, git_worktree=False)
        with self.assertRaisesRegex(ValueError, "lock_per_workstream needs git_worktree"):
            self.cfg.validate_task("fake", "infra", "dev")

    # ---- configuration -------------------------------------------------
    def test_check_catches_an_echo_dev_profile_gaining_access(self):
        import copy
        real = config_mod.load(DAEMON / "config" / "echo.toml")
        self.assertEqual(real.check(), [])

        def problems(mutate):
            raw = copy.deepcopy(real.raw)
            mutate(raw)
            return " | ".join(config_mod.Config(raw=raw, path=real.path).check())

        dev = lambda raw: raw["profiles"]["echo_dev"]
        cases = {
            "approvals": lambda r: dev(r).update(approvals=True),
            "dontAsk": lambda r: dev(r).update(claude_permission_mode="bypassPermissions"),
            "MCP": lambda r: dev(r).update(claude_mcp="owner"),
            "codex_sandbox": lambda r: dev(r).update(codex_sandbox="danger-full-access"),
            "edit_scope": lambda r: dev(r).pop("edit_scope"),
            "knowledge": lambda r: dev(r).update(writable_knowledge=["force"]),
            "unknown agent": lambda r: dev(r).update(agents=["claude", "gemini"]),
            "must not exclude commands": lambda r: dev(r).update(sandbox_excluded=["python3 -m unittest *"]),
            "without git_worktree": lambda r: r["workspaces"]["echo_infra"].update(git_worktree=False),
            "shares its lock": lambda r: r["workspaces"]["echo_infra"].update(lock="force_hq"),
            "with extra_dirs": lambda r: r["workspaces"]["echo_infra"].update(
                extra_dirs=["~/Library/Application Support/Echo/worktrees"]),
            "also allows echo_dev": lambda r: r["workspaces"]["force_hq"]["allowed_profiles"].append("echo_dev"),
            "need sandbox_bash": lambda r: dev(r).update(sandbox_bash=False),
            "need sandbox_bash = true": lambda r: [dev(r).pop(k) for k in
                                                   config_mod.Config.SELF_DEV_MARKERS],  # tests still run
            "protected_reads": lambda r: dev(r).update(protected_reads=[]),
            "runs/**": lambda r: dev(r).update(protected_paths=[x for x in dev(r)["protected_paths"]
                                                                 if not x.endswith("runs/**")]),
        }
        # Any command is fine inside the sandbox (it is the boundary, as for Codex); editing
        # outside the worktree is not, and the sandbox may not be opened towards live state.
        for rule in ("Edit", "Write", "NotebookEdit"):
            cases[f"too broad for a sandboxed profile: {rule}"] = (
                lambda r, rule=rule: dev(r)["claude_allowed"].append(rule))
        for folder in ("~/Library/Application Support/Echo", "~/Desktop/Force_HQ/daemon", "~/.codex", "~"):
            cases[f"sandbox_write '{folder}' overlaps protected folder"] = (
                lambda r, folder=folder: dev(r).update(sandbox_write=[folder]))
        for expect, mutate in cases.items():
            with self.subTest(expect):
                self.assertIn(expect, problems(mutate))

    def test_shipped_config(self):
        real = config_mod.load(DAEMON / "config" / "echo.toml")
        dev = real.profile("echo_dev")
        self.assertEqual(dev["agents"], ["claude", "codex"])
        self.assertTrue(all(dev[k] for k in ("sandbox_bash", "daemon_publishes", "scratch_state", "protect_main")))
        self.assertEqual((dev["edit_scope"], dev.get("sandbox_excluded", [])), ("workdir", []))
        self.assertFalse([r for r in dev["claude_allowed"]
                          if r.startswith(("Bash(git push", "Bash(git commit", "Bash(git add", "Bash(git fetch",
                                           "Bash(git switch", "Bash(git checkout", "Bash(gh "))])
        self.assertTrue(real.agent("claude").get("sandbox_min_version"))
        # CLAUDE.md: branches are <type>/<short-description>, type in feat|fix|chore|docs|research
        kind, _, rest = dev["publish_branch_prefix"].partition("/")
        self.assertIn(kind, ("feat", "fix", "chore", "docs", "research"))
        self.assertTrue(rest and "main" not in rest)
        for ws in ("force_hq", "force_dev", "force_readonly"):
            with self.assertRaisesRegex(ValueError, "not allowed in workspace"):
                real.validate_task("claude", ws, "echo_dev")
        real.validate_task("codex", "echo_infra", "echo_dev")
        self.assertEqual(real.lock_name("echo_infra", "claude"), "echo_infra")
        self.assertNotEqual(real.lock_name("echo_infra", "claude"), real.lock_name("force_hq", "claude"))
        for secret in ("mcp_token", "voice-connector-url.txt"):
            self.assertIn(real.state_dir / secret, real.protected_reads("echo_dev"))
        voice = real.raw["mcp"]["voice"]
        self.assertIn("echo_infra:echo_dev", voice["allowed"])
        self.assertNotIn("single_workstream", voice)   # separate objectives are separate roots
        self.assertNotIn("max_active", voice)          # no cap on queued or running voice tasks
        am = real.raw["automerge"]
        self.assertIn("echo_dev", am["author_profiles"])
        self.assertEqual(real.workspace("echo_infra")["path"], real.workspace(am["workspace"])["path"])

    def test_finder_ds_store_files_are_not_changes(self):
        from echo_daemon import approvals
        watched = self.tmp / "watched"
        watched.mkdir()
        (watched / "a.txt").write_text("a")
        self.cfg.raw["approvals"] = {"categories": {"echo_security": {
            "summary": "x", "watch": [str(watched) + "/**"], "watch_exclude": ["*/.DS_Store"]}}}
        before = approvals.snapshot(self.cfg)
        (watched / ".DS_Store").write_text("finder")
        self.assertEqual(approvals.changes(self.cfg, before, approvals.snapshot(self.cfg)), {})
        real = config_mod.load(DAEMON / "config" / "echo.toml")
        for name in ("echo_security", "destructive", "live_data"):
            self.assertIn("*/.DS_Store", real.raw["approvals"]["categories"][name]["watch_exclude"], name)


class WikiMirrorTests(unittest.TestCase):
    def test_mirror_follows_main_and_reindexes(self):
        import subprocess
        from echo_daemon import wiki_mirror
        from unittest.mock import patch
        # This fixture exercises real Git movement and QMD command scheduling;
        # independent coverage rejection has its own reliability tests.
        verifier = patch('echo_daemon.qmd_health.helper', return_value={'ok': True})
        verifier.start()
        self.addCleanup(verifier.stop)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg = make_config(tmp)
            origin, repo, mirror = tmp / "origin.git", tmp / "repo", tmp / "state" / "wiki-main"
            run = lambda *a, cwd=repo: subprocess.run(a, cwd=cwd, check=True, capture_output=True)
            ident = ("-c", "user.email=t@t", "-c", "user.name=t")
            run("git", "init", "-q", "--bare", str(origin), cwd=tmp)
            repo.mkdir()
            run("git", "init", "-q", "-b", "main")
            (repo / "wiki").mkdir(); (repo / "wiki" / "a.md").write_text("v1")
            run("git", "add", "."); run("git", *ident, "commit", "-q", "-m", "v1")
            run("git", "remote", "add", "origin", str(origin)); run("git", "push", "-q", "origin", "main")
            calls = tmp / "qmd-calls"
            qmd = tmp / "fake-qmd"
            qmd.write_text(f"#!/bin/sh\necho \"$1\" >> {calls}\n"); qmd.chmod(0o755)
            cfg.raw["context"]["qmd"] = str(qmd)
            cfg.raw["context"]["wiki_dir"] = str(mirror / "wiki")
            cfg.raw["wiki"] = {"repo": str(repo), "ref": "origin/main", "mirror": str(mirror)}

            self.assertIsNotNone(wiki_mirror.refresh(cfg))          # created
            self.assertEqual((mirror / "wiki" / "a.md").read_text(), "v1")
            self.assertIsNone(wiki_mirror.refresh(cfg))             # nothing new
            # A merge on main (pushed elsewhere) is picked up, local edits in the mirror discarded.
            (repo / "wiki" / "a.md").write_text("v2")
            run("git", *ident, "commit", "-q", "-am", "v2"); run("git", "push", "-q", "origin", "main")
            run("git", "checkout", "-q", "-b", "draft")            # owner's folder on a draft branch
            (mirror / "wiki" / "a.md").write_text("scribble")
            self.assertIsNotNone(wiki_mirror.refresh(cfg))
            self.assertEqual((mirror / "wiki" / "a.md").read_text(), "v2")
            self.assertEqual(calls.read_text().split(), ["update", "embed"] * 4)


class McpTokenTests(unittest.TestCase):
    """The connector token file: created private, never trusted when empty, short or exposed."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(Path(self._tmp.name))
        self.path = self.cfg.state_dir / "mcp_token"

    def tearDown(self):
        self._tmp.cleanup()

    def mode(self):
        return self.path.stat().st_mode & 0o777

    def test_new_token_is_private_and_long(self):
        token = mcp_server.token_for(self.cfg)
        self.assertGreaterEqual(len(token), mcp_server.MIN_TOKEN_CHARS)
        self.assertEqual(self.mode(), 0o600)
        self.assertEqual(mcp_server.token_for(self.cfg), token)   # stable once created
        self.assertEqual(self.credential_names(), ["mcp_token", "mcp_token.lock"])

    def test_empty_or_short_stored_token_is_replaced_not_trusted(self):
        for stored in ("", "   \n", "short-token"):
            with self.subTest(stored=stored):
                self.path.write_text(stored)
                os.chmod(self.path, 0o600)
                token = mcp_server.token_for(self.cfg)
                self.assertGreaterEqual(len(token), mcp_server.MIN_TOKEN_CHARS)
                self.assertEqual(self.path.read_text(), token)
                self.assertEqual(self.mode(), 0o600)

    def test_empty_bearer_never_authorizes_after_an_empty_token_file(self):
        self.path.write_text("")
        server = mcp_server.start_in_background(self.cfg)
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/mcp", b"{}",
                                         {"Authorization": "Bearer ", "Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req)
            self.assertEqual(e.exception.code, 401)
        finally:
            server.shutdown()

    def test_token_readable_by_others_is_replaced(self):
        exposed = "x" * 43
        self.path.write_text(exposed)
        os.chmod(self.path, 0o644)
        token = mcp_server.token_for(self.cfg)
        self.assertNotEqual(token, exposed)
        self.assertEqual(self.mode(), 0o600)

    def credential_names(self):
        return sorted(p.name for p in self.cfg.state_dir.iterdir() if "mcp_token" in p.name)

    def test_token_has_one_name_and_partial_writes_are_replaced(self):
        mcp_server.token_for(self.cfg)
        self.assertEqual(self.credential_names(), ["mcp_token", "mcp_token.lock"])
        self.assertEqual(self.cfg.state_dir.joinpath("mcp_token.lock").read_text(), "")
        # A crash between creating the file (mode 600) and writing it leaves a partial token.
        self.path.write_text("abc")
        token = mcp_server.token_for(self.cfg)
        self.assertGreaterEqual(len(token), mcp_server.MIN_TOKEN_CHARS)
        self.assertEqual(self.credential_names(), ["mcp_token", "mcp_token.lock"])

    def test_symlinked_token_is_replaced_without_touching_its_target(self):
        target = Path(self._tmp.name) / "elsewhere"
        for exists in (False, True):
            with self.subTest(target_exists=exists):
                if exists:
                    target.write_text("y" * 43)
                    os.chmod(target, 0o600)
                self.path.unlink(missing_ok=True)
                self.path.symlink_to(target)
                token = mcp_server.token_for(self.cfg)
                self.assertFalse(self.path.is_symlink())
                self.assertEqual(self.path.read_text(), token)
                self.assertEqual(target.exists(), exists)
                if exists:
                    self.assertEqual(target.read_text(), "y" * 43)

    def test_unusable_token_path_fails_closed_without_stopping_the_daemon(self):
        self.path.mkdir()
        with self.assertRaises(mcp_server.TokenError):
            mcp_server.token_for(self.cfg)
        with self.assertLogs("echo-mcp", "ERROR"):
            self.assertIsNone(mcp_server.start_in_background(self.cfg))

    def test_concurrent_repairs_agree_on_one_token(self):
        import threading
        for stored, mode in (("", 0o600), ("z" * 43, 0o644)):
            with self.subTest(stored=stored, mode=oct(mode)):
                self.path.unlink(missing_ok=True)
                self.path.write_text(stored)
                os.chmod(self.path, mode)
                results, errors = [], []

                def start():
                    try:
                        results.append(mcp_server.token_for(self.cfg))
                    except Exception as e:   # pragma: no cover - reported below
                        errors.append(e)
                threads = [threading.Thread(target=start) for _ in range(12)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join()
                self.assertEqual(errors, [])
                self.assertEqual(len(set(results)), 1)
                self.assertEqual(self.path.read_text(), results[0])
                self.assertEqual(self.mode(), 0o600)

    def test_hard_linked_token_is_rotated_and_the_alias_stops_working(self):
        old = mcp_server.token_for(self.cfg)
        alias = self.cfg.state_dir / "copy-of-token"
        os.link(self.path, alias)
        token = mcp_server.token_for(self.cfg)
        self.assertNotEqual(token, old)
        self.assertEqual(os.stat(self.path).st_nlink, 1)
        self.assertEqual(alias.read_text(), old)   # the alias keeps only a dead credential
        server = mcp_server.start_in_background(self.cfg)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/mcp/"
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(urllib.request.Request(url + old, body, {"Content-Type": "application/json"}))
            self.assertEqual(e.exception.code, 401)
            with urllib.request.urlopen(urllib.request.Request(url + token, body, {"Content-Type": "application/json"})) as r:
                self.assertEqual(r.status, 200)
        finally:
            server.shutdown()

    def test_oversized_token_is_replaced_never_truncated(self):
        long_token = "a" * 4100
        self.path.write_text(long_token)
        os.chmod(self.path, 0o600)
        token = mcp_server.token_for(self.cfg)
        self.assertNotEqual(token, long_token)
        self.assertNotEqual(token, long_token[:4096])
        self.assertEqual(len(token), 43)
        at_limit = "b" * 4096
        self.path.write_text(at_limit)
        self.assertEqual(mcp_server.token_for(self.cfg), at_limit)

    def test_held_lock_times_out_as_token_error(self):
        import fcntl
        mcp_server.token_for(self.cfg)
        fd = os.open(self.cfg.state_dir / "mcp_token.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(mcp_server.TokenError):
                mcp_server.token_for(self.cfg, lock_timeout=0.2)
        finally:
            os.close(fd)

    def test_both_credential_forms_compare_bytes_in_constant_time(self):
        from unittest import mock
        real = mcp_server.secrets.compare_digest
        calls = []

        def spy(a, b):
            calls.append((type(a), type(b)))
            return real(a, b)
        server = mcp_server.start_in_background(self.cfg)
        token = mcp_server.token_for(self.cfg)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
        try:
            with mock.patch.object(mcp_server.secrets, "compare_digest", side_effect=spy):
                for url, headers in ((f"{base}/mcp/{token}", {}), (f"{base}/mcp", {"Authorization": f"Bearer {token}"})):
                    calls.clear()
                    headers["Content-Type"] = "application/json"
                    with urllib.request.urlopen(urllib.request.Request(url, body, headers)) as r:
                        self.assertEqual(r.status, 200)
                    self.assertEqual(calls, [(bytes, bytes)], url.replace(token, "<token>"))
        finally:
            server.shutdown()


class McpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.cfg = make_config(Path(cls._tmp.name))
        db.connect(cls.cfg.db_path)
        cls.server = mcp_server.start_in_background(cls.cfg)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.token = mcp_server.token_for(cls.cfg)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls._tmp.cleanup()

    def rpc(self, method, params=None, path=None, auth=True):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
        headers = {"Content-Type": "application/json"}
        if auth and path is None:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base + (path or "/mcp"), body, headers)
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req) as r:
                    return json.loads(r.read())
            except urllib.error.URLError as e:
                # Claude Code's Bash sandbox (echo_dev runs this suite there) sometimes refuses
                # the first localhost connects with EPERM right after the server starts.
                # Nothing was sent, so retrying is safe; HTTP errors (401s) still raise.
                if not isinstance(e.reason, PermissionError) or attempt == 4:
                    raise
                time.sleep(0.2)

    def test_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.rpc("tools/list", auth=False)
        self.assertEqual(e.exception.code, 401)

    def test_path_token_works(self):
        out = self.rpc("initialize", {"protocolVersion": "2025-06-18"}, path=f"/mcp/{self.token}")
        self.assertEqual(out["result"]["serverInfo"]["name"], "echo")

    def test_wrong_path_token_of_same_length_is_refused(self):
        wrong = ("A" if self.token[0] != "A" else "B") + self.token[1:]
        for path in (f"/mcp/{wrong}", f"/mcp/{self.token[:-1]}", "/mcp/", f"/mcp/{self.token}/x"):
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as e:
                self.rpc("tools/list", path=path)
            self.assertEqual(e.exception.code, 401)

    def test_non_ascii_credentials_get_401_not_a_handler_error(self):
        import socket
        port = self.server.server_address[1]
        requests = (b"POST /mcp/\xc3\xa9" + self.token.encode() + b" HTTP/1.1\r\n",
                    b"POST /mcp/\xe9t\xe9 HTTP/1.1\r\n",
                    b"POST /mcp HTTP/1.1\r\nAuthorization: Bearer \xe9\r\n")
        for start in requests:
            with self.subTest(request=start):
                with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
                    sock.sendall(start + b"Host: 127.0.0.1\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                    reply = b""
                    while chunk := sock.recv(4096):
                        reply += chunk
                self.assertTrue(reply.startswith(b"HTTP/1.0 401") or reply.startswith(b"HTTP/1.1 401"), reply[:80])

    def test_lookup_tools_are_read_only(self):
        tools = self.rpc("tools/list")["result"]["tools"]
        writes = {"import_echo_image", "start_echo_task", "reply_to_echo_task", "cancel_echo_task", "ask_claude",
                  "remember_for_echo", "review_and_merge_pr", "approve_echo_action",
                  "start_research_first", "reserve_echo_research_children", "hand_off_echo_claims",
                  "authorize_echo_merge", "restart_echo", "confirm_echo_authorization",
                  "steer_echo_task"}
        for t in tools:
            self.assertEqual(t["annotations"]["readOnlyHint"], t["name"] not in writes, t["name"])

    def test_read_page_and_traversal(self):
        ok = self.rpc("tools/call", {"name": "read_echo_page", "arguments": {"page": "product/page"}})
        self.assertIn("hello", ok["result"]["content"][0]["text"])
        bad = self.rpc("tools/call", {"name": "read_echo_page", "arguments": {"page": "../secret"}})
        self.assertTrue(bad["result"]["isError"])

    def call(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return r["isError"], r["content"][0]["text"]

    def test_notes_and_briefing(self):
        self.assertFalse(self.call("remember_for_echo", note="Floor 5 needs its own boss", pin=True)[0])
        err, out = self.call("echo_briefing")
        self.assertFalse(err, out)
        b = json.loads(out)
        self.assertTrue(any("Floor 5 needs its own boss" in n and "pinned" in n for n in b["notes"]))
        for key in ("waiting_on_owner", "in_progress", "recent_results"):
            self.assertIn(key, b)

    def test_memory_search_and_read(self):
        err, out = self.call("search_echo", query="twiggle kit")
        hits = json.loads(out)["claude_memory"]
        self.assertEqual(hits[0]["page"], "memory:force/kit-note")
        self.assertIn("Twiggle kit values", hits[0]["snippet"])
        err, out = self.call("read_echo_page", page="memory:force/kit-note")
        self.assertFalse(err); self.assertIn("saplings heal 2", out)
        self.assertTrue(self.call("read_echo_page", page="memory:force/../../secret")[0])

    def test_ask_claude_waits_for_answer_and_continues(self):
        import threading
        conn = db.connect(self.cfg.db_path)
        conn.execute("DELETE FROM events"); conn.execute("DELETE FROM tasks")
        stop = threading.Event()
        def run_daemon():
            d = Daemon(self.cfg)
            while not stop.is_set():
                d.tick(); time.sleep(0.1)
        th = threading.Thread(target=run_daemon); th.start()
        try:
            err, out = self.call("ask_claude", question="How do saplings work?", about="force")
            self.assertFalse(err, out)
            r = json.loads(out)
            self.assertEqual(r["answer"], "fake work complete")
            conv = r["conversation"]
            t = db.get(conn, conv)
            self.assertEqual((t["source"], t["profile"], t["workspace"]), ("voice-consult", "read_only", "ws"))
            self.assertIn("Consultation", t["objective"])

            # A follow-up resumes the same session and answers under the same number.
            err, out = self.call("ask_claude", question="And thorns?", conversation=conv)
            self.assertFalse(err, out)
            r2 = json.loads(out)
            self.assertEqual((r2["conversation"], r2["answer"]), (conv, "resumed ok"))
            latest = db.latest_in_chain(conn, conv)
            self.assertEqual((latest["parent_id"], latest["resume_session"]), (conv, "fake-session-1"))
            self.assertIn("The owner follows up", latest["objective"])
            self.assertIn("answer", json.loads(self.call("claude_answer", conversation=conv)[1]))

            # Running out of turns triggers a no-tools wrap-up that still answers.
            err, out = self.call("ask_claude", question="MAXTURNS deep dive")
            r3 = json.loads(out)
            self.assertEqual(r3.get("answer"), "resumed ok", out)
            wrap = db.latest_in_chain(conn, r3["conversation"])
            self.assertEqual(wrap["max_turns"], 3)
            self.assertIn("ran out of turns", wrap["objective"])
            self.assertTrue(self.call("ask_claude", question="x", about="nowhere")[0])
            # Harmless extra arguments from voice clients remain tolerated.
            err, out = self.call("ask_claude", question="And roots?", conversation=conv, context="extra")
            self.assertFalse(err, out)
        finally:
            stop.set(); th.join(); conn.close()

    def test_voice_task_tools(self):
        conn = db.connect(self.cfg.db_path)
        conn.execute("DELETE FROM events"); conn.execute("DELETE FROM tasks")
        tools = {t["name"]: t for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertFalse(tools["start_echo_task"]["annotations"]["readOnlyHint"])

        err, out = self.call("start_echo_task", objective="look around", workspace="ws",
                             profile="read_only", agent="fake")
        self.assertFalse(err, out)
        t = db.get(conn, json.loads(out)["queued"])
        self.assertEqual((t["source"], t["max_turns"], t["timeout_seconds"], t["max_attempts"]),
                         ("voice", 7, 99, 2))   # infra retries as from the Mac (default_max_attempts)
        self.assertIn("Requested by voice", t["objective"])

        # Pairs outside [mcp.voice].allowed and unknown agents are refused.
        self.assertTrue(self.call("start_echo_task", objective="x", workspace="ws",
                                  profile="write", agent="fake")[0])
        self.assertTrue(self.call("start_echo_task", objective="x", workspace="ws",
                                  agent="claude")[0])

        # A reply to an unfinished task queues behind it; cancelling stops both.
        err, out = self.call("reply_to_echo_task", id=t["id"], text="more")
        self.assertFalse(err, out)
        q = json.loads(out)
        self.assertEqual(q["steps_ahead"], 1)
        queued = db.get(conn, q["queued"])
        self.assertEqual((queued["depends_on"], queued["resume_session"]), (t["id"], None))
        self.assertFalse(self.call("cancel_echo_task", id=t["id"])[0])
        self.assertEqual(db.get(conn, q["queued"])["status"], "cancel_requested")
        db.update(conn, q["queued"], status="cancelled")
        db.update(conn, t["id"], status="needs_decision", session_id="s-1")
        err, out = self.call("reply_to_echo_task", id=t["id"], text="A, please")
        self.assertFalse(err, out)
        f = db.get(conn, json.loads(out)["queued"])
        self.assertEqual((f["resume_session"], f["parent_id"], f["source"]), ("s-1", t["id"], "voice-reply"))

        # Routing arguments a tool doesn't take are refused, never dropped: nothing is queued.
        count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        err, out = self.call("reply_to_echo_task", id=t["id"], text="now edit it", workspace="dev",
                             profile="dev")
        self.assertTrue(err); self.assertIn("does not take profile, workspace", out)
        self.assertIn("start_echo_task", out)
        err, out = self.call("echo_task", id=t["id"], agent="fake")
        self.assertTrue(err); self.assertIn("does not take agent", out)
        self.assertFalse(self.call("echo_task", id=t["id"], reason="legacy harmless field")[0])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], count)

        # Separate work while another task is active is accepted as its own root.
        db.create_task(conn, objective="w", agent="fake", workspace="ws", profile="read_only",
                       max_attempts=1, timeout_seconds=9)
        err, out = self.call("start_echo_task", objective="x", workspace="ws", agent="fake")
        self.assertFalse(err, out)
        self.assertIsNone(db.get(conn, json.loads(out)["queued"])["parent_id"])
        self.assertTrue(self.call("start_echo_task", objective="x", workspace="ws", agent="fake",
                                  model="opus five")[0])

        # No cap on how many run at once; the daily cap (4 here, the replies above counted) applies.
        err, out = self.call("start_echo_task", objective="d", workspace="ws", agent="fake")
        self.assertTrue(err); self.assertIn("daily voice task limit", out)
        conn.close()


def load_gh_readonly():
    """daemon/bin/echo-gh-readonly as a module (it has no .py suffix)."""
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    path = str(config_mod.GH_READONLY)
    spec = spec_from_loader("echo_gh_readonly", SourceFileLoader("echo_gh_readonly", path))
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GithubReadTests(unittest.TestCase):
    """github_read: read-only gh through daemon/bin/echo-gh-readonly, never raw gh api."""

    ALLOWED = [
        ["auth", "status"], ["auth", "status", "--active"],
        ["repo", "list"], ["repo", "list", "someuser", "--limit", "50", "--visibility", "private"],
        ["repo", "list", "someuser", "-L5", "--json", "name,visibility", "--jq", ".[].name"],
        ["repo", "view", "someuser/game"], ["repo", "view", "someuser/game", "--json", "description"],
        ["repo", "view", "someuser/game", "-b", "dev"],
        ["search", "repos", "user:someuser", "unity", "--limit", "10", "--archived=false"],
        ["api", "repos/someuser/game"], ["api", "/repos/someuser/game/contents/README.md"],
        ["api", "repos/someuser/game/commits?per_page=5", "--jq", ".[].sha"],
        ["api", "user/repos", "--paginate", "--slurp"],
        ["api", "repos/{owner}/{repo}/git/trees/main?recursive=1", "-q", ".tree[].path"],
        ["api", "repos/someuser/game/readme", "-H", "Accept: application/vnd.github.raw+json"],
        ["api", "repos/someuser/game", "--header=X-GitHub-Api-Version: 2022-11-28", "-i"],
        ["repo", "view", "--help"],
    ]
    REFUSED = [
        # Anything that makes gh api send something other than GET.
        ["api", "repos/someuser/game", "-X", "DELETE"],
        ["api", "repos/someuser/game", "-XDELETE"],
        ["api", "repos/someuser/game", "-X", "GET"],          # no method flag at all, even GET
        ["api", "repos/someuser/game", "--method", "PATCH"],
        ["api", "repos/someuser/game", "--method=POST"],
        ["api", "repos/someuser/game/issues", "-f", "title=x"],
        ["api", "repos/someuser/game/issues", "-ftitle=x"],
        ["api", "repos/someuser/game/issues", "-F", "title=x"],
        ["api", "repos/someuser/game/issues", "--field", "title=x"],
        ["api", "repos/someuser/game/issues", "--raw-field=title=x"],
        ["api", "repos/someuser/game/issues", "--input", "body.json"],
        ["api", "repos/someuser/game", "-iX", "DELETE"],      # combined short flags
        ["api", "repos/someuser/game", "-H", "X-HTTP-Method-Override: DELETE"],
        ["api", "graphql"], ["api", "/graphql"], ["api", "GraphQL"],
        ["api", "graphql", "-f", "query=mutation { deleteRepository }"],
        ["api", "https://api.github.com/repos/someuser/game"],
        ["api", "repos/someuser/game", "--hostname", "evil.example"],
        ["api", "repos/someuser/game", "--cache", "1h"], ["api", "repos/someuser/game", "--verbose"],
        ["api", "repos/someuser/game", "-p", "x"],
        ["api", "repos/../../user"], ["api"], ["api", "a", "b"],
        ["api", "repos/someuser/game", "--", "-X", "DELETE"],
        ["api", "repos/someuser/game", "--jq"],                # missing value
        # Token, browser and host escapes.
        ["auth", "status", "-t"], ["auth", "status", "--show-token"],
        ["auth", "status", "--hostname", "x"], ["auth", "token"], ["auth", "login"],
        ["repo", "view", "someuser/game", "--web"], ["repo", "view", "someuser/game", "-w"],
        ["search", "repos", "x", "--web"], ["repo", "list", "--paginate=yes"],
        # Write commands.
        ["repo", "create", "x"], ["repo", "delete", "someuser/game"], ["repo", "edit", "someuser/game"],
        ["repo", "clone", "someuser/game"], ["repo", "fork", "someuser/game"], ["repo", "ls"],
        ["pr", "merge", "1"], ["issue", "create"], ["alias", "set", "x", "api"],
        ["secret", "list"], ["extension", "install", "x"], [],
        ["--repo", "x", "api", "repos/x"],
    ]

    def setUp(self):
        self.gh = load_gh_readonly()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.conn = db.connect(self.cfg.db_path)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_allowlist(self):
        for argv in self.ALLOWED:
            self.assertIsNone(self.gh.check(argv), argv)
        for argv in self.REFUSED:
            self.assertIsNotNone(self.gh.check(argv), argv)

    def test_refusal_exits_126_without_running_gh(self):
        import subprocess
        out = subprocess.run([sys.executable, str(config_mod.GH_READONLY), "api", "repos/x/y",
                              "-X", "DELETE"], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 126)
        self.assertIn("refused", out.stderr)

    def test_gh_path_and_environment_are_fixed(self):
        self.assertTrue(all(p.startswith("/") for p in self.gh.REAL_GH))
        env = self.gh.minimal_env({"HOME": "/h", "GH_TOKEN": "t", "GITHUB_TOKEN": "t",
                                   "GH_HOST": "evil", "GH_DEBUG": "api", "PATH": "/tmp/evil",
                                   "ANTHROPIC_API_KEY": "k"})
        self.assertEqual(env["HOME"], "/h")
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_DEBUG", "ANTHROPIC_API_KEY"):
            self.assertNotIn(k, env)
        self.assertNotIn("/tmp/evil", env["PATH"])

    def _task(self, profile="read_only"):
        tid = db.create_task(self.conn, objective="look at a repo", agent="fake", workspace="ws",
                             profile=profile, max_attempts=1, timeout_seconds=30)
        return db.get(self.conn, tid)

    def test_profile_flag_adds_only_the_wrapper_rule(self):
        from echo_daemon import adapters, context
        ws = self.cfg.workspace("ws")
        t = self._task()
        cmd = adapters.ClaudeAdapter(self.cfg, self.cfg.agent("fake")).build(t, ws)
        self.assertNotIn(config_mod.github_read_rule(), cmd)
        self.assertNotIn(config_mod.github_read_command(), context.build_prompt(self.cfg, t, ws=ws))
        self.cfg.raw["profiles"]["read_only"]["github_read"] = True
        cmd = adapters.ClaudeAdapter(self.cfg, self.cfg.agent("fake")).build(t, ws)
        self.assertIn(config_mod.github_read_rule(), cmd)
        self.assertFalse([c for c in cmd if c.startswith("Bash(gh")])
        self.assertIn(config_mod.github_read_command(), context.build_prompt(self.cfg, t, ws=ws))

    def test_check_flags_raw_gh_api_next_to_github_read(self):
        prof = self.cfg.raw["profiles"]["read_only"]
        prof["github_read"] = True
        prof["claude_allowed"] = ["Read", "Bash(gh api *)"]
        self.assertTrue([p for p in self.cfg.check() if "raw gh api" in p])

    def test_shipped_config_uses_wrapper_not_raw_gh_api(self):
        real = config_mod.load(config_mod.DEFAULT_CONFIG)
        ro = real.profile("read_only")
        self.assertTrue(ro.get("github_read"))
        for name, prof in real.raw["profiles"].items():
            self.assertFalse([r for r in prof.get("claude_allowed", [])
                              if r.startswith("Bash(gh api") or r.startswith("Bash(gh *")], name)
        self.assertFalse(real.profile("wiki_pr").get("github_read"))
        self.assertFalse([p for p in real.check() if "raw gh api" in p])


if __name__ == "__main__":
    unittest.main()
