"""Voice/desktop parity: what the owner can decide at the Mac they can decide by voice.

The three sensitive decisions (an Echo-security approval, the merge of a reviewed code PR,
a daemon restart or update) take a request and then a one-time confirmation bound to the
exact action (voice_auth.py, automerge.authorize, activation.py).

Run from the repo root:  python3 -m unittest discover -s daemon/tests -v
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

DAEMON = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DAEMON))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from echo_daemon import activation, approvals, cli, db, mcp_server, voice_auth  # noqa: E402
from echo_daemon.runner import Daemon  # noqa: E402
from test_daemon import make_config  # noqa: E402

os.environ.pop("ECHO_STATE_DIR", None)
SIGNED = {"committer": {"email": "noreply@github.com"}, "verification": {"verified": True}}
UNSIGNED = {"committer": {"email": "t@t"}, "verification": {"verified": False}}
YES = "yes, go ahead and do that"


class ParityCase(unittest.TestCase):
    """A daemon with a gated profile, the merge pipeline on a fake gh, and its own checkout
    (a clone of a bare origin) to restart from."""

    def setUp(self):
        # These owner-flow fixtures use only their temporary daemon/checkout.
        # Do not let the enclosing test runner's agent marker change the actor.
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop('ECHO_TASK_ID', None)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.origin, self.repo = self.tmp / "origin.git", self.tmp / "ws"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=self.tmp)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@t")
        self.git("config", "user.name", "t")
        (self.repo / "daemon").mkdir()
        (self.repo / "daemon" / "code.py").write_text("v1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "-u", "origin", "main")
        self.gh_state = self.tmp / "gh.json"
        self.gh_state.write_text(json.dumps({"commit_default": SIGNED}))
        os.environ["FAKE_GH_STATE"] = str(self.gh_state)
        r = self.cfg.raw
        r["daemon"]["repo"] = str(self.repo)
        r["automerge"] = {
            "enabled": True, "gh": str(DAEMON / "tests" / "fake_gh.py"), "workspace": "ws",
            "author_profiles": ["reader"], "eligible_paths": ["wiki/"], "eligible_new_paths": ["raw/"],
            "reviewer_for": {"fake": "fake"}, "review_profile": "read_only", "review_skill": "demo",
            "max_rounds": 2, "poll_seconds": 0, "review_before_authorization": True,
            "review_exempt_paths": ["daemon/*.md"], "boundary_paths": ["daemon/echo_daemon/voice_auth.py"],
            "required_checks": ["review"]}
        r["approvals"] = {
            "mac_dialog": False, "voice_categories": ["vcs", "echo_security"],
            "voice_confirm_categories": ["echo_security"],
            "categories": {
                "vcs": {"summary": "check-ins"},
                "server": {"summary": "servers"},
                "echo_security": {"summary": "echo", "watch": [str(self.repo / "daemon") + "/**"]}}}
        r["profiles"]["dev"] = {"description": "parity", "approvals": True,
                                "claude_permission_mode": "bypassPermissions", "claude_allowed": []}
        r["workspaces"]["dev"] = {"path": str(self.repo), "lock": "dev", "allowed_profiles": ["dev"],
                                  "skill_dirs": [], "read_first": [], "extra_dirs": [], "rules": "test"}
        self.v = r["mcp"]["voice"]
        self.v.update(allowed=["ws:read_only", "dev:dev"], max_active=5, confirm_min_seconds=0)
        self.v.pop("max_per_day", None)
        self.d = Daemon(self.cfg)
        self.conn = self.d.conn
        self.d.automerge.fetch = lambda info: None
        self.d.automerge.changed_files = lambda info: [
            (s, p) for p, s in json.loads(self.gh_state.read_text())["changes"]]
        self.tools = mcp_server.Tools(self.cfg)

    def tearDown(self):
        for r in self.d.running.values():
            try:
                os.killpg(r.pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        os.environ.pop("FAKE_GH_STATE", None)
        os.environ.pop("ECHO_TASK_ID", None)
        self.conn.close()
        self._tmp.cleanup()

    # ---- helpers -------------------------------------------------------
    def git(self, *a, cwd=None):
        return subprocess.run(["git", *a], cwd=cwd or self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def gh(self):
        return json.loads(self.gh_state.read_text())

    def set_gh(self, **fields):
        self.gh_state.write_text(json.dumps({**self.gh(), **fields}))

    def run_until(self, tid, statuses=db.TERMINAL, daemon=None, limit=30):
        d = daemon or self.d
        end = time.time() + limit
        while time.time() < end:
            d.tick()
            t = db.get(d.conn, tid)
            if t["status"] in statuses:
                return t
            time.sleep(0.05)
        self.fail(f"task {tid} stuck in {db.get(d.conn, tid)['status']}")

    def notes(self):
        return [n["text"] for n in db.recent_notes(self.conn)]

    def ask(self, tool, **args):
        """A first step: must ask for confirmation, and return the request."""
        out = json.loads(getattr(self.tools, tool)(**args))
        self.assertTrue(out.get("confirmation_required"), out)
        return out

    def confirm(self, out, words=YES):
        return json.loads(self.tools.confirm_echo_authorization(out["confirmation"], words))

    def approval(self, category="echo_security"):
        tid = db.create_task(self.conn, objective=f"NEEDAPPROVAL[{category}]", agent="fake", workspace="dev",
                             profile="dev", max_attempts=1, timeout_seconds=30)
        self.run_until(tid)
        return next(a for a in approvals.pending(self.conn) if a["task_id"] == tid)


class ConfirmationTests(ParityCase):
    """An Echo-security approval by voice: asked for, read back, then confirmed once."""

    def test_security_approval_needs_the_request_then_the_owners_yes(self):
        a = self.approval()
        listed = json.loads(self.tools.echo_approvals())["waiting"][0]
        self.assertEqual((listed["voice_can_approve"], listed.get("needs_confirmation")), (True, True))
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        self.assertIn(f"request number {a['id']}", out["read_to_owner"])
        self.assertIn("do the echo_security thing", out["read_to_owner"])
        self.assertIn("can NOT be undone", out["read_to_owner"])
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "pending")   # asking approves nothing
        done = self.confirm(out, "Yes, approve that one.")
        a = approvals.get(self.conn, a["id"])
        self.assertEqual((a["status"], a["decided_by"], a["step_task"]), ("approved", "voice", done["resumes_as_task"]))
        step = db.get(self.conn, done["resumes_as_task"])
        self.assertEqual((step["source"], step["approval_id"]), ("approval-voice", a["id"]))
        self.assertEqual(approvals.unlocked_for(self.conn, step), ["echo_security"])
        note = next(n for n in self.notes() if n.startswith("Authorized by voice"))
        self.assertIn("Yes, approve that one.", note)
        self.assertIn(f"approval #{a['id']} (echo_security)", note)

    def test_other_voice_categories_still_take_one_call(self):
        a = self.approval("vcs")
        out = json.loads(self.tools.approve_echo_action(a["id"], "vcs", "approve"))
        self.assertEqual(out["decision"], "approve")
        self.assertNotIn("confirmation", out)
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "approved")

    def test_a_category_left_out_of_voice_categories_stays_at_the_mac(self):
        a = self.approval("server")
        with self.assertRaisesRegex(ValueError, "at the Mac"):
            self.tools.approve_echo_action(a["id"], "server", "approve")
        self.tools.approve_echo_action(a["id"], "server", "deny", reason="no")     # denying is always allowed
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "denied")

    def test_wrong_category_read_back_is_refused_before_any_request(self):
        a = self.approval()
        with self.assertRaisesRegex(ValueError, "is for 'echo_security'"):
            self.tools.approve_echo_action(a["id"], "vcs", "approve")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM voice_confirmations").fetchone()[0], 0)

    def test_a_confirmation_works_once(self):
        a = self.approval()
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        self.confirm(out)
        with self.assertRaisesRegex(ValueError, "already used"):
            self.confirm(out)                       # a replayed call finds nothing to spend
        b = self.approval()                         # and a code never carries over to another request
        with self.assertRaisesRegex(ValueError, "already used"):
            self.confirm(out)
        self.assertEqual(approvals.get(self.conn, b["id"])["status"], "pending")

    def test_expired_unknown_and_wordless_confirmations_are_refused(self):
        a = self.approval()
        self.v["confirm_seconds"] = 0
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        with self.assertRaisesRegex(ValueError, "expired"):
            self.confirm(out)
        self.v["confirm_seconds"] = 300
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.tools.confirm_echo_authorization("not-a-code", YES)
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        with self.assertRaisesRegex(ValueError, "owner's words are missing"):
            self.confirm(out, "   ")               # silence is not approval
        with self.assertRaisesRegex(ValueError, "already used"):
            self.confirm(out)                       # ... and that attempt spent the code
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "pending")
        rows = [r["status"] for r in self.conn.execute("SELECT status FROM voice_confirmations ORDER BY id")]
        self.assertEqual(rows, ["expired", "refused"])

    def test_confirming_at_once_is_refused_and_spends_the_code(self):
        a = self.approval()
        self.v["confirm_min_seconds"] = 30
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        with self.assertRaisesRegex(ValueError, "too soon"):
            self.confirm(out)                       # nobody was asked in that time
        self.conn.execute("UPDATE voice_confirmations SET created_at = created_at - 60")
        with self.assertRaisesRegex(ValueError, "already used"):
            self.confirm(out)
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "pending")
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        self.conn.execute("UPDATE voice_confirmations SET created_at = created_at - 31 WHERE status='pending'")
        self.confirm(out)                           # asked, then answered after a real pause
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "approved")

    def test_a_new_request_replaces_the_old_one_and_requests_are_limited(self):
        a = self.approval()
        first = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        second = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        self.assertNotEqual(first["confirmation"], second["confirmation"])
        with self.assertRaisesRegex(ValueError, "replaced by a newer request"):
            self.confirm(first)
        self.v["confirm_requests"] = 3
        self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        with self.assertRaisesRegex(ValueError, "3 confirmation requests"):
            self.tools.approve_echo_action(a["id"], "echo_security", "approve")
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "pending")

    def test_a_request_decided_at_the_mac_meanwhile_cannot_be_confirmed(self):
        a = self.approval()
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        approvals.decide(self.cfg, self.conn, a["id"], False, source="cli", reason="changed my mind")
        with self.assertRaisesRegex(ValueError, "already decided"):
            self.confirm(out)
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "denied")
        self.assertFalse([n for n in self.notes() if n.startswith("Authorized by voice")])

    def test_no_path_approves_a_confirm_category_by_voice_without_the_confirmation(self):
        a = self.approval()
        with self.assertRaisesRegex(ValueError, "confirmation of this exact request"):
            approvals.decide(self.cfg, self.conn, a["id"], True, source="voice", category="echo_security")
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "pending")
        step = approvals.decide(self.cfg, self.conn, a["id"], True, source="cli")   # the Mac is unchanged
        self.assertTrue(step)

    def test_codes_are_stored_hashed_and_the_request_is_fingerprinted(self):
        a = self.approval()
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        row = self.conn.execute("SELECT * FROM voice_confirmations").fetchone()
        self.assertNotIn(out["confirmation"], json.dumps(dict(row)))
        self.assertEqual((row["kind"], row["target"]), ("approval", f"approval:{a['id']}"))
        # the same code can't approve a request whose content differs from what was read out
        self.conn.execute("UPDATE approvals SET action='something else entirely' WHERE id=?", (a["id"],))
        with self.assertRaisesRegex(ValueError, "changed or was already decided"):
            self.confirm(out)
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "pending")

    def test_voice_turned_off_refuses_every_step(self):
        a = self.approval()
        out = self.ask("approve_echo_action", id=a["id"], category="echo_security", decision="approve")
        self.v["enabled"] = False
        for call in (lambda: self.confirm(out), lambda: self.tools.restart_echo(),
                     lambda: self.tools.authorize_echo_merge(7)):
            with self.assertRaisesRegex(ValueError, "turned off"):
                call()

    def test_the_endpoint_offers_the_tools_and_says_how_to_use_them(self):
        names = {t["name"] for t in mcp_server.TOOLS}
        self.assertLessEqual({"authorize_echo_merge", "restart_echo", "confirm_echo_authorization"}, names)
        self.assertIn("confirm_echo_authorization", mcp_server.INSTRUCTIONS)
        self.assertNotIn("must OK the merge at the Mac", mcp_server.INSTRUCTIONS)
        a = self.approval()
        reply = mcp_server.handle_rpc(self.tools, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "approve_echo_action", "arguments": {"id": a["id"], "category": "echo_security",
                                                         "decision": "approve", "reason": "voice client extra"}}})
        self.assertFalse(reply["result"]["isError"], reply)
        out = json.loads(reply["result"]["content"][0]["text"])
        self.assertTrue(out["confirmation_required"])
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "pending")
        missing_words = mcp_server.handle_rpc(self.tools, {"id": 2, "method": "tools/call", "params": {
            "name": "confirm_echo_authorization", "arguments": {"confirmation": out["confirmation"],
                                                                "reason": YES}}})
        self.assertTrue(missing_words["result"]["isError"])
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "pending")
        reply = mcp_server.handle_rpc(self.tools, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "confirm_echo_authorization", "arguments": {"confirmation": out["confirmation"],
                                                                "owner_words": YES, "context": "voice extra"}}})
        self.assertFalse(reply["result"]["isError"], reply)
        self.assertEqual(approvals.get(self.conn, a["id"])["status"], "approved")

    def test_voice_tasks_get_the_macs_retries_and_questions_keep_one(self):
        t = db.get(self.conn, json.loads(self.tools.start_echo_task("look", workspace="ws", agent="fake"))["queued"])
        self.assertEqual(t["max_attempts"], self.cfg.daemon["default_max_attempts"])
        self.v["consult_wait_seconds"] = 0
        conv = json.loads(self.tools.ask_claude("what is up?"))["conversation"]
        self.assertEqual(db.get(self.conn, conv)["max_attempts"], 1)

    def test_shipped_config_gives_voice_every_category_with_security_confirmed(self):
        real = tomllib.loads((DAEMON / "config" / "echo.toml").read_text())
        ap = real["approvals"]
        self.assertEqual(set(ap["voice_categories"]), set(ap["categories"]))
        self.assertEqual(ap["voice_confirm_categories"], ["echo_security"])
        self.assertIn("Bash(*echoctl restart*)", real["profiles"]["force_dev"]["claude_disallowed"])
        for key, default in voice_auth.DEFAULTS.items():
            self.assertEqual(real["mcp"]["voice"][key], default, key)
        self.assertGreaterEqual(real["mcp"]["voice"]["confirm_min_seconds"], 3)


class MergeAuthorizationTests(ParityCase):
    """Authorizing the merge of a reviewed code PR by voice, bound to the reviewed commit."""

    def pr(self, head="abc123", checks=("SUCCESS",), title="Add a thing (needs owner OK)", path="daemon/x.py"):
        self.set_gh(changes=[[path, "M"]], prs={"7": {
            "number": 7, "title": title, "state": "OPEN", "headRefName": "feat/x", "headRefOid": head,
            "baseRefName": "main", "baseRefOid": "base99", "isCrossRepository": False,
            "mergeable": "MERGEABLE", "url": "u", "files": [{"path": "daemon/x.py"}],
            "statusCheckRollup": [{"__typename": "CheckRun", "name": "review", "status": "COMPLETED",
                                   "conclusion": c} for c in checks]}})

    def move(self, **fields):
        st = self.gh()
        st["prs"]["7"].update(fields)
        self.gh_state.write_text(json.dumps(st))

    def merge_row(self):
        return self.conn.execute("SELECT * FROM merges WHERE pr=7 ORDER BY id DESC LIMIT 1").fetchone()

    def tick_until(self, state, limit=30):
        end = time.time() + limit
        while time.time() < end:
            self.d.tick()
            m = self.merge_row()
            if m and m["state"] == state:
                return m
            time.sleep(0.05)
        self.fail(f"PR stuck in {m and m['state']}, wanted {state}")

    def reviewed(self, **kw):
        self.pr(**kw)
        self.d.automerge.request(7, author_agent="fake")
        return self.tick_until("authorization")

    def test_reviewed_code_pr_merges_after_the_owners_confirmed_yes(self):
        m = self.reviewed()
        self.assertNotIn("merged", self.gh())
        brief = json.loads(self.tools.echo_briefing())["pull_requests"][0]
        self.assertEqual((brief["state"], brief["reviewed_commit"]), ("authorization", "abc123"))
        self.assertIn("authorize_echo_merge", brief["awaiting_owner_authorization"])
        self.assertIn("reviewed and approved", brief["awaiting_owner_authorization"])
        out = self.ask("authorize_echo_merge", pr=7)
        for part in ("pull request 7", "Add a thing", "into main", "abc123", f"task {m['review_task']}"):
            self.assertIn(part, out["read_to_owner"])
        self.d.tick()
        self.assertEqual(self.merge_row()["state"], "authorization")       # asking authorizes nothing
        done = self.confirm(out, "Yes, merge it.")
        self.assertEqual((done["state"], done["authorized_commit"]), ("checks", "abc123"))
        m = self.tick_until("merged")
        self.assertEqual((m["owner_approved"], m["authorized_head"], m["authorized_base"]), (1, "abc123", "main"))
        self.assertEqual(self.gh()["merged"], [7])
        self.assertEqual(self.gh()["subjects"], ["Add a thing (#7)"])
        note = next(n for n in self.notes() if n.startswith("Authorized by voice"))
        self.assertIn("merge of PR #7", note)
        self.assertIn("Yes, merge it.", note)

    def test_a_pr_exempt_from_review_is_read_out_as_unreviewed(self):
        """Review tiers: a change to exempt files only (docs, tests) skips the model review but,
        outside the wiki, still needs the owner. The owner must hear that nobody reviewed it."""
        self.pr(path="daemon/README.md", title="Fix a README typo (needs owner OK)")
        self.d.automerge.request(7, author_agent="fake")
        m = self.tick_until("authorization")
        self.assertIsNone(m["review_task"])
        entry = json.loads(self.tools.echo_briefing())["pull_requests"][0]
        brief = entry["awaiting_owner_authorization"]
        self.assertIn("not reviewed", brief)
        self.assertNotIn("approved", brief)
        self.assertIn("Not reviewed", entry["why"])
        self.assertNotIn("review complete", entry["why"])
        out = self.ask("authorize_echo_merge", pr=7)
        self.assertIn("No independent review ran for commit abc123", out["read_to_owner"])
        self.assertIn("exempt from review", out["read_to_owner"])
        self.assertNotIn("approved commit", out["read_to_owner"])
        self.move(statusCheckRollup=[{"name": "review", "status": "IN_PROGRESS"}])   # the merge has to wait
        self.confirm(out)
        self.d.tick()
        self.assertEqual((self.merge_row()["state"], self.merge_row()["authorized_head"]), ("checks", "abc123"))
        # Its base is tracked too: a new base commit drops the authorization, as for a reviewed PR.
        self.move(baseRefOid="base00")
        self.d.tick()
        m = self.tick_until("authorization")
        self.assertEqual((m["owner_approved"], m["authorized_head"], m["authorized_base"]), (0, None, None))
        self.assertNotIn("merged", self.gh())
        out = self.ask("authorize_echo_merge", pr=7)
        self.move(baseRefOid="base11")                    # ... and before the confirmation it is refused
        with self.assertRaisesRegex(ValueError, "no longer open at the reviewed commit abc123 into main"):
            self.confirm(out)
        self.move(baseRefOid="base00", statusCheckRollup=[
            {"name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"}])
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        self.assertEqual(self.tick_until("merged")["review_task"], None)
        self.assertTrue(any("review-exempt changes only" in n for n in self.notes()))

    def test_voice_can_allow_the_extra_review_round_the_mac_can(self):
        from echo_daemon.automerge import AutoMerge
        self.reviewed()
        mid = self.merge_row()["id"]
        with mock.patch.object(AutoMerge, "request", return_value=mid) as request:
            self.tools.review_and_merge_pr(7, author="fake", extra_round=True)
            self.tools.review_and_merge_pr(7)
        self.assertEqual([c.kwargs["extra_round"] for c in request.call_args_list], [True, False])
        props = next(t for t in mcp_server.TOOLS if t["name"] == "review_and_merge_pr")["inputSchema"]["properties"]
        self.assertIn("extra_round", props)

    def test_authorization_and_restart_code_gets_the_boundary_review(self):
        real = tomllib.loads((DAEMON / "config" / "echo.toml").read_text())["automerge"]
        for module in ("voice_auth.py", "activation.py", "mcp_server.py", "automerge.py", "approvals.py"):
            self.assertIn(f"daemon/echo_daemon/{module}", real["boundary_paths"])
        self.assertEqual(self.d.automerge._tier(["daemon/echo_daemon/voice_auth.py"]), "boundary")

    def test_only_a_reviewed_pr_can_be_authorized(self):
        self.pr()
        with self.assertRaisesRegex(ValueError, "hasn't been through Echo's review"):
            self.tools.authorize_echo_merge(7)
        self.d.automerge.request(7, author_agent="fake")
        with self.assertRaisesRegex(ValueError, "still being reviewed"):
            self.tools.authorize_echo_merge(7)                              # no authorization in advance by voice
        self.tick_until("authorization")
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        with self.assertRaisesRegex(ValueError, "already authorized"):
            self.tools.authorize_echo_merge(7)
        self.tick_until("merged")
        with self.assertRaisesRegex(ValueError, "already merged"):
            self.tools.authorize_echo_merge(7)

    def test_pr_that_moved_before_the_confirmation_is_not_authorized(self):
        self.reviewed()
        out = self.ask("authorize_echo_merge", pr=7)
        self.move(headRefOid="def456")              # new commits after it was read out
        with self.assertRaisesRegex(ValueError, "no longer open at the reviewed commit abc123 into main"):
            self.confirm(out)
        m = self.merge_row()
        self.assertEqual((m["owner_approved"], m["authorized_head"]), (0, None))
        self.assertNotIn("merged", self.gh())
        self.assertFalse([n for n in self.notes() if n.startswith("Authorized by voice")])

    def test_pr_retargeted_before_the_confirmation_is_not_authorized(self):
        self.reviewed()
        for change in ({"baseRefName": "release"}, {"baseRefOid": "base00"}):
            out = self.ask("authorize_echo_merge", pr=7)             # read out: commit abc123 into main
            self.move(**change)
            with self.assertRaisesRegex(ValueError, "no longer open at the reviewed commit abc123 into main"):
                self.confirm(out)
            m = self.merge_row()
            self.assertEqual((m["owner_approved"], m["authorized_head"], m["authorized_base"]), (0, None, None))
            self.move(baseRefName="main", baseRefOid="base99")
        self.assertNotIn("merged", self.gh())

    def test_authorization_does_not_carry_over_to_another_target_branch(self):
        self.reviewed()
        self.move(statusCheckRollup=[{"name": "review", "status": "IN_PROGRESS"}])   # merge has to wait
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        self.d.tick()
        m = self.merge_row()
        self.assertEqual((m["state"], m["authorized_head"], m["authorized_base"]), ("checks", "abc123", "main"))
        self.move(baseRefName="release", statusCheckRollup=[
            {"name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"}])  # same commit, new target
        m = self.tick_until("authorization")        # re-reviewed against the new target, then waits again
        self.assertEqual((m["base_ref"], m["owner_approved"], m["authorized_head"], m["authorized_base"], m["round"]),
                         ("release", 0, None, None, 2))
        self.assertNotIn("merged", self.gh())
        self.assertTrue(any("authorized abc123 into main, now abc123 into release" in n for n in self.notes()))
        out = self.ask("authorize_echo_merge", pr=7)
        self.assertIn("into release", out["read_to_owner"])           # the owner hears the real target
        self.confirm(out)
        self.assertEqual(self.tick_until("merged")["authorized_base"], "release")

    def test_pr_re_reviewed_before_the_confirmation_is_not_authorized(self):
        m = self.reviewed()
        out = self.ask("authorize_echo_merge", pr=7)
        self.conn.execute("UPDATE merges SET review_task=? WHERE id=?", (m["review_task"] + 100, m["id"]))
        with self.assertRaisesRegex(ValueError, "changed or was re-reviewed"):
            self.confirm(out)
        self.assertEqual(self.merge_row()["owner_approved"], 0)

    def test_authorization_does_not_carry_over_to_commits_pushed_afterwards(self):
        self.reviewed(checks=("SUCCESS",))
        self.move(statusCheckRollup=[{"name": "review", "status": "IN_PROGRESS"}])   # merge has to wait
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        self.d.tick()
        self.assertEqual((self.merge_row()["state"], self.merge_row()["authorized_head"]), ("checks", "abc123"))
        self.move(headRefOid="def456", statusCheckRollup=[
            {"name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"}])
        m = self.tick_until("authorization")        # re-reviewed at the new commit, then waits again
        self.assertEqual((m["head_sha"], m["owner_approved"], m["authorized_head"], m["round"]),
                         ("def456", 0, None, 2))
        self.assertNotIn("merged", self.gh())
        self.assertTrue(any("authorization no longer applies" in n for n in self.notes()))
        self.confirm(self.ask("authorize_echo_merge", pr=7))                # a fresh yes for the new commit
        self.assertEqual(self.tick_until("merged")["authorized_head"], "def456")

    def test_the_macs_flag_still_covers_whatever_is_reviewed(self):
        m = self.reviewed()
        self.d.automerge.request(7, owner_approved=True, author_agent="fake")   # echoctl automerge 7 --owner-approved
        m = self.merge_row()
        self.assertEqual((m["owner_approved"], m["authorized_head"], m["authorized_base"], m["state"]),
                         (1, None, None, "checks"))
        self.move(headRefOid="def456")
        m = self.tick_until("merged")               # approved in advance: re-reviewed, then merged
        self.assertEqual((m["head_sha"], m["round"]), ("def456", 2))

    def test_authorize_is_refused_unless_everything_matches_the_stored_run(self):
        m = self.reviewed()
        am = self.d.automerge
        right = dict(run=m["id"], review_task=m["review_task"], base_sha="base99")
        for head, base, wrong, want in (
                ("def456", "main", {}, "no longer waiting for authorization at commit def456"),
                ("abc123", "release", {}, "no longer waiting for authorization at commit abc123 into release"),
                ("abc123", "main", {"run": m["id"] + 1}, "no longer waiting"),
                ("abc123", "main", {"review_task": m["review_task"] + 1}, "no longer waiting"),
                ("abc123", "main", {"base_sha": "base00"}, "no longer waiting"),
                ("abc123", "main", {"base_sha": None}, "no longer waiting")):
            with self.assertRaisesRegex(ValueError, want):
                am.authorize(7, head, base, "voice", **{**right, **wrong})
            self.assertEqual(self.merge_row()["owner_approved"], 0)
        am._set(self.merge_row(), state="reviewing")
        with self.assertRaisesRegex(ValueError, "no longer waiting"):
            am.authorize(7, "abc123", "main", "voice", **right)
        am._set(self.merge_row(), state="authorization")
        done = am.authorize(7, "abc123", "main", "voice", **right)
        self.assertEqual((done["authorized_head"], done["authorized_base"], done["authorized_base_sha"]),
                         ("abc123", "main", "base99"))

    def test_a_poll_that_re_admits_the_pr_during_the_confirmation_is_not_authorized(self):
        """Review #264: the confirmation is validated, then a poll re-admits the same commit and
        branch against another base before authorize() runs. The older yes must not cover it."""
        from echo_daemon.automerge import AutoMerge
        self.pr(path="daemon/README.md")                 # exempt: its base lives in the checks snapshot
        self.d.automerge.request(7, author_agent="fake")
        m = self.tick_until("authorization")
        out = self.ask("authorize_echo_merge", pr=7)
        real = AutoMerge.pr_info

        def then_a_poll(am, ref):
            info = real(am, ref)                         # what the confirmation sees: still base99
            checks = dict(json.loads(self.merge_row()["checks_json"]), base="base00")
            self.conn.execute("UPDATE merges SET checks_json=? WHERE id=?", (json.dumps(checks), m["id"]))
            return info
        with mock.patch.object(AutoMerge, "pr_info", then_a_poll):
            with self.assertRaisesRegex(ValueError, "no longer waiting for authorization"):
                self.confirm(out)
        row = self.merge_row()
        self.assertEqual((row["state"], row["owner_approved"], row["authorized_head"]), ("authorization", 0, None))
        self.assertFalse([n for n in self.notes() if n.startswith("Authorized by voice")])

    def test_a_pr_that_changes_while_its_merge_is_being_checked_is_not_merged(self):
        """Review #265: the PR is read at the start of the merge attempt, and `gh pr merge` only
        pins the head commit. A retarget or a new base after that first read must not merge."""
        from echo_daemon.automerge import AutoMerge
        real = AutoMerge.pr_info
        for change in ({"baseRefName": "release", "baseRefOid": "release00"}, {"baseRefOid": "base00"}):
            self.gh_state.write_text(json.dumps({"commit_default": SIGNED}))
            self.conn.execute("DELETE FROM merges")
            self.conn.execute("DELETE FROM voice_confirmations")
            self.reviewed()
            self.confirm(self.ask("authorize_echo_merge", pr=7))     # commit abc123 into main, base99
            reads = []

            def changes_after_the_first_read(am, ref, change=change):
                info = real(am, ref)
                reads.append(info["baseRefOid"])
                if len(reads) == 1:
                    self.move(**change)
                return info
            with mock.patch.object(AutoMerge, "pr_info", changes_after_the_first_read):
                self.d.automerge._try_merge(self.merge_row())
            self.assertEqual(len(reads), 2, change)                  # read again just before merging
            self.assertNotIn("merged", self.gh())
            self.assertEqual(self.merge_row()["state"], "checks")
            m = self.tick_until("authorization")                     # next poll: dropped, re-reviewed, waits
            self.assertEqual((m["owner_approved"], m["authorized_head"], m["authorized_base_sha"]), (0, None, None))
            self.assertNotIn("merged", self.gh())

    def test_a_pr_edited_in_the_instant_before_the_merge_is_never_reported_as_the_authorized_merge(self):
        """Review #276: GitHub's merge pins the head only, so an edit after Echo's last read
        still merges. Echo reads back what GitHub recorded and raises it as a security event."""
        from echo_daemon.automerge import AutoMerge
        real_gh = AutoMerge.gh
        for change, landed in (({"baseRefName": "release", "baseRefOid": "release00"}, "into release (base release)"),
                               ({"baseRefOid": "base00"}, "into main (base base00)")):
            for authorized in (True, False):
                self.gh_state.write_text(json.dumps({"commit_default": SIGNED}))
                self.conn.execute("DELETE FROM merges")
                self.conn.execute("DELETE FROM notes")
                self.conn.execute("DELETE FROM voice_confirmations")
                self.reviewed()
                if authorized:
                    self.confirm(self.ask("authorize_echo_merge", pr=7))     # abc123 into main, base99
                else:
                    self.d.automerge.request(7, owner_approved=True, author_agent="fake")   # the Mac's flag
                reads = []

                def edited_after_the_last_read(am, *args, change=change):
                    if args[:2] == ("pr", "view"):
                        reads.append(1)
                    if args[:2] == ("pr", "merge"):
                        self.move(**change)              # after both reads, before the mutation
                    return real_gh(am, *args)
                with mock.patch.object(AutoMerge, "gh", edited_after_the_last_read), \
                        mock.patch("echo_daemon.automerge.AutoMerge._notify") as notify:
                    self.d.automerge._try_merge(self.merge_row())
                self.assertEqual(len(reads), 3, change)                      # before, just before, after
                self.assertEqual(self.gh()["merged"], [7])                   # GitHub did merge it
                row = self.merge_row()
                self.assertEqual(row["state"], "needs_owner", change)        # never "merged"
                self.assertIn("WAS MERGED, but not as it was reviewed", row["detail"])
                self.assertIn(landed, row["detail"])
                self.assertIn("commit abc123 into main (base base99)", row["detail"])
                self.assertFalse([n for n in self.notes() if n.startswith("Auto-merged")])
                alarm = self.conn.execute("SELECT text, pinned FROM notes WHERE text LIKE 'SECURITY:%'").fetchall()
                self.assertEqual([(a["pinned"]) for a in alarm], [1])
                self.assertIn("NOT as authorized", notify.call_args[0][0])
                self.d.tick()                                                # nothing picks it up again
                self.assertEqual(self.merge_row()["state"], "needs_owner")

    def test_a_merge_echo_cannot_read_back_is_not_reported_as_done(self):
        from echo_daemon.automerge import AutoMerge
        self.reviewed()
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        real_gh, merged = AutoMerge.gh, []

        def unreadable_after_the_merge(am, *args):
            if args[:2] == ("pr", "view") and merged:
                raise RuntimeError("gh: connection reset")
            if args[:2] == ("pr", "merge"):
                merged.append(1)
            return real_gh(am, *args)
        with mock.patch.object(AutoMerge, "gh", unreadable_after_the_merge), \
                mock.patch("echo_daemon.automerge.time.sleep"), \
                mock.patch("echo_daemon.automerge.AutoMerge._notify"):
            self.d.automerge._try_merge(self.merge_row())
        row = self.merge_row()
        self.assertEqual(row["state"], "checks")                         # not done, and not dropped
        self.assertIn("couldn't read back what it recorded", row["detail"])
        self.assertEqual(json.loads(row["merging"])["baseRefName"], "main")
        self.assertFalse([n for n in self.notes() if n.startswith("Auto-merged")])
        self.assertEqual(self.tick_until("merged")["merging"], None)     # GitHub answers again: confirmed
        self.assertTrue([n for n in self.notes() if n.startswith("Auto-merged")])

    def test_a_merge_sent_before_echo_stopped_is_still_judged_as_it_was_checked(self):
        """Review #279 / task #287: the PR is edited after the final read, GitHub merges it, and
        Echo never sees the reply (it stops, or the response is lost). The next poll found a
        merged PR and called it 'merged outside Echo', with no alarm. What was sent is now
        written down first, and the outcome is judged against it whenever it is seen."""
        from echo_daemon.automerge import AutoMerge
        real_gh = AutoMerge.gh

        class Stopped(BaseException):        # the process dies: nothing after the merge runs
            pass
        cases = (({"baseRefName": "release", "baseRefOid": "release00"}, Stopped, "into release"),
                 ({"baseRefOid": "base00"}, RuntimeError, "into main (base base00)"),   # a lost reply
                 ({}, Stopped, None), ({}, RuntimeError, None))                         # nothing edited
        for change, failure, landed in cases:
            self.gh_state.write_text(json.dumps({"commit_default": SIGNED}))
            for table in ("merges", "notes", "voice_confirmations"):
                self.conn.execute(f"DELETE FROM {table}")
            self.reviewed()
            self.confirm(self.ask("authorize_echo_merge", pr=7))

            def merged_but_never_answered(am, *args, change=change, failure=failure):
                out = real_gh(am, *args)
                if args[:2] == ("pr", "merge"):
                    self.move(**change)
                    raise failure("no reply")
                return out
            with mock.patch.object(AutoMerge, "gh", merged_but_never_answered):
                with self.assertRaises(failure):
                    self.d.automerge._try_merge(self.merge_row())
            row = self.merge_row()
            self.assertEqual((row["state"], self.gh()["merged"]), ("checks", [7]))
            self.assertEqual(json.loads(row["merging"]),
                             {"headRefOid": "abc123", "baseRefName": "main", "baseRefOid": "base99"})
            fresh = Daemon(self.cfg)                                     # Echo starts again
            self.addCleanup(fresh.conn.close)
            with mock.patch("echo_daemon.automerge.AutoMerge._notify") as notify:
                fresh.automerge._try_merge(fresh.automerge._get(row["id"]))
            row = self.merge_row()
            alarms = self.conn.execute("SELECT text FROM notes WHERE text LIKE 'SECURITY:%' AND pinned=1").fetchall()
            if landed:
                self.assertEqual(row["state"], "needs_owner", change)
                self.assertIn(landed, row["detail"])
                self.assertEqual(len(alarms), 1)
                self.assertIn("NOT as authorized", notify.call_args[0][0])
                self.assertFalse([n for n in self.notes() if n.startswith("Auto-merged")])
            else:
                self.assertEqual((row["state"], row["detail"] or ""), ("merged", row["detail"] or ""))
                self.assertNotIn("outside Echo", row["detail"] or "")
                self.assertEqual(alarms, [])
                self.assertTrue([n for n in self.notes() if n.startswith("Auto-merged")])
            self.assertIsNone(row["merging"])

    def test_an_open_answer_does_not_make_echo_forget_a_merge_it_sent(self):
        """Review #322: after a lost reply, GitHub first still answers OPEN (a stale read), then
        MERGED into another target. The OPEN answer used to drop the note of what was sent, and
        the next poll called it 'merged outside Echo'. The note now stays until the outcome is
        certain, and a MERGED answer at either read is judged against it."""
        from echo_daemon.automerge import AutoMerge
        real_gh, real_info = AutoMerge.gh, AutoMerge.pr_info
        for exempt in (False, True):
            for change in ({"baseRefName": "release", "baseRefOid": "release00"}, {"baseRefOid": "base00"}):
                self.gh_state.write_text(json.dumps({"commit_default": SIGNED}))
                for table in ("merges", "notes", "voice_confirmations"):
                    self.conn.execute(f"DELETE FROM {table}")
                if exempt:
                    self.pr(path="daemon/README.md")
                    self.d.automerge.request(7, author_agent="fake")
                    self.tick_until("authorization")
                else:
                    self.reviewed()
                self.confirm(self.ask("authorize_echo_merge", pr=7))

                def lost_reply(am, *args, change=change):
                    out = real_gh(am, *args)
                    if args[:2] == ("pr", "merge"):
                        self.move(**change)
                        raise RuntimeError("no reply")
                    return out
                with mock.patch.object(AutoMerge, "gh", lost_reply):
                    with self.assertRaises(RuntimeError):
                        self.d.automerge._try_merge(self.merge_row())
                truth, reads = self.gh()["prs"]["7"], []

                def stale_then_true(am, ref):
                    reads.append(1)
                    if len(reads) == 1:                  # GitHub hasn't caught up: still open, as checked
                        return dict(truth, state="OPEN", baseRefName="main", baseRefOid="base99")
                    return real_info(am, ref)
                fresh = Daemon(self.cfg)
                self.addCleanup(fresh.conn.close)
                fresh.automerge.fetch = lambda info: None
                fresh.automerge.changed_files = self.d.automerge.changed_files
                with mock.patch.object(AutoMerge, "pr_info", stale_then_true), \
                        mock.patch("echo_daemon.automerge.AutoMerge._notify") as notify:
                    fresh.automerge._try_merge(fresh.automerge._get(self.merge_row()["id"]))
                    if self.merge_row()["state"] != "needs_owner":       # whichever read shows it
                        self.assertIsNotNone(self.merge_row()["merging"], (exempt, change))
                        fresh.automerge._try_merge(fresh.automerge._get(self.merge_row()["id"]))
                row = self.merge_row()
                self.assertEqual(row["state"], "needs_owner", (exempt, change))
                self.assertNotIn("outside Echo", row["detail"])
                self.assertEqual(len(self.conn.execute(
                    "SELECT 1 FROM notes WHERE text LIKE 'SECURITY:%' AND pinned=1").fetchall()), 1)
                self.assertEqual(notify.call_count, 1)
                self.assertFalse([n for n in self.notes() if n.startswith("Auto-merged")])

    def test_a_security_report_survives_a_stop_at_any_point(self):
        """Review #322: the state was saved before the pinned note and the notification, so a
        stop in between lost both for good (a needs_owner row is not polled again)."""
        from echo_daemon.automerge import AutoMerge
        from echo_daemon import db as db_mod
        real_gh = AutoMerge.gh

        class Stopped(BaseException):
            pass

        def merged_elsewhere(am, *args):
            if args[:2] == ("pr", "merge"):
                self.move(baseRefName="release", baseRefOid="release00")
            return real_gh(am, *args)

        def alarms():
            return self.conn.execute("SELECT 1 FROM notes WHERE text LIKE 'SECURITY:%' AND pinned=1").fetchall()
        # 1. Stopped before the note is written: nothing of the report is saved, the note of
        #    what was sent stays, and the next poll reports it whole.
        self.reviewed()
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        with mock.patch.object(AutoMerge, "gh", merged_elsewhere), \
                mock.patch.object(db_mod, "add_note", side_effect=Stopped()):
            with self.assertRaises(Stopped):
                self.d.automerge._try_merge(self.merge_row())
        row = self.merge_row()
        self.assertEqual((row["state"], alarms()), ("checks", []))
        self.assertIsNotNone(row["merging"])
        fresh = Daemon(self.cfg)
        self.addCleanup(fresh.conn.close)
        with mock.patch("echo_daemon.automerge.AutoMerge._notify") as notify:
            fresh.automerge._try_merge(fresh.automerge._get(row["id"]))
        row = self.merge_row()
        self.assertEqual((row["state"], len(alarms()), notify.call_count), ("needs_owner", 1, 1))
        self.assertIsNone(row["alert_pending"])
        # 2. Stopped before the notification goes out: the state and the pinned note are
        #    saved together, the notification stays owed, and the next poll sends it.
        self.gh_state.write_text(json.dumps({"commit_default": SIGNED}))
        for table in ("merges", "notes", "voice_confirmations"):
            self.conn.execute(f"DELETE FROM {table}")
        self.reviewed()
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        with mock.patch.object(AutoMerge, "gh", merged_elsewhere), \
                mock.patch("echo_daemon.automerge.AutoMerge._notify", side_effect=Stopped()):
            with self.assertRaises(Stopped):
                self.d.automerge._try_merge(self.merge_row())
        row = self.merge_row()
        self.assertEqual((row["state"], len(alarms())), ("needs_owner", 1))
        self.assertIn("NOT as authorized", json.loads(row["alert_pending"])[0])
        again = Daemon(self.cfg)
        self.addCleanup(again.conn.close)
        with mock.patch("echo_daemon.automerge.AutoMerge._notify") as notify:
            again.automerge.poll()
            again.automerge._last_poll = 0
            again.automerge.poll()
        self.assertEqual(notify.call_count, 1)                           # sent once, then no longer owed
        self.assertIn("NOT as authorized", notify.call_args[0][0])
        self.assertIsNone(self.merge_row()["alert_pending"])
        self.assertEqual((self.merge_row()["state"], len(alarms())), ("needs_owner", 1))
        self.assertFalse([n for n in self.notes() if n.startswith("Auto-merged")])

    def test_a_sent_merge_is_followed_up_even_after_its_run_stopped_for_the_owner(self):
        """Review #328: after a lost reply, a stale OPEN answer that already shows the new
        target starts a re-review; at the review cap that parks the run in needs_owner, which
        the merge step never visits again. The merge Echo sent is followed up regardless."""
        from echo_daemon.automerge import AutoMerge
        real_gh, real_info = AutoMerge.gh, AutoMerge.pr_info
        self.cfg.raw["automerge"]["max_rounds"] = 1                      # this review was the last allowed
        self.reviewed()
        self.confirm(self.ask("authorize_echo_merge", pr=7))

        def lost_reply(am, *args):
            out = real_gh(am, *args)
            if args[:2] == ("pr", "merge"):
                self.move(baseRefName="release", baseRefOid="release00")
                raise RuntimeError("no reply")
            return out
        with mock.patch.object(AutoMerge, "gh", lost_reply):
            with self.assertRaises(RuntimeError):
                self.d.automerge._try_merge(self.merge_row())
        self.assertEqual(self.gh()["merged"], [7])
        stale = dict(self.gh()["prs"]["7"], state="OPEN")                # the new target, but "still open"
        fresh = Daemon(self.cfg)
        self.addCleanup(fresh.conn.close)
        fresh.automerge.fetch = lambda info: None
        fresh.automerge.changed_files = self.d.automerge.changed_files
        with mock.patch.object(AutoMerge, "pr_info", lambda am, ref: stale), \
                mock.patch("echo_daemon.automerge.AutoMerge._notify", return_value=True):
            fresh.automerge._try_merge(fresh.automerge._get(self.merge_row()["id"]))
        row = self.merge_row()
        self.assertEqual(row["state"], "needs_owner")                    # the review cap, not the alarm
        self.assertIn("review rounds", row["detail"])
        self.assertIsNotNone(row["merging"])                             # what was sent is still owed an answer
        self.assertFalse(self.conn.execute("SELECT 1 FROM notes WHERE text LIKE 'SECURITY:%'").fetchall())
        again, reads = Daemon(self.cfg), []
        self.addCleanup(again.conn.close)

        def counted(am, ref):
            reads.append(1)
            return real_info(am, ref)                                    # GitHub has caught up: MERGED
        with mock.patch.object(AutoMerge, "pr_info", counted), \
                mock.patch("echo_daemon.automerge.AutoMerge._notify", return_value=True) as notify:
            again.automerge.poll()
        row = self.merge_row()
        self.assertTrue(reads)
        self.assertEqual(row["state"], "needs_owner")
        self.assertIn("WAS MERGED, but not as it was reviewed", row["detail"])
        self.assertIn("into release", row["detail"])
        self.assertEqual(len(self.conn.execute(
            "SELECT 1 FROM notes WHERE text LIKE 'SECURITY:%' AND pinned=1").fetchall()), 1)
        self.assertIn("NOT as authorized", notify.call_args[0][0])
        self.assertIsNone(row["merging"])
        self.assertFalse([n for n in self.notes() if n.startswith("Auto-merged")])
        reads.clear()                                                    # established: no more reads for it
        with mock.patch.object(AutoMerge, "pr_info", counted):
            again.automerge._last_poll = 0
            again.automerge.poll()
        self.assertEqual(reads, [])

    def test_a_security_notification_is_owed_until_the_mac_really_showed_it(self):
        """Review #328: the Mac notification can fail quietly (osascript times out or exits
        non-zero). It stays owed until one attempt succeeds. Through the real notify()."""
        import subprocess as sp
        from echo_daemon.automerge import AutoMerge
        real_gh = AutoMerge.gh
        self.cfg.raw["daemon"]["notify"] = True
        self.reviewed()
        self.confirm(self.ask("authorize_echo_merge", pr=7))

        def merged_elsewhere(am, *args):
            if args[:2] == ("pr", "merge"):
                self.move(baseRefName="release", baseRefOid="release00")
            return real_gh(am, *args)
        real_run, shown = sp.run, []

        def osascript(outcome):
            def run(cmd, *a, **kw):
                if cmd[0] != "osascript":
                    return real_run(cmd, *a, **kw)
                if outcome == "timeout":
                    raise sp.TimeoutExpired(cmd, 10)
                if outcome == "missing":
                    raise FileNotFoundError("osascript")
                if outcome == 0:
                    shown.append(cmd[2])
                return sp.CompletedProcess(cmd, outcome, b"", b"")
            return run
        with mock.patch.object(AutoMerge, "gh", merged_elsewhere), \
                mock.patch("echo_daemon.runner.subprocess.run", osascript("timeout")):
            self.d.automerge._try_merge(self.merge_row())
        self.assertEqual(self.merge_row()["state"], "needs_owner")
        self.assertIsNotNone(self.merge_row()["alert_pending"])
        for failing in (1, "missing", "timeout"):
            fresh = Daemon(self.cfg)                                     # across restarts
            self.addCleanup(fresh.conn.close)
            with mock.patch("echo_daemon.runner.subprocess.run", osascript(failing)):
                fresh.automerge.poll()
            self.assertIsNotNone(self.merge_row()["alert_pending"], failing)
        fresh = Daemon(self.cfg)
        self.addCleanup(fresh.conn.close)
        with mock.patch("echo_daemon.runner.subprocess.run", osascript(0)):
            fresh.automerge.poll()
            fresh.automerge._last_poll = 0
            fresh.automerge.poll()
        self.assertEqual(len(shown), 1)                                  # shown once, then no longer owed
        self.assertIn("NOT as authorized", shown[0])
        self.assertIsNone(self.merge_row()["alert_pending"])
        self.assertEqual(len(self.conn.execute(
            "SELECT 1 FROM notes WHERE text LIKE 'SECURITY:%' AND pinned=1").fetchall()), 1)

    def test_a_merge_that_was_refused_leaves_nothing_behind(self):
        """The merge command fails and the PR is still open: the note of what was sent goes,
        and the next poll checks everything again. A PR the owner merges on GitHub themself
        is still just that."""
        from echo_daemon.automerge import AutoMerge
        real_gh, refused = AutoMerge.gh, []
        self.reviewed()
        self.confirm(self.ask("authorize_echo_merge", pr=7))

        def refuse_once(am, *args):
            if args[:2] == ("pr", "merge") and not refused:
                refused.append(1)
                raise RuntimeError("GraphQL: Pull Request is not mergeable")
            return real_gh(am, *args)
        with mock.patch.object(AutoMerge, "gh", refuse_once):
            with self.assertRaises(RuntimeError):
                self.d.automerge._try_merge(self.merge_row())
            self.assertIsNotNone(self.merge_row()["merging"])
            self.assertNotIn("merged", self.gh())
            self.assertEqual(self.tick_until("merged")["merging"], None)
        self.gh_state.write_text(json.dumps({"commit_default": SIGNED}))
        self.conn.execute("DELETE FROM merges")
        self.reviewed()
        self.move(state="MERGED", baseRefName="release")                 # the owner, on GitHub
        self.d.automerge._try_merge(self.merge_row())
        row = self.merge_row()
        self.assertEqual((row["state"], row["detail"]), ("merged", "PR was merged outside Echo"))

    def test_a_merge_that_landed_as_checked_is_reported_as_done(self):
        from echo_daemon.automerge import AutoMerge
        self.reviewed()
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        reads, real = [], AutoMerge.pr_info

        def counted(am, ref):
            reads.append(1)
            return real(am, ref)
        with mock.patch.object(AutoMerge, "pr_info", counted):
            self.d.automerge._try_merge(self.merge_row())
        self.assertEqual(len(reads), 3)
        self.assertEqual(self.merge_row()["state"], "merged")
        self.assertTrue([n for n in self.notes() if n.startswith("Auto-merged")])
        self.assertFalse(self.conn.execute("SELECT 1 FROM notes WHERE text LIKE 'SECURITY:%'").fetchall())

    def test_an_authorization_survives_a_restart_only_for_the_base_it_named(self):
        """Review #264: the poll's checks snapshot is overwritten before the authorization is
        looked at. A daemon that stops in between must not come back treating the new base as
        the authorized one."""
        from echo_daemon.automerge import AutoMerge
        self.pr(path="daemon/README.md")
        self.d.automerge.request(7, author_agent="fake")
        self.tick_until("authorization")
        self.move(statusCheckRollup=[{"name": "review", "status": "IN_PROGRESS"}])
        self.confirm(self.ask("authorize_echo_merge", pr=7))
        self.assertEqual(self.merge_row()["authorized_base_sha"], "base99")
        self.move(baseRefOid="base00", statusCheckRollup=[
            {"name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"}])
        am = self.d.automerge
        am._record_checks(self.merge_row(), am.pr_info(7))       # the poll got this far, then the daemon stopped
        self.assertEqual(json.loads(self.merge_row()["checks_json"])["base"], "base00")
        fresh = Daemon(self.cfg)
        self.addCleanup(fresh.conn.close)
        fresh.automerge.fetch = lambda info: None
        fresh.automerge.changed_files = self.d.automerge.changed_files
        fresh.automerge._try_merge(fresh.automerge._get(self.merge_row()["id"]))
        row = self.merge_row()
        self.assertEqual((row["owner_approved"], row["authorized_head"], row["authorized_base_sha"]), (0, None, None))
        self.assertNotIn("merged", self.gh())
        self.assertTrue(any("authorization no longer applies" in n for n in self.notes()))


class RestartTests(ParityCase):
    """Restarting and updating the daemon: authorized by voice or echoctl, done by the daemon."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(activation, "start_check")
        self.start_check = patcher.start()
        self.addCleanup(patcher.stop)
        os.environ["XPC_SERVICE_NAME"] = activation.LAUNCHD_LABEL        # as when launchd runs the daemon
        self.addCleanup(os.environ.pop, "XPC_SERVICE_NAME", None)
        activation.started(self.cfg)
        self.old = self.git("rev-parse", "HEAD")

    def land(self, subject="Add feature (#9)", text="v2\n", path="daemon/code.py"):
        """A change merged on GitHub: main on origin moves, the daemon's checkout doesn't."""
        other = self.tmp / f"other-{time.monotonic_ns()}"
        self.git("clone", "-q", str(self.origin), str(other), cwd=self.tmp)
        (other / path).parent.mkdir(parents=True, exist_ok=True)
        (other / path).write_text(text)
        self.git("add", "-A", cwd=other)
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", subject, cwd=other)
        self.git("push", "-q", "origin", "HEAD:main", cwd=other)
        return self.git("rev-parse", "HEAD", cwd=other)

    def head(self):
        return self.git("rev-parse", "HEAD")

    def restart_row(self):
        return self.conn.execute("SELECT * FROM restarts ORDER BY id DESC LIMIT 1").fetchone()

    def next_daemon(self):
        d = Daemon(self.cfg)
        self.addCleanup(d.conn.close)
        activation.recover(d)
        return d

    def test_update_and_restart_by_voice(self):
        new = self.land()
        status = json.loads(self.tools.echo_briefing())["echo"]
        self.assertEqual((status["running_commit"], status["checkout_commit"]), (self.old[:7], self.old[:7]))
        out = self.ask("restart_echo")
        for part in (self.old[:7], new[:7], "1 merged change", "Add feature (#9)", "restart its daemon"):
            self.assertIn(part, out["read_to_owner"])
        self.d.tick()
        self.assertEqual((self.head(), self.d.stopping, self.restart_row()), (self.old, False, None))   # only asked
        done = self.confirm(out, "Yes, update and restart.")
        self.assertEqual(done["state"], "pending")
        self.assertEqual(self.head(), self.old)                 # the daemon does it, not the voice call
        self.d.tick()
        row = self.restart_row()
        self.assertEqual((row["state"], row["source"], row["to_sha"]), ("restarting", "voice", new))
        self.assertEqual(self.head(), new)
        self.assertTrue(self.d.stopping)                         # exits as on SIGTERM; launchd starts it again
        self.start_check.assert_called_once_with(self.cfg, new)
        d2 = self.next_daemon()
        self.assertEqual(self.restart_row()["state"], "done")
        self.assertEqual(activation.running(self.cfg)["commit"], new)
        self.assertFalse(d2.stopping)
        notes = self.notes()
        self.assertTrue(any(f"Echo restarted (authorized by voice) and is running commit {new[:7]}" in n for n in notes))
        self.assertTrue(any(f"restart of Echo's daemon, bringing it from commit {self.old[:7]} to {new[:7]}" in n
                            and "Yes, update and restart." in n
                            for n in notes))
        status = json.loads(self.tools.echo_briefing())["echo"]
        self.assertEqual((status["running_commit"], status["commits_behind_main"], status["last_restart"]["state"]),
                         (new[:7], 0, "done"))

    def test_the_update_runs_no_git_hook(self):
        marker = self.tmp / "hook-ran"
        hook = self.repo / ".git" / "hooks" / "post-merge"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o755)
        new = self.land()
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg))
        self.d.tick()
        self.assertEqual((self.head(), self.d.stopping), (new, True))
        self.assertFalse(marker.exists())
        self.git("reset", "-q", "--hard", self.old)
        self.git("merge", "-q", "--ff-only", new)        # the hook is real: plain git runs it
        self.assertTrue(marker.exists())

    def test_nothing_to_update_and_plain_restart(self):
        out = json.loads(self.tools.restart_echo())
        self.assertTrue(out["up_to_date"])
        self.assertNotIn("confirmation", out)
        out = self.ask("restart_echo", update=False)
        self.assertIn(f"on the code it already runs (commit {self.old[:7]})", out["read_to_owner"])
        self.confirm(out)
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.restart_row()["to_sha"], self.head()),
                         ("restarting", None, self.old))
        self.assertTrue(self.d.stopping)
        self.start_check.assert_not_called()

    def test_checkout_ahead_of_the_running_daemon_is_a_restart(self):
        new = self.land()
        self.git("pull", "-q", "--ff-only")                     # pulled by hand at the Mac, not restarted
        self.assertTrue(json.loads(self.tools.echo_briefing())["echo"]["restart_needed"])
        out = self.ask("restart_echo")
        for part in (f"already in its checkout: commit {new[:7]}", "1 merged change (Add feature (#9))",
                     f"it is running ({self.old[:7]})"):
            self.assertIn(part, out["read_to_owner"])
        self.confirm(out)
        self.d.tick()
        self.start_check.assert_called_once_with(self.cfg, new)     # new code: checked before it runs
        self.assertEqual((self.restart_row()["state"], self.restart_row()["to_sha"]), ("restarting", None))
        self.next_daemon()
        self.assertEqual(self.restart_row()["state"], "done")

    def test_restart_onto_checkout_code_github_did_not_merge_is_refused(self):
        new = self.land()
        self.git("pull", "-q", "--ff-only")
        self.set_gh(commits={new: UNSIGNED})
        for update in (False, True):
            with self.assertRaisesRegex(ValueError, "commits GitHub didn't merge"):
                self.tools.restart_echo(update=update)
        self.set_gh(commits={})
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "local only")
        with self.assertRaisesRegex(ValueError, "is not on GitHub's main; restart it at the Mac"):
            self.tools.restart_echo(update=False)
        activation.started(self.cfg)                # a daemon already running that commit may restart on it
        self.ask("restart_echo", update=False)

    def test_uncommitted_changes_are_never_restarted_onto_by_voice(self):
        (self.repo / "daemon" / "code.py").write_text("edited in place\n")
        with self.assertRaisesRegex(ValueError, r"uncommitted changes \(daemon/code.py\); restart it at the Mac"):
            self.tools.restart_echo(update=False)
        args = SimpleNamespace(update=False, status=False, allow_uncommitted=False)
        with self.assertRaisesRegex(ValueError, "uncommitted changes"):
            cli.cmd_restart(self.cfg, self.conn, args)
        args.allow_uncommitted = True                # the owner at the Mac, on their own edits
        with contextlib.redirect_stdout(io.StringIO()) as said:
            cli.cmd_restart(self.cfg, self.conn, args)
        self.assertIn("with the uncommitted changes in its checkout (daemon/code.py)", said.getvalue())
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.d.stopping), ("restarting", True))
        with self.assertRaises(SystemExit):
            cli.cmd_restart(self.cfg, self.conn, SimpleNamespace(update=True, status=False, allow_uncommitted=True))

    def test_untracked_code_on_the_daemons_import_path_counts_as_uncommitted(self):
        shadow = self.repo / "daemon" / "json.py"       # would be imported instead of Python's json
        shadow.write_text("raise SystemExit('shadowed')\n")
        for update in (False, True):
            with self.assertRaisesRegex(ValueError, r"uncommitted changes \(daemon/json.py\)"):
                self.tools.restart_echo(update=update)
        args = SimpleNamespace(update=False, status=False, allow_uncommitted=False)
        with self.assertRaisesRegex(ValueError, "daemon/json.py"):
            cli.cmd_restart(self.cfg, self.conn, args)
        (self.repo / ".gitignore").write_text("*.local.py\n")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        activation.started(self.cfg)
        shadow.rename(self.repo / "daemon" / "json.local.py")       # ignored by git: still code on the path
        with self.assertRaisesRegex(ValueError, r"daemon/json.local.py"):
            self.tools.restart_echo(update=False)
        (self.repo / "daemon" / "json.local.py").unlink()
        loose = self.repo / "daemon" / "json.pyc"       # Python imports a loose .pyc that has no source
        loose.write_bytes(b"bytecode nobody checked")
        with self.assertRaisesRegex(ValueError, r"uncommitted changes \(daemon/json.pyc\)"):
            self.tools.restart_echo(update=False)
        loose.unlink()
        cache = self.repo / "daemon" / "__pycache__"
        cache.mkdir()
        (cache / "code.cpython-314.pyc").write_bytes(b"stale or planted")
        (self.repo / "daemon" / ".DS_Store").write_text("finder")
        (self.repo / "notes.txt").write_text("untracked, but not on the import path")
        self.assertEqual(activation.uncommitted(self.cfg, self.head()), [])
        # hidden from git status, still found: the folder is compared with the commit itself
        self.git("update-index", "--skip-worktree", "daemon/code.py")
        (self.repo / "daemon" / "code.py").write_text("changed where git status won't look\n")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=no"), "")
        with self.assertRaisesRegex(ValueError, r"uncommitted changes \(daemon/code.py\)"):
            self.tools.restart_echo(update=False)
        self.git("update-index", "--no-skip-worktree", "daemon/code.py")
        self.git("checkout", "-q", "--", "daemon/code.py")
        (self.repo / "daemon" / "code.py").chmod(0o755)              # same bytes, now executable
        self.assertEqual(activation.code_differences(self.cfg, self.head()), ["daemon/code.py"])
        (self.repo / "daemon" / "code.py").chmod(0o644)
        (self.repo / "daemon" / "code.py").unlink()                  # a missing file is a difference too
        self.assertEqual(activation.code_differences(self.cfg, self.head()), ["daemon/code.py"])
        self.git("checkout", "-q", "--", "daemon/code.py")
        self.assertEqual(activation.uncommitted(self.cfg, self.head()), [])
        self.confirm(self.ask("restart_echo", update=False))
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.d.stopping), ("restarting", True))
        self.assertFalse(cache.exists())                 # the next start compiles the committed source

    def test_bytecode_caches_that_cannot_be_removed_stop_the_restart(self):
        cache = self.repo / "daemon" / "pkg" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "code.cpython-314.pyc").write_bytes(b"stale or planted")
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg, update=False))
        with mock.patch.object(activation.shutil, "rmtree"):          # removal silently does nothing
            self.d.tick()
        row = self.restart_row()
        self.assertEqual((row["state"], self.d.stopping, self.d.restart_pending), ("failed", False, False))
        self.assertIn("couldn't remove bytecode caches (daemon/pkg/__pycache__)", row["detail"])

    def test_switching_branch_during_the_start_check_stops_the_update(self):
        new = self.land()
        self.start_check.side_effect = lambda cfg, sha: self.git("checkout", "-q", "-b", "owners-wip")  # same commit
        self.confirm(self.ask("restart_echo"))
        self.d.tick()
        row = self.restart_row()
        self.assertEqual((row["state"], self.d.stopping), ("failed", False))
        self.assertIn("switched to 'owners-wip' while the new version was being checked", row["detail"])
        self.assertEqual((self.git("rev-parse", "owners-wip"), self.git("rev-parse", "main")), (self.old, self.old))
        self.assertNotEqual(new, self.old)

    def test_checkout_changing_during_the_start_check_stops_the_restart(self):
        new = self.land()
        self.git("pull", "-q", "--ff-only")              # restart onto already-pulled commit A = new
        moves = [lambda: self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                                  "--allow-empty", "-m", "B, slipped in during the check"),
                 lambda: (self.repo / "daemon" / "code.py").write_text("edited during the check\n"),
                 lambda: (self.repo / "daemon" / "json.py").write_text("x = 1\n")]
        wants = ["the checkout moved to commit", r"got uncommitted changes \(daemon/code.py\)",
                 r"got uncommitted changes \(daemon/json.py\)"]
        for move, want in zip(moves, wants):
            self.git("reset", "-q", "--hard", new)
            self.git("clean", "-qfd")
            self.conn.execute("DELETE FROM voice_confirmations")
            self.start_check.side_effect = lambda cfg, sha, move=move: move()
            self.confirm(self.ask("restart_echo", update=False))
            self.d.tick()
            row = self.restart_row()
            self.assertEqual((row["state"], self.d.stopping, self.d.restart_pending), ("failed", False, False))
            self.assertRegex(row["detail"], want)
            self.assertIn("while the new version was being checked", row["detail"])

    def test_checkout_changing_during_an_update_stops_the_restart(self):
        new = self.land()
        self.start_check.side_effect = lambda cfg, sha: (self.repo / "daemon" / "json.py").write_text("x = 1\n")
        self.confirm(self.ask("restart_echo"))
        self.d.tick()
        row = self.restart_row()
        self.assertEqual((row["state"], self.d.stopping, self.head()), ("failed", False, self.old))   # not updated either
        (self.repo / "daemon" / "json.py").unlink()
        self.start_check.side_effect = None
        self.conn.execute("DELETE FROM voice_confirmations")
        real = activation.approvals.rebaseline
        def dirty_after_merge(*a, **k):
            (self.repo / "daemon" / "code.py").write_text("edited right after the merge\n")
            return real(*a, **k)
        self.confirm(self.ask("restart_echo"))
        with mock.patch.object(activation.approvals, "rebaseline", dirty_after_merge):
            self.d.tick()
        row = self.restart_row()
        self.assertEqual((row["state"], self.d.stopping, self.head()), ("failed", False, new))
        self.assertIn("right after the update", row["detail"])

    def test_a_restart_that_lands_on_another_commit_is_reported_not_called_done(self):
        new = self.land()
        self.confirm(self.ask("restart_echo"))
        self.d.tick()
        self.assertEqual(self.head(), new)
        self.git("reset", "-q", "--hard", self.old)     # something put the checkout back before the start
        self.next_daemon()
        row = self.restart_row()
        self.assertEqual(row["state"], "failed")
        self.assertIn(f"is running commit {self.old[:7]}, not the {new[:7]} that was authorized", row["detail"])

    def test_update_is_refused_unless_it_is_a_clean_fast_forward_of_main_by_github_merges(self):
        new = self.land()
        self.set_gh(commits={new: UNSIGNED})
        with self.assertRaisesRegex(ValueError, "commits GitHub didn't merge"):
            self.tools.restart_echo()
        self.set_gh(commits={})
        (self.repo / "daemon" / "code.py").write_text("hot fix\n")
        with self.assertRaisesRegex(ValueError, "uncommitted changes .*daemon/code.py"):
            self.tools.restart_echo()
        self.git("checkout", "-q", "--", "daemon/code.py")
        self.git("checkout", "-q", "-b", "wip")
        with self.assertRaisesRegex(ValueError, "is on 'wip', not main"):
            self.tools.restart_echo()
        self.git("checkout", "-q", "main")
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "local only")
        with self.assertRaisesRegex(ValueError, "is not on GitHub's main; update it at the Mac"):
            self.tools.restart_echo()
        self.assertIsNone(self.restart_row())

    def test_main_moving_before_the_confirmation_needs_a_new_request(self):
        self.land()
        out = self.ask("restart_echo")
        self.land("Another change (#10)", "v3\n")
        with self.assertRaisesRegex(ValueError, "moved since the restart was read out"):
            self.confirm(out)
        self.assertIsNone(self.restart_row())
        self.assertEqual(self.head(), self.old)

    def test_main_moving_after_the_confirmation_stops_the_update(self):
        self.land()
        self.confirm(self.ask("restart_echo"))
        self.land("Another change (#10)", "v3\n")               # not what the owner was told
        self.d.tick()
        row = self.restart_row()
        self.assertEqual(row["state"], "failed")
        self.assertIn("moved since this was authorized", row["detail"])
        self.assertEqual((self.head(), self.d.stopping, self.d.restart_pending), (self.old, False, False))
        self.assertTrue(any("Echo was not restarted" in n for n in self.notes()))

    def test_a_version_that_cannot_start_is_never_switched_to(self):
        self.land()
        self.start_check.side_effect = RuntimeError("commit failed its start check: SyntaxError")
        self.confirm(self.ask("restart_echo"))
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.head(), self.d.stopping), ("failed", self.old, False))
        self.assertIn("start check", self.restart_row()["detail"])
        self.d.tick()                                            # the failed request is not tried again
        self.assertEqual(self.start_check.call_count, 1)

    def test_start_check_imports_the_committed_daemon_and_checks_its_config(self):
        self.addCleanup(mock.patch.stopall)
        mock.patch.stopall()                                     # the real start_check
        for part in ("echo_daemon", "bin", "guard"):
            shutil.copytree(DAEMON / part, self.repo / "daemon" / part,
                            ignore=shutil.ignore_patterns("__pycache__"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "the daemon")
        good = self.head()
        activation.start_check(self.cfg, good)                   # imports and passes cfg.check()
        (self.repo / "daemon" / "echo_daemon" / "runner.py").write_text("def broken(:\n")
        self.git("commit", "-q", "-am", "broken")
        with self.assertRaisesRegex(RuntimeError, "(?s)failed its start check.*SyntaxError"):
            activation.start_check(self.cfg, self.head())
        bad_config = self.tmp / "bad.toml"
        bad_config.write_text(self.cfg.path.read_text() + '\n[approvals]\nvoice_categories = ["nonsense"]\n')
        with self.assertRaisesRegex(RuntimeError, "unknown category 'nonsense'"):
            activation.start_check(SimpleNamespace(path=bad_config, daemon=self.cfg.daemon,
                                                   child_env=self.cfg.child_env), good)

    def test_running_gated_step_is_not_blamed_for_the_authorized_update(self):
        release = self.tmp / "release-agent"
        tid = db.create_task(self.conn, objective=f"WAITFILE {release}", agent="fake", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=30)
        self.run_until(tid, statuses=("running",))
        new = self.land(text="v2 with more in it\n")
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg))
        self.d.tick()
        self.assertEqual((self.head(), self.d.stopping), (new, True))
        release.touch()  # release only after the update/rebaseline under test
        d2 = self.next_daemon()
        d2.recover()                                             # re-adopts the agent that kept running
        t = self.run_until(tid, daemon=d2)
        self.assertEqual((t["status"], t["hold"]), ("done", None))
        kinds = [e["kind"] for e in db.events_for(self.conn, tid)]
        self.assertIn("watch_rebaselined", kinds)
        self.assertNotIn("unapproved_change", kinds)

    def test_without_the_rebaseline_that_update_would_stop_the_step(self):
        release = self.tmp / "release-agent"
        tid = db.create_task(self.conn, objective=f"WAITFILE {release}", agent="fake", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=30)
        self.run_until(tid, statuses=("running",))
        self.land(text="v2 with more in it\n")
        with mock.patch.object(approvals, "rebaseline", return_value=[]):
            activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg))
            self.d.tick()
        release.touch()  # release only after the update/rebaseline under test
        d2 = self.next_daemon()
        d2.recover()
        t = self.run_until(tid, daemon=d2)
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("'echo_security' files changed during this step", t["hold"])

    def test_rebaseline_moves_only_what_the_update_changed(self):
        watched = self.repo / "daemon"
        (watched / "agent.py").write_text("a")
        (watched / "gone.py").write_text("g")
        tid = db.create_task(self.conn, objective="SLEEP 30", agent="fake", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=60)
        t = self.run_until(tid, statuses=("running",))
        watch = Path(t["log_path"]).with_suffix("").with_suffix(".watch.json")
        (watched / "agent.py").write_text("changed by the agent before the update")
        before = approvals.snapshot(self.cfg, only=["echo_security"])
        (watched / "code.py").write_text("changed by the update, longer")
        (watched / "agent.py").write_text("and the update touches the agent's file too!")
        (watched / "new.py").write_text("n")
        (watched / "gone.py").unlink()
        after = approvals.snapshot(self.cfg, only=["echo_security"])
        updated = [watched / n for n in ("code.py", "agent.py", "new.py", "gone.py")]
        (watched / "beside.py").write_text("changed while the update ran, but not by it")
        after = approvals.snapshot(self.cfg, only=["echo_security"])
        self.assertEqual(approvals.rebaseline(self.cfg, self.conn, before, after, updated), [tid])
        found = approvals.changes(self.cfg, json.loads(watch.read_text())["files"], approvals.snapshot(self.cfg))
        self.assertEqual(found, {"echo_security": [f"added {watched / 'beside.py'}",    # not the update's: stays
                                                   f"changed {watched / 'agent.py'}"]})  # nor the agent's own change
        (watched / "later.py").write_text("after the update")
        found = approvals.changes(self.cfg, json.loads(watch.read_text())["files"], approvals.snapshot(self.cfg))
        self.assertIn(f"added {watched / 'later.py'}", found["echo_security"])
        self.assertEqual(approvals.rebaseline(self.cfg, self.conn, after, after, updated), [])
        self.assertEqual(approvals.watching(self.cfg, self.repo), ["echo_security"])
        self.assertEqual(approvals.watching(self.cfg, self.tmp / "elsewhere"), [])

    def test_missing_watch_evidence_stops_a_gated_step(self):
        """Review #564: an unreadable before-state was read as "nothing changed"."""
        release = self.tmp / "release-missing-watch"
        tid = db.create_task(self.conn, objective=f"WAITFILE {release}", agent="fake", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=30)
        t = self.run_until(tid, statuses=("running",))
        Path(t["log_path"]).with_suffix("").with_suffix(".watch.json").write_text("{truncated")
        release.touch()
        t = self.run_until(tid)
        self.assertEqual(t["status"], "needs_decision")
        self.assertIn("watch evidence is missing or unreadable", t["hold"])

    def test_incomplete_or_malformed_watch_evidence_never_vouches_for_a_step(self):
        """Review #566: valid JSON missing a watched category, or bad unlock data, was read as
        "nothing changed" by both the worker finalization and the deferred cleanup paths."""
        log = self.tmp / "evidence-attempt-1.jsonl"
        watch = log.with_suffix("").with_suffix(".watch.json")
        tid = db.create_task(self.conn, objective="evidence", agent="fake", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=30)
        task = {"id": tid, "log_path": str(log), "started_at": time.time()}
        db.event(self.conn, tid, "started", dict(task, attempt=1, unlocked=[],
                 watch_sha256=approvals.write_watch(self.cfg, log, [])))
        full = json.loads(watch.read_bytes())["files"]
        self.assertTrue(any(full.values()))
        self.assertEqual(approvals.watched_changes(self.cfg, task, self.conn), {})   # control: complete evidence
        missing = dict(full); missing.pop(sorted(full)[0])
        cat = next(k for k, v in full.items() if v)
        bad_stat = {**full, cat: {p: "?" for p in full[cat]}}
        for bad in ({"unlocked": [], "files": missing}, {"unlocked": "publish", "files": full},
                    {"unlocked": [1], "files": full}, {"files": {k: [] for k in full}}, {"unlocked": []},
                    {"unlocked": [], "files": bad_stat}, [full], "files"):
            watch.write_text(json.dumps(bad))
            self.assertIsNone(approvals.watched_changes(self.cfg, task, self.conn),
                              bad if not isinstance(bad, dict) else list(bad))
        watch.unlink()
        self.assertIsNone(approvals.watched_changes(self.cfg, task, self.conn))

    def test_watch_unlocks_must_match_the_launch_record(self):
        """Review #567: a follow-up reusing an approved step's watch file (unlocked=["server"])
        finished a protected change with no hold. The daemon's own "started" event decides."""
        log = self.tmp / "reuse-attempt-1.jsonl"
        watch = log.with_suffix("").with_suffix(".watch.json")
        tid = db.create_task(self.conn, objective="follow-up", agent="fake", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=30)
        task = {"id": tid, "log_path": str(log), "started_at": time.time()}
        cat = sorted(approvals.snapshot(self.cfg))[0]
        digest = approvals.write_watch(self.cfg, log, [cat])
        self.assertIsNone(approvals.watched_changes(self.cfg, task, self.conn))
        db.event(self.conn, tid, "started", dict(task, attempt=1, unlocked=[cat], watch_sha256=digest))
        self.assertEqual(approvals.watched_changes(self.cfg, task, self.conn), {})
        db.event(self.conn, tid, "started", dict(task, attempt=2, unlocked=[], watch_sha256=digest))
        self.assertIsNone(approvals.watched_changes(self.cfg, task, self.conn))
        db.event(self.conn, tid, "started", dict(task, attempt=2, unlocked=[],
                 watch_sha256=approvals.write_watch(self.cfg, log, [])))
        self.assertEqual(approvals.watched_changes(self.cfg, task, self.conn), {})

    def test_rebaseline_covers_a_success_waiting_for_process_cleanup(self):
        """A step that reported done and waits for registered processes rechecks its watch file
        when they exit (operations._finish_pending): an authorized update in between must not
        be blamed on it (seen live Dec 14, 2026: task 559 and the PR #118 activation)."""
        from echo_daemon import operations
        watched = self.repo / "daemon"
        tid = db.create_task(self.conn, objective="SLEEP 30", agent="fake", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=60)
        waiting = self.run_until(tid, statuses=("running",))
        db.update(self.conn, waiting["id"], status="blocked", result_status="blocked", error=operations.CLEANUP_PENDING,
                  accounted_log=waiting["log_path"], hold=operations.PROCESS_HOLD)
        # An agent's own "blocked" (no daemon marker) with the same before-state: never moved.
        log = self.tmp / "other-attempt-1.jsonl"
        log.write_text("")
        started = time.time()
        oid = db.create_task(self.conn, objective="other", agent="fake", workspace="dev", profile="dev",
                             max_attempts=1, timeout_seconds=60)
        db.update(self.conn, oid, status="blocked", result_status="blocked", error="agent says blocked",
                  log_path=str(log), started_at=started, accounted_log=str(log))
        db.event(self.conn, oid, "started", dict(attempt=1, unlocked=[], started_at=started, log_path=str(log),
                 watch_sha256=approvals.write_watch(self.cfg, log, [])))
        other = db.get(self.conn, oid)
        self.assertTrue(operations.pending_success(db.get(self.conn, waiting["id"])))
        before = approvals.snapshot(self.cfg, only=["echo_security"])
        (watched / "code.py").write_text("changed by the authorized update")
        after = approvals.snapshot(self.cfg, only=["echo_security"])
        self.assertEqual(approvals.rebaseline(self.cfg, self.conn, before, after, [watched / "code.py"]),
                         [waiting["id"]])
        self.assertEqual(approvals.watched_changes(self.cfg, db.get(self.conn, waiting["id"]), self.conn), {})
        self.assertTrue(approvals.watched_changes(self.cfg, db.get(self.conn, other["id"]), self.conn))

    def test_pending_restart_admits_no_new_work_and_waits_for_steps_in_flight(self):
        class Busy:
            jobs = [SimpleNamespace(task_id=999, lock=None, operation="launch")]   # a step being launched or reported
            def active_tasks(self): return self.jobs
            def collect(self): pass
            def periodic(self, *a): pass
        self.d.workers = Busy()
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg, update=False))
        tid = db.create_task(self.conn, objective="hello", agent="fake", workspace="ws", profile="read_only",
                             max_attempts=1, timeout_seconds=30)
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.d.stopping, self.d.restart_pending), ("pending", False, True))
        self.assertEqual(db.get(self.conn, tid)["status"], "queued")        # nothing new starts
        Busy.jobs = []
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.d.stopping), ("restarting", True))
        self.assertEqual(db.get(self.conn, tid)["status"], "queued")        # the next daemon runs it

    def test_checkout_moving_while_a_plain_restart_waits_stops_it(self):
        class Busy:
            jobs = [SimpleNamespace(task_id=999, lock=None, operation="launch")]
            def active_tasks(self): return self.jobs
            def collect(self): pass
            def periodic(self, *a): pass
        self.d.workers = Busy()
        self.confirm(self.ask("restart_echo", update=False))     # authorized: restart on commit A
        self.d.tick()
        self.assertEqual(self.restart_row()["state"], "pending")
        new = self.land()
        self.git("pull", "-q", "--ff-only")                      # the checkout moves to B meanwhile
        Busy.jobs = []
        self.d.tick()
        row = self.restart_row()
        self.assertEqual((row["state"], self.d.stopping, self.head()), ("failed", False, new))
        self.assertIn("moved since this was authorized", row["detail"])

    def test_an_expired_request_is_dropped_on_every_path(self):
        class Workers:
            jobs = []
            def active_tasks(self): return self.jobs
            def collect(self): pass
            def periodic(self, *a): pass
        late = activation.WAIT_SECONDS + 1
        # idle daemon (for example the Mac slept): the stale request is not acted on
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg, update=False))
        self.conn.execute("UPDATE restarts SET created_at = created_at - ?", (late,))
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.d.stopping, self.d.restart_pending), ("failed", False, False))
        self.assertIn("within 10 minutes", self.restart_row()["detail"])
        # workers that only become idle after the deadline
        self.d.workers = Workers()
        Workers.jobs = [SimpleNamespace(task_id=999, lock=None, operation="launch")]
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg, update=False))
        self.d.tick()
        self.assertEqual(self.restart_row()["state"], "pending")
        self.conn.execute("UPDATE restarts SET created_at = created_at - ? WHERE state='pending'", (late,))
        Workers.jobs = []
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.d.stopping, self.d.restart_pending), ("failed", False, False))

    def test_a_restart_that_cannot_happen_is_dropped_not_kept(self):
        class Busy:
            def active_tasks(self): return [SimpleNamespace(task_id=999, lock=None, operation="launch")]
            def collect(self): pass
            def periodic(self, *a): pass
        self.d.workers = Busy()
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg, update=False))
        self.conn.execute("UPDATE restarts SET created_at = created_at - ?", (activation.WAIT_SECONDS + 1,))
        self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.d.stopping, self.d.restart_pending), ("failed", False, False))
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg, update=False))
        self.conn.execute("UPDATE restarts SET created_at = created_at - ? WHERE state='pending'",
                          (activation.WAIT_SECONDS + 1,))
        self.next_daemon()                                       # found stale at the next start: not acted on
        self.assertEqual(self.restart_row()["state"], "failed")

    def test_a_daemon_launchd_did_not_start_never_stops_itself(self):
        os.environ["XPC_SERVICE_NAME"] = "0"        # run by hand in a terminal
        with self.assertRaisesRegex(ValueError, "wasn't started by launchd"):
            self.tools.restart_echo(update=False)
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg, update=False))   # echoctl can't tell
        self.d.tick()
        row = self.restart_row()
        self.assertEqual((row["state"], self.d.stopping, self.d.restart_pending), ("failed", False, False))
        self.assertIn("wasn't started by launchd", row["detail"])

    def test_a_task_cannot_give_the_owners_approval_or_an_extra_review(self):
        os.environ["ECHO_TASK_ID"] = "5"
        self.addCleanup(os.environ.pop, "ECHO_TASK_ID", None)
        for flags in ({"owner_approved": True}, {"extra_round": True}):
            with self.assertRaisesRegex(ValueError, "can't be done from inside an Echo task"):
                cli.cmd_automerge(self.cfg, self.conn, SimpleNamespace(
                    **{"pr": 7, "author": None, "owner_approved": False, "extra_round": False, **flags}))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM merges WHERE pr=7").fetchone()[0], 0)

    def test_one_restart_at_a_time_and_never_from_an_echo_task(self):
        plan = activation.plan(self.cfg, update=False)
        activation.request(self.cfg, self.conn, "cli", plan)
        with self.assertRaisesRegex(ValueError, "already under way"):
            activation.request(self.cfg, self.conn, "voice", plan)
        self.conn.execute("DELETE FROM restarts")
        os.environ["ECHO_TASK_ID"] = "5"
        with self.assertRaisesRegex(ValueError, "can't be done from inside an Echo task"):
            activation.request(self.cfg, self.conn, "cli", plan)
        with self.assertRaisesRegex(ValueError, "can't be done from inside an Echo task"):
            cli.cmd_restart(self.cfg, self.conn, SimpleNamespace(update=False, status=False, allow_uncommitted=False))
        self.assertIsNone(self.restart_row())

    def test_echoctl_restart_uses_the_same_mechanism(self):
        new = self.land()
        with contextlib.redirect_stdout(io.StringIO()) as said:
            cli.cmd_restart(self.cfg, self.conn, SimpleNamespace(update=True, status=False, allow_uncommitted=False))
        self.assertIn(f"Update Echo from commit {self.old[:7]} to {new[:7]}", said.getvalue())
        row = self.restart_row()
        self.assertEqual((row["source"], row["from_sha"], row["to_sha"], row["state"]), ("cli", self.old, new, "pending"))
        self.d.tick()
        self.assertEqual((self.head(), self.d.stopping), (new, True))

    def test_an_unexpected_failure_ends_the_request_instead_of_looping(self):
        self.land()
        activation.request(self.cfg, self.conn, "cli", activation.plan(self.cfg))
        with mock.patch.object(activation, "act", side_effect=KeyError("boom")):
            self.d.tick()
            self.d.tick()
        self.assertEqual((self.restart_row()["state"], self.d.stopping, self.d.restart_pending), ("failed", False, False))
        self.assertEqual(self.head(), self.old)


if __name__ == "__main__":
    unittest.main()
