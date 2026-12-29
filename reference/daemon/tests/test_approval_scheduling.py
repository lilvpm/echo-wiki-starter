"""Approval scheduling regressions; disposable DBs and fake CLIs only."""
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

import test_coordination as fixtures
from echo_daemon import approvals, coordination, db, scheduling
from echo_daemon.runner import Daemon
from echo_daemon.workers import Workers


class ApprovalSchedulingTests(unittest.TestCase):
    setUp = fixtures.CoordinationTests.setUp
    submit = fixtures.CoordinationTests.submit
    row = fixtures.CoordinationTests.row
    run_until = fixtures.CoordinationTests.run_until

    def tearDown(self):
        if self.d.workers:
            self.d._stop()
            self.d.workers.close()
        processes = [r.proc for r in self.d.running.values() if r.proc]
        fixtures.CoordinationTests.tearDown(self)
        for process in processes:
            process.wait(timeout=5)
        self.conn.close()

    def approve(self, *, paths=None, parallel=False, action='verify prepared artifact', parent=None):
        if parent is None:
            parent = self.submit('prepared')
            db.update(self.conn, parent, status='needs_approval', finished_at=time.time())
        paths = paths or ['LabReports/Review']
        request = {'category': 'vcs', 'action': action, 'paths': paths}
        if parallel:
            request['parallel_paths'] = paths
        aid = approvals.request(self.cfg, self.conn, self.row(parent), {'approval': request})
        self.assertIsNotNone(aid)
        step = approvals.decide(self.cfg, self.conn, aid, True, source='mac-dialog')
        return step

    def start_writer(self):
        writer = self.submit('SLEEP 10')
        self.d.start_ready()
        self.assertIn(writer, self.d.running)
        return writer

    def test_348_waits_for_342_but_overtakes_346_and_347(self):
        writer = self.start_writer()
        water = self.submit('water dragon')
        fire = self.submit('fire dragon')
        publication = self.approve()
        self.d.start_ready()
        self.assertNotIn(publication, self.d.running)
        self.assertIsNone(self.d.running[writer].kill_sent_at)
        # Simulate the long writer's normal completion; no preemption needed.
        self.d.running[writer].proc.terminate()
        self.d.running[writer].proc.wait()
        self.d.running.pop(writer)
        self.d.close(writer, 'done')
        self.d.start_ready()
        self.assertIn(publication, self.d.running)
        self.assertNotIn(water, self.d.running)
        self.assertNotIn(fire, self.d.running)
        self.assertEqual(approvals.unlocked_for(self.conn, self.row(publication)), ['vcs'])

    def test_fairness_survives_restart_and_blocked_ordinary_does_not_stall(self):
        self.cfg.raw['daemon']['max_concurrent'] = 1
        ordinary = self.submit('ordinary')
        db.update(self.conn, ordinary, hold='temporarily unavailable')
        approved = [self.approve() for _ in range(5)]
        for tid in approved[3:]:
            db.update(self.conn, tid, hold='later')
        for tid in approved[:3]:
            self.assertEqual(self.run_until(tid)['status'], 'done')
            self.assertIsNone(self.row(ordinary)['started_at'])
        for tid in approved[3:]:
            db.update(self.conn, tid, hold=None)
        db.update(self.conn, ordinary, hold=None)
        self.conn.close()
        self.d = Daemon(self.cfg)
        self.conn = self.d.conn
        self.d.start_ready()
        self.assertIn(ordinary, self.d.running)
        self.assertIsNone(self.row(approved[3])['started_at'])
        self.assertEqual(self.run_until(ordinary)['status'], 'done')
        # A held ordinary task must not consume the fairness turn.
        held = self.submit('held')
        db.update(self.conn, held, hold='owner decision')
        for tid in approved[3:]:
            self.assertEqual(self.run_until(tid)['status'], 'done')
        self.assertIsNone(self.row(held)['started_at'])

    def test_parallel_action_runs_beside_writer_and_reserves_resources(self):
        writer = self.start_writer()
        approvals.claim(self.cfg, self.conn, self.row(writer), ['Assets/Gardong'])
        step = self.approve(parallel=True, action='SLEEP 1')
        self.d.start_ready()
        self.assertIn(step, self.d.running)
        self.assertIn(writer, self.d.running)
        self.assertNotEqual(self.d.running[writer].lock, self.d.running[step].lock)
        with self.assertRaisesRegex(ValueError, 'already claimed'):
            approvals.claim(self.cfg, self.conn, self.row(writer), ['LabReports/Review/file'])
        with self.assertRaisesRegex(ValueError, 'stay claimed'):
            coordination.unclaim(self.cfg, self.conn, self.row(step), ['LabReports/Review'])
        prompt = self.cfg.logs_dir / f'task-{step}-attempt-1.prompt.md'
        self.assertIn('Do only the approved action', prompt.read_text())
        self.assertNotIn('then continue the original work', self.row(step)['objective'])
        self.assertEqual(self.run_until(step)['status'], 'done')
        approvals.claim(self.cfg, self.conn, self.row(writer), ['LabReports/Review/file'])
        self.assertIsNone(self.d.running[writer].kill_sent_at)

    def test_conflicting_claim_blocks_parallel_but_not_other_ready_work(self):
        writer = self.start_writer()
        approvals.claim(self.cfg, self.conn, self.row(writer), ['LabReports'])
        conflict = self.approve(parallel=True)
        other = self.approve(parallel=True, paths=['Tools/Independent'])
        self.d.start_ready()
        self.assertNotIn(conflict, self.d.running)
        self.assertIn(other, self.d.running)
        self.assertEqual(approvals.get(self.conn, self.row(conflict)['approval_id'])['status'], 'approved')

    def test_tripwires_unknown_scope_and_extensions_keep_coarse_lock(self):
        self.cfg.raw['approvals']['categories']['publish'] = {
            'watch': [str(self.ws / 'Builds/phone/**')]}
        for paths, parallel in [(['Builds/phone/review'], True), (['LabReports/Review'], False)]:
            step = self.approve(paths=paths, parallel=parallel)
            self.assertEqual(self.d.lock_for(self.row(step)), self.cfg.lock_name('dev', 'fake'))
        step = self.approve(parallel=True)
        db.update(self.conn, step, phase='extension')
        self.assertFalse(scheduling.approved(self.conn, self.row(step)))
        self.assertEqual(self.d.lock_for(self.row(step)), self.cfg.lock_name('dev', 'fake'))
        sibling = db.create_followup(self.conn, self.row(step), 'next', source='voice-auto-continue')
        self.assertFalse(scheduling.approved(self.conn, self.row(sibling)))

    def test_cancel_dependency_hold_and_quota_are_not_bypassed(self):
        cancelled = self.approve(parallel=True)
        db.request_cancel(self.conn, cancelled)
        parent = self.submit('dependency')
        dependent = self.approve(parallel=True, parent=parent)
        held = self.approve(parallel=True)
        root = db.root_of(self.conn, self.row(held))
        db.update(self.conn, root['id'], hold='safety stop')
        self.d.start_ready()
        self.assertNotIn(cancelled, self.d.running)
        self.assertNotIn(dependent, self.d.running)
        self.assertNotIn(held, self.d.running)
        self.assertIn(parent, self.d.running)
        # Quota admission remains a separate gate even for a valid approval.
        from echo_daemon import execution
        independent = self.approve(parallel=True, paths=['Tools/Next'])
        with patch.object(execution, 'admission', return_value=False):
            self.d.start_ready()
        self.assertNotIn(independent, self.d.running)

    def test_same_session_never_parallel_and_no_replayed_approval_priority(self):
        step = self.approve(parallel=True, action='SLEEP 10')
        self.d.start_ready()
        sibling = db.create_followup(self.conn, self.row(step), 'next', source='voice-reply')
        db.update(self.conn, sibling, depends_on=None, approval_id=self.row(step)['approval_id'])
        self.assertFalse(scheduling.approved(self.conn, self.row(sibling)))
        self.d.start_ready()
        self.assertNotIn(sibling, self.d.running)
        reloaded = Daemon(self.cfg)
        self.assertEqual(reloaded.lock_for(db.get(reloaded.conn, step)), self.d.running[step].lock)
        reloaded.conn.close()

    def test_literal_complete_resources_and_cross_workspace_claims(self):
        parent = self.submit('prepared')
        for paths in ([], ['.'], ['../outside'], ['Assets/*'], ['x\ntruncated'], ['x'] * 41):
            request = {'category': 'vcs', 'action': 'verify', 'paths': ['x'], 'parallel_paths': paths}
            self.assertIsNone(approvals.request(self.cfg, self.conn, self.row(parent), {'approval': request}))
        step = self.approve(parallel=True)
        scheduling.reserve(self.cfg, self.conn, self.row(step))
        self.cfg.raw['workspaces']['alias'] = dict(self.cfg.raw['workspaces']['dev'])
        other = self.submit('alias writer', workspace='alias')
        with self.assertRaisesRegex(ValueError, 'already claimed'):
            approvals.claim(self.cfg, self.conn, self.row(other), ['LabReports/Review/file'])

    def test_watch_of_other_approved_action_blocks_in_both_directions(self):
        self.cfg.raw['approvals']['categories']['publish'] = {'watch': [str(self.ws / 'Builds/**')]}
        scoped = self.approve(parallel=True)
        publication = self.approve()
        self.conn.execute("UPDATE approvals SET category='publish' WHERE step_task=?", (publication,))
        for candidate, active in [(scoped, publication), (publication, scoped)]:
            self.assertIn('watched', scheduling.wait(self.cfg, self.conn, self.row(candidate), [self.row(active)]))

    def test_verification_only_can_declare_no_writes_and_staging_stays_serial(self):
        parent = self.submit('prepared')
        db.update(self.conn, parent, status='needs_approval')
        aid = approvals.request(self.cfg, self.conn, self.row(parent), {'approval': {
            'category': 'vcs', 'action': 'verify artifact', 'paths': [], 'parallel_paths': ['LabReports/Review']}})
        step = approvals.decide(self.cfg, self.conn, aid, True, source='mac-dialog')
        self.assertEqual(approvals.detail(approvals.get(self.conn, aid))['paths'], [])
        self.assertTrue(scheduling.resources(self.cfg, self.conn, self.row(step)))
        staging = self.approve(parallel=True, paths=['Temp/Stage-A'])
        self.assertEqual(self.d.lock_for(self.row(staging)), self.cfg.lock_name('dev', 'fake'))

    def test_owner_approval_steps_are_not_count_limited_but_autonomous_work_is(self):
        self.cfg.raw['daemon']['max_concurrent'] = 1
        self.cfg.raw['workspaces']['dev']['allowed_profiles'].append('reader')
        step = self.approve(parallel=True)
        consult = self.submit('live answer', profile='reader', source='voice-consult')
        review = self.submit('autonomous review', profile='reader', source='automerge-review')
        second = self.submit('second autonomous review', profile='reader', source='automerge-review')
        self.d.start_ready()
        # Owner work waits only for real conflicts and uses no autonomous slot;
        # the autonomous count (1) still binds the two reviews.
        self.assertIn(consult, self.d.running)
        self.assertIn(step, self.d.running)
        self.assertIn(review, self.d.running)
        self.assertNotIn(second, self.d.running)
        for tid in (consult, step, review, second):
            self.assertEqual(self.run_until(tid)['status'], 'done')

    def test_invalid_or_retargeted_scope_never_relaxes_lock(self):
        step = self.approve(parallel=True)
        aid = self.row(step)['approval_id']
        detail = approvals.detail(approvals.get(self.conn, aid))
        for change in ({'paths': ['Assets/Unlisted']}, {'parallel_paths': ['../outside']}):
            self.conn.execute('UPDATE approvals SET detail=? WHERE id=?', (json.dumps(dict(detail, **change)), aid))
            self.assertEqual(self.d.lock_for(self.row(step)), self.cfg.lock_name('dev', 'fake'))
        self.conn.execute('UPDATE approvals SET detail=? WHERE id=?', (json.dumps(detail), aid))
        (self.ws / 'LabReports').mkdir()
        (self.ws / 'LabReports/Review').symlink_to(self.tmp / 'outside')
        self.assertEqual(self.d.lock_for(self.row(step)), self.cfg.lock_name('dev', 'fake'))

    def test_non_directory_watch_glob_is_conservative(self):
        step = self.approve(parallel=True, paths=['LabReports/file.txt'])
        self.cfg.raw['approvals']['categories']['vcs']['watch'] = [str(self.ws / 'LabReports/file.*')]
        self.assertEqual(self.d.lock_for(self.row(step)), self.cfg.lock_name('dev', 'fake'))

    def test_claim_arriving_after_gate_keeps_approval_queued(self):
        writer = self.start_writer()
        step = self.approve(parallel=True)
        reserve = scheduling.reserve

        def race(cfg, conn, task):
            if task['id'] == step:
                approvals.claim(cfg, conn, self.row(writer), ['LabReports/Review'])
            return reserve(cfg, conn, task)

        with patch.object(scheduling, 'reserve', race):
            self.d.start_ready()
        self.assertEqual(self.row(step)['status'], 'queued')
        self.assertEqual(self.row(step)['attempts'], 0)
        self.assertEqual(approvals.get(self.conn, self.row(step)['approval_id'])['status'], 'approved')

    def test_alias_writer_without_claim_contract_waits(self):
        step = self.approve(parallel=True)
        self.cfg.raw['workspaces']['alias'] = dict(self.cfg.raw['workspaces']['dev'], allowed_profiles=['read_only'])
        writer = self.submit('writer', workspace='alias', profile='read_only')
        for candidate, active in [(step, writer), (writer, step)]:
            self.assertIn('no claim', scheduling.wait(self.cfg, self.conn, self.row(candidate), [self.row(active)]))

    def test_resource_reservation_cannot_be_released_by_retargeting_path(self):
        step = self.approve(parallel=True)
        scheduling.reserve(self.cfg, self.conn, self.row(step))
        (self.ws / 'LabReports').mkdir()
        (self.ws / 'LabReports/Review').symlink_to(self.ws / 'Assets/Retargeted')
        # Releasing the enclosing directory overlaps the original reservation
        # even though resolving the declared leaf now names another directory.
        with self.assertRaisesRegex(ValueError, 'stay claimed'):
            coordination.unclaim(self.cfg, self.conn, self.row(step), ['LabReports'])

    def test_scope_change_during_worker_setup_is_readmitted_not_launched(self):
        writer = self.start_writer()
        self.d.workers = Workers(self.d)
        step = self.approve(parallel=True)
        entered, release = threading.Event(), threading.Event()
        original = Daemon.prompt_for

        def prompt(worker, task, *args):
            if task['id'] == step:
                entered.set()
                self.assertTrue(release.wait(10))
            return original(worker, task, *args)

        with patch.object(Daemon, 'prompt_for', prompt):
            try:
                self.d.start_ready()
                self.assertTrue(entered.wait(5))
                (self.ws / 'LabReports').mkdir()
                (self.ws / 'LabReports/Review').symlink_to(self.ws / 'Assets/Retargeted')
            finally:
                release.set()
            deadline = time.monotonic() + 5
            while self.d.workers.active_tasks() and time.monotonic() < deadline:
                self.d.workers.collect()
                time.sleep(.02)
            self.d.start_ready()
            self.assertNotIn(step, self.d.running)
            self.assertEqual(self.row(step)['attempts'], 0)
            self.assertEqual(self.row(step)['status'], 'queued')
            self.assertIn(writer, self.d.running)

    def test_workers_reserve_during_setup_and_keep_priority(self):
        self.d.workers = Workers(self.d)
        older = self.submit('old writer')
        step = self.approve(parallel=True)
        entered, release = threading.Event(), threading.Event()
        original = Daemon.prompt_for

        def prompt(worker, task, *args):
            if task['id'] == step:
                entered.set()
                self.assertTrue(release.wait(10))
            return original(worker, task, *args)

        with patch.object(Daemon, 'prompt_for', prompt):
            try:
                self.d.start_ready()
                self.assertTrue(entered.wait(5))
                events = self.conn.execute("SELECT task_id FROM events WHERE kind='scheduler_admitted' ORDER BY id").fetchall()
                self.assertEqual([r['task_id'] for r in events], [step, older])
                with self.assertRaisesRegex(ValueError, 'already claimed'):
                    approvals.claim(self.cfg, self.conn, self.row(older), ['LabReports/Review/file'])
                db.request_cancel(self.conn, step)
            finally:
                release.set()
            self.assertEqual(self.run_until(step, limit=8)['status'], 'cancelled')
            self.assertEqual(self.run_until(older, limit=8)['status'], 'done')
            self.assertEqual(self.row(step)['attempts'], 0)


if __name__ == '__main__':
    unittest.main()
