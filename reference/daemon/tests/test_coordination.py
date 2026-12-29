"""Coordination between concurrent workstreams (echo_daemon/coordination.py): claim
handoffs, staged shared docs, research-first steps and the scheduler's writer cap.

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

DAEMON = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DAEMON))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from echo_daemon import approvals, coordination as co, db, mcp_server  # noqa: E402
from echo_daemon.runner import Daemon  # noqa: E402
from test_daemon import make_config  # noqa: E402

os.environ.pop("ECHO_STATE_DIR", None)
CHANGELOG = "CodexAssistance/ECHO_CHANGELOG.md"
FEATURES = "CodexAssistance/ECHO_FEATURES.md"


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.ws = self.tmp / "ws"
        (self.ws / "CodexAssistance").mkdir()
        (self.ws / CHANGELOG).write_text("## Nov 29 - older\nold entry\n")
        (self.ws / FEATURES).write_text("# Features\n\n## Combat\nline a\nline b\nline c\n\n## Camp\nline d\n")
        r = self.cfg.raw
        r["agents"]["fake2"] = dict(r["agents"]["fake"])
        r["approvals"] = {"mac_dialog": False, "voice_categories": [],
                          "categories": {"vcs": {"summary": "check-ins"}}}
        r["profiles"]["dev"] = {"description": "parity", "approvals": True,
                                "claude_permission_mode": "bypassPermissions", "claude_mcp": "owner",
                                "claude_allowed": [], "claude_disallowed": [],
                                "codex_sandbox": "danger-full-access"}
        r["workspaces"]["dev"] = {"path": str(self.ws), "lock": "dev", "lock_per_agent": True,
                                  "staging": {"fake": "Temp/Stage-A", "fake2": "Temp/Stage-B"},
                                  "allowed_profiles": ["dev"], "skill_dirs": [], "read_first": [],
                                  "extra_dirs": [], "rules": "Shared: {shared_docs}.",
                                  "shared_docs": [CHANGELOG, FEATURES],
                                  "doc_entries": {CHANGELOG: "top"},
                                  "research": "ws:reader"}
        r["mcp"]["voice"].update(agents=["fake", "fake2"], allowed=["ws:reader", "dev:dev"],
                                 single_workstream=["dev"], max_active=5, max_per_day=40)
        self.d = Daemon(self.cfg)
        self.conn = self.d.conn

    def tearDown(self):
        os.environ.pop("ECHO_TASK_ID", None)
        for r in self.d.running.values():
            try:
                os.killpg(r.pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        self._tmp.cleanup()

    def submit(self, objective, agent="fake", workspace="dev", profile="dev", **kw):
        return db.create_task(self.conn, objective=objective, agent=agent, workspace=workspace,
                              profile=profile, max_attempts=1, timeout_seconds=30, **kw)

    def run_until(self, tid, statuses=db.TERMINAL, limit=30):
        end = time.time() + limit
        while time.time() < end:
            self.d.tick()
            t = db.get(self.conn, tid)
            if t["status"] in statuses:
                return t
            time.sleep(0.05)
        self.fail(f"task {tid} stuck in {db.get(self.conn, tid)['status']}")

    def row(self, tid):
        return db.get(self.conn, tid)

    def pending_approval(self, tid):
        """Claims of a stopped workstream are kept for unfinished work: here, an owner approval."""
        self.conn.execute("INSERT INTO approvals(task_id,category,action,status,created_at,updated_at) "
                          "VALUES (?,?,?,?,?,?)", (tid, 'vcs', 'check in', 'pending', time.time(), time.time()))

    def waiting_holder(self, paths):
        """A workstream that claimed paths and now waits on an owner approval (claims kept)."""
        a = self.submit("ASK")
        self.pending_approval(a)
        approvals.claim(self.cfg, self.conn, self.row(a), paths)
        self.assertEqual(self.run_until(a)["status"], "needs_decision")
        return a

    def live(self, root=None):
        return [c["path"] for c in approvals.active_claims(self.conn, "dev") if root in (None, c["root_task"])]

    # ---- claims ------------------------------------------------------------
    def test_shared_docs_are_never_claimed_but_old_claims_survive(self):
        a = self.row(self.submit("x"))
        for p in (CHANGELOG, "CodexAssistance", "CodexAssistance/"):
            with self.assertRaisesRegex(ValueError, "shared docs are never claimed"):
                approvals.claim(self.cfg, self.conn, a, [p])
        approvals.claim(self.cfg, self.conn, a, ["CodexAssistance/PARALLEL_WORK.md"])  # narrower is fine
        # A claim taken before shared docs existed stays valid; re-claiming it isn't refused.
        doc = str((self.ws / CHANGELOG).resolve())
        self.conn.execute("INSERT INTO claims(root_task, task_id, workspace, path, created_at) VALUES (?,?,?,?,?)",
                          (a["id"], a["id"], "dev", doc, time.time()))
        approvals.claim(self.cfg, self.conn, a, [CHANGELOG])
        self.assertIn(doc, self.live(a["id"]))

    def test_unclaim_gives_back_only_own_claims(self):
        a, b = self.row(self.submit("x")), self.row(self.submit("y", agent="fake2"))
        approvals.claim(self.cfg, self.conn, a, ["Assets/Combat", "Assets/Camp"])
        with self.assertRaisesRegex(ValueError, "not claimed by this workstream"):
            co.unclaim(self.cfg, self.conn, b, ["Assets/Combat"])
        co.unclaim(self.cfg, self.conn, a, ["Assets/Combat"])
        approvals.claim(self.cfg, self.conn, b, ["Assets/Combat/Hit.cs"])     # free for others now
        self.assertEqual(len(self.live(a["id"])), 1)
        row = self.conn.execute("SELECT * FROM claim_handoffs").fetchone()
        self.assertEqual((row["from_root"], row["to_root"], row["by"]), (a["id"], None, f"task #{a['id']}"))

    def test_repeated_claims_are_released_and_handed_off_completely(self):
        # approvals.claim lets a workstream claim the same path again (a resumed step does).
        a, b = self.row(self.submit("x")), self.row(self.submit("y", agent="fake2"))
        approvals.claim(self.cfg, self.conn, a, ["Assets/Combat"])
        approvals.claim(self.cfg, self.conn, a, ["Assets/Combat"])
        self.assertEqual(len(self.live(a["id"])), 1)                              # ... and holds it once
        self.conn.execute("INSERT INTO claims(root_task,task_id,workspace,path,created_at) SELECT root_task,"
                          "task_id,workspace,path,created_at FROM claims")       # rows from before Dec 16, 2026
        co.unclaim(self.cfg, self.conn, a, ["Assets/Combat", "Assets/Combat/"])   # same path twice
        self.assertEqual(self.live(a["id"]), [])
        approvals.claim(self.cfg, self.conn, b, ["Assets/Combat"])                # really free
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM claim_handoffs").fetchone()[0], 2)
        # Handoff: every duplicate row of the holder goes; the recipient gets exactly one.
        h = self.waiting_holder(["Assets/Camp"])
        self.conn.execute("INSERT INTO claims(root_task,task_id,workspace,path,created_at) SELECT root_task,"
                          "task_id,workspace,path,created_at FROM claims WHERE root_task=? AND released_at IS NULL", (h,))
        self.assertEqual(len(self.live(h)), 2)
        t = self.submit("ASK", agent="fake2")
        self.run_until(t)
        co.handoff(self.cfg, self.conn, h, ["Assets/Camp", "Assets/Camp"], to_task=t)
        camp = str((self.ws / "Assets/Camp").resolve())
        self.assertEqual(self.live(h), [])
        self.assertEqual(self.live(t), [camp])

    def test_handoff_refused_while_holder_is_live(self):
        a = self.submit("SLEEP 3")
        approvals.claim(self.cfg, self.conn, self.row(a), ["Assets/Combat"])
        with self.assertRaisesRegex(ValueError, "claims are live"):        # queued counts as live
            co.handoff(self.cfg, self.conn, a, ["Assets/Combat"])
        self.run_until(a, statuses=("running",))
        with self.assertRaisesRegex(ValueError, "claims are live"):
            co.handoff(self.cfg, self.conn, a, ["Assets/Combat"])
        self.assertEqual(len(self.live(a)), 1)

    def test_handoff_from_waiting_workstream_moves_claims_and_tells_both(self):
        (self.ws / "Assets").mkdir()
        (self.ws / "Assets/Hit.cs").write_text("v1")
        a = self.waiting_holder(["Assets/Hit.cs", "Assets/Camp"])
        b = self.submit("ASK", agent="fake2")
        self.assertEqual(self.run_until(b)["status"], "needs_decision")
        with self.assertRaisesRegex(ValueError, "holds no claim on exactly"):   # no partial folders
            co.handoff(self.cfg, self.conn, a, ["Assets/Camp/Tent.cs"], to_task=b)
        os.environ["ECHO_TASK_ID"] = str(b)
        with self.assertRaisesRegex(ValueError, "can't be done from inside an Echo task"):
            co.handoff(self.cfg, self.conn, a, ["Assets/Hit.cs"], to_task=b)
        os.environ.pop("ECHO_TASK_ID")
        r = co.handoff(self.cfg, self.conn, a, ["Assets/Hit.cs"], to_task=b)
        hit = str((self.ws / "Assets/Hit.cs").resolve())
        self.assertEqual((r["from"], r["to"], r["paths"]), (a, b, [hit]))
        self.assertEqual(self.live(b), [hit])
        self.assertEqual(len(self.live(a)), 1)                                   # Camp stays with a
        with self.assertRaisesRegex(ValueError, "already claimed"):
            approvals.claim(self.cfg, self.conn, self.row(a), ["Assets/Hit.cs"])
        # Both hear about it on their next step; a also learns the file changed meanwhile.
        (self.ws / "Assets/Hit.cs").write_text("v2 by b")
        fa = db.create_followup(self.conn, self.row(a), "go on", source="cli")
        fb = db.create_followup(self.conn, self.row(b), "go on", source="cli")
        self.run_until(fa)
        self.run_until(fb)
        oa, ob = self.row(fa)["objective"], self.row(fb)["objective"]
        self.assertIn(f"handed your claim(s) on {hit} to task #{b}", oa)
        self.assertIn(f"Changed since then: {hit}", oa)
        self.assertIn(f"handed you task #{a}'s claim(s)", ob)
        # Delivered once only.
        fa2 = db.create_followup(self.conn, self.row(fa), "more", source="cli")
        self.run_until(fa2)
        self.assertNotIn("coordination notices", self.row(fa2)["objective"])

    def test_handoff_checks_target_and_third_parties(self):
        a = self.waiting_holder(["Assets/Combat"])
        done = self.submit("x", agent="fake2")
        self.run_until(done)
        with self.assertRaisesRegex(ValueError, "has ended"):
            co.handoff(self.cfg, self.conn, a, ["Assets/Combat"], to_task=done)
        with self.assertRaisesRegex(ValueError, "same workstream"):
            co.handoff(self.cfg, self.conn, a, ["Assets/Combat"], to_task=a)
        # Back to the pool: anyone may claim it afterwards.
        co.handoff(self.cfg, self.conn, a, ["Assets/Combat"])
        self.assertEqual(self.live(a), [])
        approvals.claim(self.cfg, self.conn, self.row(self.submit("y", agent="fake2")), ["Assets/Combat"])

    # ---- shared docs -------------------------------------------------------
    def stage_edit(self, task, doc, change):
        draft = co.begin(self.cfg, self.conn, self.row(task), doc)
        self.assertTrue(str(draft).endswith(f"Temp/EchoDocDrafts/task-{task}/{doc}"))
        draft.write_text(change(draft.read_text()))
        return co.stage(self.cfg, self.conn, self.row(task), doc)

    def status(self, uid):
        return self.conn.execute("SELECT * FROM doc_updates WHERE id=?", (uid,)).fetchone()

    def test_permission_block_is_durable_and_other_documents_continue(self):
        from unittest.mock import patch
        first = self.submit('first'); second = self.submit('second'); third = self.submit('third')
        blocked = self.stage_edit(first, FEATURES, lambda text: text+'\nfirst addition\n')
        queued = self.stage_edit(second, FEATURES, lambda text: text+'\nsecond addition\n')
        independent = self.stage_edit(third, CHANGELOG, lambda text: text+'\nindependent entry\n')
        for tid in (first, second, third):
            db.update(self.conn, tid, status='done')
        original = co._apply
        calls = []
        def apply(cfg, conn, update, notify=None):
            calls.append(update['id'])
            if update['id'] == blocked:
                raise PermissionError('fixture access denied')
            return original(cfg, conn, update, notify)
        with patch.object(co, '_apply', apply):
            co.integrate(self.cfg, self.conn)
            co.integrate(self.cfg, self.conn)
        self.assertEqual(calls.count(blocked), 1)
        self.assertNotIn(queued, calls)
        self.assertEqual(self.status(blocked)['status'], 'blocked')
        self.assertEqual(self.status(independent)['status'], 'applied')
        os.environ['ECHO_TASK_ID'] = str(first)
        try:
            with self.assertRaises(ValueError):
                co.mark_ready(self.conn, blocked)
        finally:
            os.environ.pop('ECHO_TASK_ID', None)
        co.mark_ready(self.conn, blocked)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM doc_access_blocks').fetchone()[0], 0)
        co.integrate(self.cfg, self.conn)
        self.assertEqual(self.status(blocked)['status'], 'applied')

    def test_releasing_permission_block_does_not_revive_terminal_proposal(self):
        tid = self.submit('first')
        uid = self.stage_edit(tid, FEATURES, lambda text: text+'\naddition\n')
        self.conn.execute("UPDATE doc_updates SET status='dropped' WHERE id=?", (uid,))
        self.conn.execute('INSERT INTO doc_access_blocks VALUES (?,?,?)', (self.status(uid)['doc'], 'denied', time.time()))
        co.mark_ready(self.conn, uid)
        self.assertEqual(self.status(uid)['status'], 'dropped')

    def test_staged_edit_waits_for_done_then_merges_with_concurrent_change(self):
        t = self.submit("SLEEP 1")
        uid = self.stage_edit(t, FEATURES, lambda s: s.replace("line a", "line a (Runes)"))
        co.integrate(self.cfg, self.conn)
        self.assertEqual(self.status(uid)["status"], "staged")                  # step not done yet
        # Someone else changes another part of the doc meanwhile.
        doc = self.ws / FEATURES
        doc.write_text(doc.read_text().replace("line d", "line d (Camp v2)"))
        self.run_until(t)
        self.d.tick()
        u = self.status(uid)
        self.assertEqual(u["status"], "applied", u["detail"])
        text = doc.read_text()
        self.assertIn("line a (Runes)", text)
        self.assertIn("line d (Camp v2)", text)                                 # nothing lost
        self.assertEqual(u["after"], text)
        self.assertIn("line d (Camp v2)", u["before"])                          # rollback copy

    def test_conflicting_edit_is_held_and_doc_untouched(self):
        t = self.submit("x")
        self.run_until(t)
        uid = self.stage_edit(t, FEATURES, lambda s: s.replace("line b", "line b (mine)"))
        doc = self.ws / FEATURES
        doc.write_text(doc.read_text().replace("line b", "line b (theirs)"))
        before = doc.read_bytes()
        seen = []
        co.integrate(self.cfg, self.conn, notify=lambda title, msg: seen.append(title))
        u = self.status(uid)
        self.assertEqual(u["status"], "conflict")
        self.assertEqual(doc.read_bytes(), before)
        self.assertEqual(len(seen), 1)
        self.assertIn("line b (mine)", u["proposed"])                           # kept for the re-draft
        f = db.create_followup(self.conn, self.row(t), "go on", source="cli")
        self.run_until(f)
        self.assertIn(f"staged update #{uid}", self.row(f)["objective"])
        co.drop(self.conn, uid, by_task=f)
        self.assertEqual(self.status(uid)["status"], "dropped")

    def test_changelog_entries_go_on_top_one_at_a_time(self):
        a, b = self.submit("x"), self.submit("y", agent="fake2")
        self.run_until(a)
        self.run_until(b)
        u1 = co.entry(self.cfg, self.conn, self.row(a), CHANGELOG, "## Nov 30 - A\nfirst\n")
        u2 = co.entry(self.cfg, self.conn, self.row(b), CHANGELOG, "## Nov 30 - B\nsecond")
        results = co.integrate(self.cfg, self.conn)
        self.assertEqual(results, [(u1, "applied"), (u2, "applied")])
        self.assertEqual((self.ws / CHANGELOG).read_text(),
                         "## Nov 30 - B\nsecond\n\n## Nov 30 - A\nfirst\n\n## Nov 29 - older\nold entry\n")
        self.assertEqual(co.integrate(self.cfg, self.conn), [])                 # nothing re-applied

    def test_doc_claimed_by_another_workstream_waits_for_it(self):
        holder = self.submit("ASK", agent="fake2")
        self.pending_approval(holder)
        doc = str((self.ws / CHANGELOG).resolve())    # a claim from before shared docs existed
        self.conn.execute("INSERT INTO claims(root_task, task_id, workspace, path, created_at) VALUES (?,?,?,?,?)",
                          (holder, holder, "dev", doc, time.time()))
        self.run_until(holder)
        t = self.submit("x")
        self.run_until(t)
        uid = co.entry(self.cfg, self.conn, self.row(t), CHANGELOG, "## Nov 30 - new\nx")
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "waiting")])
        self.assertIn(f"task #{holder} still claims", self.status(uid)["detail"])
        self.assertNotIn("new", (self.ws / CHANGELOG).read_text())
        co.handoff(self.cfg, self.conn, holder, [CHANGELOG])                     # owner frees it
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "applied")])

    def test_doc_rules_begin_twice_and_owner_release(self):
        t = self.submit("CRASH")
        with self.assertRaisesRegex(ValueError, "not a shared doc"):
            co.begin(self.cfg, self.conn, self.row(t), "CodexAssistance/OTHER.md")
        co.begin(self.cfg, self.conn, self.row(t), FEATURES)
        with self.assertRaisesRegex(ValueError, "already drafting"):
            co.begin(self.cfg, self.conn, self.row(t), FEATURES)
        with self.assertRaisesRegex(ValueError, "unchanged"):
            co.stage(self.cfg, self.conn, self.row(t), FEATURES)
        draft = co.begin(self.cfg, self.conn, self.row(t), FEATURES, restart=True)
        draft.write_text(draft.read_text() + "\n## New\nz\n")
        uid = co.stage(self.cfg, self.conn, self.row(t), FEATURES)
        self.assertEqual(self.run_until(t)["status"], "failed")
        self.d.tick()
        self.assertEqual(self.status(uid)["status"], "staged")                  # failed step: owner decides
        co.mark_ready(self.conn, uid)
        self.d.tick()
        self.assertEqual(self.status(uid)["status"], "applied")
        self.assertIn("## New", (self.ws / FEATURES).read_text())

    # ---- the doc write: recorded first, original kept, interruptions reconciled --
    def leftovers(self, p):
        return sorted(x.name for x in p.parent.iterdir() if ".echo-" in x.name)

    def ready_entry(self, text="## Nov 30 - echo\ne"):
        t = self.submit("x")
        self.run_until(t)
        return co.entry(self.cfg, self.conn, self.row(t), CHANGELOG, text)

    def writes(self, uid):
        return self.conn.execute("SELECT * FROM doc_writes WHERE update_id=? ORDER BY id", (uid,)).fetchall()

    def test_write_keeps_the_original_in_a_backup(self):
        t = self.submit("x")
        self.run_until(t)
        doc = self.ws / FEATURES
        doc.write_bytes(b"# Features\r\n## Combat\r\nline a\r\n")
        draft = co.begin(self.cfg, self.conn, self.row(t), FEATURES)
        draft.write_bytes(draft.read_bytes().replace(b"line a", b"line A"))
        uid = co.stage(self.cfg, self.conn, self.row(t), FEATURES)
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "applied")])
        self.assertEqual(doc.read_bytes(), b"# Features\r\n## Combat\r\nline A\r\n")   # line endings kept
        [w] = self.writes(uid)
        self.assertEqual(w["state"], "applied")
        backup = Path(w["backup"])
        self.assertTrue(str(backup).startswith(str(self.cfg.state_dir / "doc-backups" / f"update-{uid}")))
        self.assertEqual(backup.read_bytes(), b"# Features\r\n## Combat\r\nline a\r\n")
        self.assertEqual(self.status(uid)["before"], "# Features\r\n## Combat\r\nline a\r\n")
        self.assertEqual(self.leftovers(doc), [])
        merged, n = co.merge3("1\n2\n3\n4\n5\n", "1\n2\n3\n4\n5\n", "1\n2\n3\n4\n5\n6\n")
        self.assertEqual((merged, n), ("1\n2\n3\n4\n5\n6\n", 0))

    def test_save_before_the_rename_is_not_overwritten(self):
        from unittest import mock
        uid = self.ready_entry()
        doc = self.ws / CHANGELOG
        real = os.rename

        def owner_saves_first(src, dst):          # in place, after the merge read the doc
            Path(src).write_text("## Nov 30 - owner\no\n")
            real(src, dst)
        with mock.patch.object(co.os, "rename", owner_saves_first):
            self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "retry")])
        self.assertEqual(doc.read_text(), "## Nov 30 - owner\no\n")
        [w] = self.writes(uid)
        self.assertEqual((w["state"], Path(w["backup"]).read_text()), ("aborted", "## Nov 30 - owner\no\n"))
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "applied")])
        self.assertEqual(self.status(uid)["before"], "## Nov 30 - owner\no\n")
        self.assertTrue(doc.read_text().startswith("## Nov 30 - echo\ne\n\n## Nov 30 - owner"))

    def test_save_during_the_swap_is_kept_and_merged_next_time(self):
        from unittest import mock
        t = self.submit("x")
        self.run_until(t)
        uid = co.entry(self.cfg, self.conn, self.row(t), CHANGELOG, "## Nov 30 - echo\ne")
        doc = self.ws / CHANGELOG
        real = os.rename

        def owner_saves_new_file(src, dst):       # an editor's atomic save while the doc is set aside
            real(src, dst)
            if Path(src).name == doc.name:        # (Echo uses the resolved path: /private/var on macOS)
                doc.write_text("## Nov 30 - owner\no\n\n## Nov 29 - older\nold entry\n")
        with mock.patch.object(co.os, "rename", owner_saves_new_file):
            self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "retry")])
        self.assertIn("owner", doc.read_text())
        self.assertNotIn("echo", doc.read_text())
        self.assertEqual(self.leftovers(doc), [])
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "applied")])
        text = doc.read_text()
        self.assertTrue(text.startswith("## Nov 30 - echo\ne\n\n## Nov 30 - owner\no\n"), text)

    def test_failed_link_puts_the_original_back_and_retry_keeps_history(self):
        import errno
        from unittest import mock
        t = self.submit("x")
        self.run_until(t)
        uid = co.entry(self.cfg, self.conn, self.row(t), CHANGELOG, "## Nov 30 - echo\ne")
        doc = self.ws / CHANGELOG
        history = doc.read_text()
        real = os.link

        calls = []

        def disk_full_once(src, dst):             # placing the new version fails; restoring works
            calls.append(dst)
            if len(calls) == 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(src, dst)
        with mock.patch.object(co.os, "link", disk_full_once):
            self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "error")])
        self.assertEqual(doc.read_text(), history)                 # restored at once
        self.assertEqual(self.status(uid)["status"], "ready")
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "applied")])
        self.assertEqual(self.status(uid)["before"], history)
        self.assertEqual(doc.read_text(), "## Nov 30 - echo\ne\n\n" + history)
        ws = self.writes(uid)
        self.assertEqual([w["state"] for w in ws], ["aborted", "applied"])
        self.assertTrue(all(Path(w["backup"]).read_text() == history for w in ws))   # both kept

    def test_interruption_after_the_replacement_keeps_the_original_before(self):
        from unittest import mock
        uid = self.ready_entry()
        doc = self.ws / CHANGELOG
        history = doc.read_text()
        with mock.patch.object(co, "_finish", side_effect=RuntimeError("daemon stopped")):
            self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "error")])
        new = "## Nov 30 - echo\ne\n\n" + history
        self.assertEqual(doc.read_text(), new)                      # replaced, not yet recorded
        self.assertEqual((self.status(uid)["status"], self.writes(uid)[0]["state"]), ("ready", "prepared"))
        # The retry reconciles from the record: before is the original, not the written doc.
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "applied")])
        u = self.status(uid)
        self.assertEqual((u["before"], u["after"]), (history, new))
        self.assertEqual(doc.read_text(), new)                      # the entry isn't added twice
        self.assertEqual([w["state"] for w in self.writes(uid)], ["applied"])

    def test_crash_with_the_doc_missing_restores_it_from_the_backup(self):
        import errno
        from unittest import mock
        uid = self.ready_entry()
        doc = self.ws / CHANGELOG
        history = doc.read_text()

        def no_links(src, dst):                   # even restoring fails (as if the daemon died)
            raise OSError(errno.EIO, "I/O error")
        with mock.patch.object(co.os, "link", no_links):
            self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "error")])
        self.assertFalse(doc.exists())
        self.assertEqual(Path(self.writes(uid)[0]["backup"]).read_text(), history)
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "applied")])
        self.assertEqual(self.status(uid)["before"], history)
        self.assertEqual(doc.read_text(), "## Nov 30 - echo\ne\n\n" + history)

    def test_failed_write_then_drop_then_another_entry_keeps_the_history(self):
        import errno
        from unittest import mock
        uid = self.ready_entry("## Nov 30 - first\n1")
        doc = self.ws / CHANGELOG
        history = doc.read_text()

        def no_links(src, dst):                   # replacing and restoring both fail
            raise OSError(errno.EIO, "I/O error")
        with mock.patch.object(co.os, "link", no_links):
            self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "error")])
        self.assertFalse(doc.exists())
        with self.assertRaisesRegex(ValueError, "unfinished write"):
            co.drop(self.conn, uid)                # refused while its write is unfinished
        # An update dropped before this check existed: its write must still be settled.
        self.conn.execute("UPDATE doc_updates SET status='dropped' WHERE id=?", (uid,))
        u2 = self.ready_entry("## Dec 1 - second\n2")
        self.assertEqual(co.integrate(self.cfg, self.conn), [(u2, "applied")])
        self.assertEqual(doc.read_text(), "## Dec 1 - second\n2\n\n" + history)   # history intact
        self.assertEqual(self.status(u2)["before"], history)
        self.assertEqual([w["state"] for w in self.writes(uid)], ["aborted"])
        self.assertEqual(self.status(uid)["status"], "dropped")

    def test_write_failing_earlier_in_the_same_pass_is_settled_before_the_next_update(self):
        import errno
        from unittest import mock
        ta, tb = self.submit("x"), self.submit("y", agent="fake2")
        self.run_until(ta)
        self.run_until(tb)                         # (no updates yet, so the daemon's ticks merge nothing)
        a = co.entry(self.cfg, self.conn, self.row(ta), CHANGELOG, "## A\na")
        b = co.entry(self.cfg, self.conn, self.row(tb), CHANGELOG, "## B\nb")
        doc = self.ws / CHANGELOG
        history = doc.read_text()
        real = os.link
        calls = []

        def first_two_fail(src, dst):             # a's replacement and its restore both fail
            calls.append(dst)
            if len(calls) <= 2:
                raise OSError(errno.EIO, "I/O error")
            return real(src, dst)
        with mock.patch.object(co.os, "link", first_two_fail):
            self.assertEqual(co.integrate(self.cfg, self.conn), [(a, "error"), (b, "applied")])
        self.assertEqual(doc.read_text(), "## B\nb\n\n" + history)           # b went onto the restored doc
        self.assertEqual(co.integrate(self.cfg, self.conn), [(a, "applied")])
        self.assertEqual(doc.read_text(), "## A\na\n\n## B\nb\n\n" + history)

    def test_missing_doc_with_an_unsettled_write_is_not_recreated(self):
        import errno
        from unittest import mock
        uid = self.ready_entry()
        doc = self.ws / CHANGELOG

        def no_links(src, dst):
            raise OSError(errno.EIO, "I/O error")
        with mock.patch.object(co.os, "link", no_links):
            co.integrate(self.cfg, self.conn)
        Path(self.writes(uid)[0]["backup"]).rename(self.tmp / "moved-away")   # the backup is gone too
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "conflict")])
        u2 = self.ready_entry("## Dec 1\nx")
        self.assertEqual(co.integrate(self.cfg, self.conn), [(u2, "waiting")])
        self.assertFalse(doc.exists())                                       # not recreated from scratch
        self.assertIn("needs the owner", self.status(u2)["detail"])
        from echo_daemon import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["--config", str(self.cfg.path), "docs", "show", str(uid), "--before"])
        self.assertIn("old entry", out.getvalue())                           # the history is recoverable

    def test_interrupted_write_the_doc_moved_on_from_is_left_for_the_owner(self):
        from unittest import mock
        uid = self.ready_entry()
        doc = self.ws / CHANGELOG
        history = doc.read_text()
        with mock.patch.object(co, "_finish", side_effect=RuntimeError("daemon stopped")):
            co.integrate(self.cfg, self.conn)
        doc.write_text("the owner rewrote it\n")
        seen = []
        self.assertEqual(co.integrate(self.cfg, self.conn, notify=lambda t, m: seen.append(m)),
                         [(uid, "conflict")])
        self.assertEqual(doc.read_text(), "the owner rewrote it\n")  # untouched
        self.assertEqual(len(seen), 1)
        [w] = self.writes(uid)
        self.assertEqual((w["state"], w["before"], Path(w["backup"]).read_text()),
                         ("needs_owner", history, history))      # the snapshot survives twice

    def test_open_handle_writes_land_in_the_kept_backup(self):
        from unittest import mock
        uid = self.ready_entry()
        doc = self.ws / CHANGELOG
        history = doc.read_text()
        handle = open(doc, "a")                    # someone has the old file open
        real = os.link
        seen = []

        def late_write(src, dst):                  # after the new version is in place
            real(src, dst)
            handle.write("late line\n")
            handle.flush()
        try:
            with mock.patch.object(co.os, "link", late_write):
                self.assertEqual(co.integrate(self.cfg, self.conn, notify=lambda t, m: seen.append(m)),
                                 [(uid, "applied")])
            handle.write("after it returned\n")    # and after the write has finished
            handle.flush()
        finally:
            handle.close()
        backup = Path(self.writes(uid)[0]["backup"])
        self.assertEqual(backup.read_text(), history + "late line\nafter it returned\n")
        self.assertNotIn("late line", doc.read_text())
        self.assertIn(str(backup), self.status(uid)["detail"])
        self.assertEqual(len(seen), 1)

    def test_no_path_deletes_a_backup(self):
        import errno
        from unittest import mock
        deleted = []
        real_unlink, real_remove = Path.unlink, os.remove

        def record_unlink(p, *a, **k):
            deleted.append(str(p))
            return real_unlink(p, *a, **k)

        def record_remove(p, *a, **k):
            deleted.append(str(p))
            return real_remove(p, *a, **k)
        with mock.patch.object(Path, "unlink", record_unlink), mock.patch.object(co.os, "remove", record_remove), \
                mock.patch.object(co.os, "unlink", record_remove):
            u1 = self.ready_entry("## a\n1")
            co.integrate(self.cfg, self.conn)                       # clean write
            u2 = self.ready_entry("## b\n2")
            real_link = os.link
            fails = iter([True])

            def fail_first(src, dst):
                if next(fails, False):
                    raise OSError(errno.ENOSPC, "full")
                return real_link(src, dst)
            with mock.patch.object(co.os, "link", fail_first):
                co.integrate(self.cfg, self.conn)                   # failed write, restored
            co.integrate(self.cfg, self.conn)                       # retry
        backups = [w["backup"] for u in (u1, u2) for w in self.writes(u)]
        self.assertEqual(len(backups), 3)
        self.assertTrue(all(Path(b).exists() for b in backups))
        self.assertFalse(set(deleted) & set(backups))
        self.assertTrue(all(d.endswith(".tmp") for d in deleted), deleted)   # only Echo's temp copies

    def test_rules_name_the_shared_docs(self):
        t = self.run_until(self.submit("x"))
        prompt = Path(t["log_path"]).with_suffix("").with_suffix(".prompt.md").read_text()
        self.assertIn(f"Shared: {CHANGELOG}, {FEATURES}.", prompt)
        self.assertIn("echoctl docs", prompt)

    # ---- research first ----------------------------------------------------
    def test_research_runs_beside_a_busy_writer_and_feeds_the_edit(self):
        busy = self.submit("SLEEP 2")                       # holds the fake writer lock
        self.run_until(busy, statuses=("running",))
        rid, eid = co.research_first(
            self.cfg, self.conn, objective="Change the combat HUD", agent="fake", workspace="dev",
            profile="dev", source="cli", research_limits={"timeout_seconds": 30},
            edit_limits={"timeout_seconds": 30})
        r = self.run_until(rid)
        self.assertEqual(r["status"], "done")
        self.assertEqual((r["workspace"], r["profile"]), ("ws", "reader"))
        self.assertIn("Research first", r["objective"])
        self.assertNotEqual(self.row(busy)["status"], "done")                   # ran while the writer did
        e = self.run_until(eid)
        self.assertEqual(e["status"], "done")
        self.assertIn(f"## Research findings (read-only task #{rid})", e["objective"])
        self.assertIn("fake work complete", e["objective"])
        self.assertGreater(e["started_at"], r["finished_at"])

    def test_edit_is_blocked_when_research_did_not_finish(self):
        rid, eid = co.research_first(
            self.cfg, self.conn, objective="ASK something", agent="fake", workspace="dev", profile="dev",
            source="cli", research_limits={"timeout_seconds": 30}, edit_limits={"timeout_seconds": 30})
        self.assertEqual(self.run_until(rid)["status"], "needs_decision")
        e = self.run_until(eid)
        self.assertEqual(e["status"], "blocked")
        self.assertIsNone(e["started_at"])
        self.assertIn(f"research step #{rid}", e["result_summary"])

    def test_research_first_continues_a_workstream_after_its_step(self):
        a = self.submit("SLEEP 1")
        rid, eid = co.research_first(
            self.cfg, self.conn, objective="then this", agent="fake", workspace="dev", profile="dev",
            source="cli", research_limits={"timeout_seconds": 30}, edit_limits={"timeout_seconds": 30},
            continue_task=a)
        e = self.row(eid)
        self.assertEqual((e["parent_id"], e["depends_on"]), (a, a))
        self.assertEqual(self.run_until(eid)["status"], "done")
        self.assertIn("Research findings", self.row(eid)["objective"])
        with self.assertRaisesRegex(ValueError, "not fake2"):
            co.research_first(self.cfg, self.conn, objective="x", agent="fake2", workspace="dev",
                              profile="dev", source="cli", research_limits={"timeout_seconds": 30},
                              edit_limits={"timeout_seconds": 30}, continue_task=a)

    def test_research_pair_must_be_read_only_same_project(self):
        ws = self.cfg.raw["workspaces"]["dev"]
        for spec, why in (("ws:read_only", "takes a workspace lock"), ("ws2:write", "may edit files"),
                          ("dev:dev", "owner-level access")):
            ws["research"] = spec
            self.cfg.raw["profiles"]["write"]["exclusive"] = False
            with self.assertRaisesRegex(ValueError, why):
                co.research_pair(self.cfg, "dev")
        self.cfg.raw["workspaces"]["other"] = dict(self.cfg.raw["workspaces"]["ws"], path=str(self.tmp))
        ws["research"] = "other:reader"
        with self.assertRaisesRegex(ValueError, "different project"):
            co.research_pair(self.cfg, "dev")
        del ws["research"]
        with self.assertRaisesRegex(ValueError, "no research step"):
            co.research_pair(self.cfg, "dev")

    def test_voice_research_first_respects_voice_limits(self):
        tools = mcp_server.Tools(self.cfg)
        out = json.loads(tools.start_research_first("look then fix", workspace="dev", agent="fake"))
        r, e = self.row(out["research"]), self.row(out["edit"])
        self.assertEqual((r["source"], r["workspace"], e["profile"]), ("voice", "ws", "dev"))
        # Another objective while that workstream is active is separate work (no single-workstream
        # refusal since Dec 8, 2026); continue_task is how an edit joins an existing workstream.
        other = json.loads(tools.start_research_first("another", workspace="dev", agent="fake"))
        self.assertNotEqual(db.root_of(self.conn, self.row(other["edit"]))["id"], e["id"])
        # The research and its edit are admitted together or not at all (runaway guard here).
        recent = self.conn.execute("SELECT COUNT(*) FROM tasks WHERE source IN ('voice','voice-reply','voice-child')").fetchone()[0]
        self.cfg.raw["mcp"]["voice"]["max_per_burst"] = recent + 1     # room for research only
        n = self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "runaway guard"):
            tools.start_research_first("more", workspace="dev", agent="fake2")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], n)  # nothing queued
        self.cfg.raw["mcp"]["voice"]["max_per_burst"] = 15
        self.cfg.raw["mcp"]["voice"]["allowed"] = ["dev:dev"]
        with self.assertRaisesRegex(ValueError, "'ws:reader' is not allowed by voice"):
            tools.start_research_first("x", workspace="dev", agent="fake2")

    def test_voice_handoff(self):
        a = self.waiting_holder(["Assets/Combat"])
        out = json.loads(mcp_server.Tools(self.cfg).hand_off_echo_claims(a, ["Assets/Combat"]))
        self.assertEqual(out["to"], "nobody (free)")
        self.assertEqual(self.conn.execute("SELECT by FROM claim_handoffs").fetchone()["by"], "voice")

    # ---- scheduling --------------------------------------------------------
    def test_writer_cap_leaves_room_for_read_only_work_and_consults_go_first(self):
        self.cfg.raw["daemon"].update(max_concurrent=2, max_concurrent_writers=1)
        # Fixed counts bound autonomous work only (owner-directed work is uncounted).
        w1 = self.submit("SLEEP 2", source="automerge-fix")
        w2 = self.submit("SLEEP 2", agent="fake2", source="automerge-fix")  # own lock, writer cap full
        reader = self.submit("x", workspace="ws", profile="reader")
        self.d.tick()
        self.assertEqual([self.row(t)["status"] for t in (w1, w2, reader)], ["running", "queued", "running"])
        self.run_until(reader)
        self.run_until(w1)
        self.assertIn(self.run_until(w2)["status"], db.TERMINAL)
        # A live consultation jumps the queue when slots are short.
        self.cfg.raw["daemon"].update(max_concurrent=1, max_concurrent_writers=1)
        first = self.submit("SLEEP 2", workspace="ws", profile="reader", source="automerge-review")
        self.d.tick()
        later = self.submit("x", workspace="ws", profile="reader", source="automerge-review")
        consult = self.submit("x", workspace="ws", profile="reader", source="voice-consult")
        self.d.tick()
        self.assertEqual((self.row(consult)["status"], self.row(later)["status"]), ("running", "queued"))
        self.run_until(first)
        self.run_until(later)

    def test_doc_removed_from_config_is_held(self):
        t = self.submit("x")
        self.run_until(t)
        uid = co.entry(self.cfg, self.conn, self.row(t), CHANGELOG, "## Nov 30\nx")
        self.cfg.raw["workspaces"]["dev"]["shared_docs"] = [FEATURES]
        self.assertEqual(co.integrate(self.cfg, self.conn), [(uid, "waiting")])
        self.assertNotIn("Nov 30", (self.ws / CHANGELOG).read_text())

    def test_real_config_coordination_settings(self):
        from echo_daemon import config as config_mod
        real = config_mod.load(config_mod.DEFAULT_CONFIG)
        self.assertEqual(real.check(), [])
        self.assertEqual(co.research_pair(real, "force_dev"), ("force_readonly", "read_only"))
        self.assertEqual(co.research_pair(real, "echo_infra"), ("force_hq", "read_only"))
        docs = co.shared_docs(real, "force_dev")
        self.assertEqual([Path(d).name for d in docs],
                         ["ECHO_CHANGELOG.md", "ECHO_CURRENT_STATE.md", "ECHO_FEATURES.md", "SCRIPT_OVERVIEW.md"])
        self.assertEqual(co.entry_place(real, "force_dev", docs[0]), "top")
        self.assertEqual(real.lock_name("force_dev", "claude"), "force_main_write:claude")  # two editors, unchanged
        self.assertTrue(real.raw["workspaces"]["force_dev"]["lock_per_agent"])
        self.assertLessEqual(real.daemon["max_concurrent_writers"], real.daemon["max_concurrent"])

    # ---- CLI ---------------------------------------------------------------
    def test_cli_docs_and_handoff(self):
        from echo_daemon import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["--config", str(self.cfg.path), "docs", "list"])
        self.assertIn("no doc updates", out.getvalue())
        with self.assertRaisesRegex(SystemExit, "no task #999"):
            cli.main(["--config", str(self.cfg.path), "handoff", "999", "Assets/X"])


if __name__ == "__main__":
    unittest.main()
