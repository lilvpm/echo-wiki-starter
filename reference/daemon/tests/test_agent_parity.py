"""Claude/Codex parity for the same role: the read commands Claude's allowlist grants, the
credential reads and the git --output write it refuses, pull-request heads in local git for
both agents, each agent's brief about its own enforcement, and echo-inspect's full report.

Run from the repo root:  python3 -m unittest discover -s daemon/tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

DAEMON = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DAEMON))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from echo_daemon import adapters, config as config_mod, context, db, wiki_mirror  # noqa: E402
from echo_daemon.inspection import REPORT_TEXT_CHARS, read_task  # noqa: E402
from test_daemon import make_config  # noqa: E402

os.environ.pop("ECHO_STATE_DIR", None)

OUTPUT_DENY = "Bash(git * --output*)"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.cfg.raw["agents"]["cx"] = dict(self.cfg.raw["agents"]["fake"], kind="codex")
        self.conn = db.connect(self.cfg.db_path)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def task(self, agent="fake", profile="read_only", workspace="ws", source="cli"):
        tid = db.create_task(self.conn, objective="look", agent=agent, workspace=workspace,
                             profile=profile, max_attempts=1, timeout_seconds=30, source=source)
        return db.get(self.conn, tid)


class InspectTests(Base):
    def test_returns_the_stored_report_and_final_message(self):
        t = self.task()
        report = {"status": "done", "summary": "found it", "questions": ["which one?"],
                  "verification": "read the file"}
        db.update(self.conn, t["id"], status="done", result_summary="found it",
                  result_json=json.dumps(report), result_text="The full handoff.\n" + "x" * 50)
        events = self.conn.execute("SELECT count(*) FROM events").fetchone()[0]
        view = read_task(self.cfg.db_path, t["id"])
        self.assertEqual(view["report"], report)
        self.assertTrue(view["result_text"].startswith("The full handoff."))
        self.assertFalse(view["result_text_truncated"])
        # Still a fixed shape from a read-only connection: no objective, log path or new rows.
        self.assertNotIn("objective", view)
        self.assertNotIn("log_path", view)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events").fetchone()[0], events)

    def test_long_message_is_cut_and_marked(self):
        t = self.task()
        db.update(self.conn, t["id"], result_text="y" * (REPORT_TEXT_CHARS + 500))
        view = read_task(self.cfg.db_path, t["id"])
        self.assertEqual(len(view["result_text"]), REPORT_TEXT_CHARS)
        self.assertTrue(view["result_text_truncated"])

    def test_no_report_or_a_malformed_one_reads_as_none(self):
        t = self.task()
        view = read_task(self.cfg.db_path, t["id"])
        self.assertIsNone(view["report"])
        self.assertIsNone(view["result_text"])
        for stored in ("{not json", '["a list"]'):
            db.update(self.conn, t["id"], result_json=stored)
            self.assertIsNone(read_task(self.cfg.db_path, t["id"])["report"], stored)

    def test_reviewers_get_no_inspect_rule_and_other_readers_do(self):
        self.cfg.raw["profiles"]["read_only"]["inspect_read"] = True
        ws = self.cfg.workspace("ws")
        adapter = adapters.ClaudeAdapter(self.cfg, self.cfg.agent("fake"))
        has_rule = lambda cmd: any(str(config_mod.INSPECT_READONLY) in c for c in cmd)
        self.assertTrue(has_rule(adapter.build(self.task(), ws)))
        self.assertFalse(has_rule(adapter.build(self.task(source="automerge-review"), ws)))


class PullRequestHeadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = self.tmp = Path(self._tmp.name)
        self.cfg = make_config(tmp)
        self.origin, self.repo = tmp / "origin.git", tmp / "repo"
        self.ident = ("-c", "user.email=t@t", "-c", "user.name=t")
        self.git("init", "-q", "--bare", str(self.origin), cwd=tmp)
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "wiki").mkdir()
        (self.repo / "wiki" / "a.md").write_text("v1")
        self.git("add", ".")
        self.git(*self.ident, "commit", "-q", "-m", "v1")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "origin", "main")
        self.cfg.raw["wiki"] = {"repo": str(self.repo), "ref": "origin/main",
                                "mirror": str(tmp / "state" / "wiki-main")}

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def open_pr(self, number, text):
        """A PR on the fake origin: GitHub keeps its head at refs/pull/<N>/head."""
        self.git("checkout", "-q", "-B", "feature", "main")
        (self.repo / "wiki" / "a.md").write_text(text)
        self.git(*self.ident, "commit", "-q", "-am", text)
        head = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "--force", "origin", f"HEAD:refs/pull/{number}/head")
        self.git("checkout", "-q", "main")
        self.git("branch", "-q", "-D", "feature")
        return head

    def test_refresh_brings_every_pr_head_into_local_git(self):
        first = self.open_pr(7, "pr seven")
        with mock.patch.object(wiki_mirror, "reindex"):
            wiki_mirror.refresh(self.cfg)
            self.assertEqual(self.git("rev-parse", "pull/7/head"), first)
            # Readable from a task worktree too, and outside the remote-branch list.
            mirror = self.cfg.wiki_mirror
            self.assertEqual(self.git("rev-parse", "pull/7/head", cwd=mirror), first)
            self.assertIn("pr seven", self.git("show", "pull/7/head:wiki/a.md", cwd=mirror))
            self.assertNotIn("pull", self.git("branch", "-r"))
            # A PR that gets new commits (a force-push included) is followed.
            second = self.open_pr(7, "pr seven, fixed")
            wiki_mirror.refresh(self.cfg)
            self.assertEqual(self.git("rev-parse", "pull/7/head"), second)

    def test_pr_fetch_failure_never_stops_the_mirror(self):
        real = wiki_mirror._git

        def flaky(repo, *args, **kw):
            if wiki_mirror.PR_HEADS in args:
                raise subprocess.CalledProcessError(128, "git", stderr="fatal: couldn't find remote ref")
            return real(repo, *args, **kw)
        with mock.patch.object(wiki_mirror, "reindex"), mock.patch.object(wiki_mirror, "_git", flaky), \
                self.assertLogs("echo-wiki", level="WARNING") as logs:
            moved = wiki_mirror.refresh(self.cfg)
        self.assertEqual(moved, self.git("rev-parse", "origin/main"))
        self.assertTrue((self.cfg.wiki_mirror / "wiki" / "a.md").exists())
        self.assertIn("pull request heads", logs.output[0])


class BriefTests(Base):
    PR_HINT = "pull/<N>/head"

    def brief(self, t, ws=None):
        ws = ws or self.cfg.workspace(t["workspace"])
        return context.tools_section(self.cfg, t, self.cfg.profile(t["profile"]), ws)

    def in_wiki_repo(self):
        ws = self.cfg.workspace("ws")
        self.cfg.raw["wiki"] = {"repo": str(ws["path"]), "mirror": str(self.tmp / "mirror")}
        return ws

    def test_codex_is_told_its_sandbox_has_no_network(self):
        text = " ".join(self.brief(self.task(agent="cx")))
        self.assertIn("without internet access", text)
        self.assertIn("local git", text)
        self.assertNotIn("Bash runs only", text)

    def test_claude_is_told_what_its_allowlist_refuses(self):
        text = " ".join(self.brief(self.task(agent="fake")))
        self.assertIn("Bash runs only this profile's allowed commands", text)
        self.assertIn("Read, Glob and Grep", text)
        self.assertNotIn("internet", text)

    def test_sandboxed_profiles_get_the_same_words_for_both_agents(self):
        prof = self.cfg.raw["profiles"]["read_only"]
        prof.update(sandbox_bash=True, sandbox_readonly=True)
        claude, cx = (" ".join(self.brief(self.task(agent=a))) for a in ("fake", "cx"))
        self.assertEqual(claude, cx)
        for part in ("Any program may run", "only to temp folders", "can't read credentials", "no internet"):
            self.assertIn(part, claude)
        prof.pop("sandbox_readonly")                      # a writing sandbox (wiki_pr, echo_dev)
        self.assertIn("only to your working folder and temp folders", " ".join(self.brief(self.task(agent="cx"))))
        prof.update(sandbox_readonly=True, github_read=True)   # only Claude has the GitHub wrapper
        self.assertIn("except the read-only GitHub wrapper", " ".join(self.brief(self.task(agent="fake"))))
        self.assertNotIn("wrapper", " ".join(self.brief(self.task(agent="cx"))))

    def test_both_agents_are_pointed_at_local_pr_heads_in_the_wiki_repo_only(self):
        for agent in ("fake", "cx"):
            self.assertNotIn(self.PR_HINT, " ".join(self.brief(self.task(agent=agent))), agent)
        ws = self.in_wiki_repo()
        for agent in ("fake", "cx"):
            self.assertIn(self.PR_HINT, " ".join(self.brief(self.task(agent=agent), ws)), agent)
        # A task worktree of that repo counts as the repo.
        worktree = dict(ws, path=self.tmp / "wt", repo_path=ws["path"])
        self.assertIn(self.PR_HINT, " ".join(self.brief(self.task(), worktree)))

    def test_a_review_keeps_its_pinned_commits(self):
        ws = self.in_wiki_repo()
        for agent in ("fake", "cx"):
            lines = self.brief(self.task(agent=agent, source="automerge-review"), ws)
            self.assertTrue(lines, agent)                       # how its tools behave: yes
            self.assertNotIn(self.PR_HINT, " ".join(lines), agent)   # a ref that may have moved: no

    def test_full_access_profiles_get_no_restriction_text(self):
        self.cfg.raw["profiles"]["read_only"].update(claude_permission_mode="bypassPermissions",
                                                    codex_sandbox="danger-full-access")
        for agent in ("fake", "cx"):
            self.assertEqual(self.brief(self.task(agent=agent)), [], agent)

    def test_the_section_is_part_of_the_prompt(self):
        t = self.task(agent="cx")
        self.assertIn("without internet access", context.build_prompt(self.cfg, t, ws=self.cfg.workspace("ws")))


class ShippedConfigTests(unittest.TestCase):
    """The shipped read-only profile after the command lists were replaced by the sandbox both
    agents share (tests/test_sandbox_parity.py covers that sandbox)."""

    @classmethod
    def setUpClass(cls):
        cls.real = config_mod.load(config_mod.DEFAULT_CONFIG)

    def test_config_checks_stay_clean_and_read_only_is_not_self_development(self):
        self.assertEqual(self.real.check(), [])
        self.assertFalse(self.real._is_self_development(self.real.profile("read_only")))
        self.assertEqual(self.real.launch_problems("force_hq", "read_only"), [])

    def test_credentials_stay_unreadable_in_read_only(self):
        reads = self.real.profile("read_only")["protected_reads"]
        self.assertEqual(reads, self.real.profile("echo_dev")["protected_reads"])
        denied = self.real.claude_read_denies("read_only")
        self.assertIn(f"Read(/{config_mod.expand('~/Library/Application Support/Echo/mcp_token')})", denied)


if __name__ == "__main__":
    unittest.main()
