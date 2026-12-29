import json
import threading
import unittest

import test_daemon as fixtures
from echo_daemon import budget, db, delegation, operations
from echo_daemon.mcp_server import Tools
from echo_daemon.workers import Workers


class DelegationTests(unittest.TestCase):
    submit = fixtures.DaemonTests.submit
    run_until = fixtures.DaemonTests.run_until

    def setUp(self):
        fixtures.DaemonTests.setUp(self)
        self.cfg.raw['execution'] = dict(managed_research_children=True, disable_children=True, slow_workers=True)
        self.cfg.raw['budgets'] = json.loads(json.dumps(fixtures.BUDGETS))
        self.cfg.raw['workspaces']['ws']['research'] = 'ws:reader'
        self.cfg.raw['profiles']['reader']['codex_sandbox'] = 'read-only'
        self.parent = self.submit('integrate evidence', budget='small', total_turns=30,
                                  max_turns=12, timeout_seconds=300, model='smart', effort='high')
        self.requests = [dict(objective='evidence A', turns=6, seconds=60),
                         dict(objective='evidence B', turns=6, seconds=60)]

    def tearDown(self):
        self.d._stop()
        if self.d.workers:
            self.d.workers.close()
        fixtures.DaemonTests.tearDown(self)
        self.conn.close()

    def test_preallocation_two_children_depth_and_exactly_once_unused_return(self):
        children = delegation.reserve(self.cfg, self.conn, self.parent, self.requests)
        parent = db.get(self.conn, self.parent)
        self.assertEqual((parent['total_turns'], parent['timeout_seconds']), (18, 180))
        for child_id in children:
            child = db.get(self.conn, child_id)
            self.assertEqual((child['model'], child['effort'], child['profile']), ('smart', 'high', 'reader'))
            self.assertIsNone(child['approval_id']); self.assertIsNone(child['resume_session'])
            with self.assertRaisesRegex(ValueError, 'nested'):
                delegation.reserve(self.cfg, self.conn, child_id, self.requests[:1])
            db.update(self.conn, child_id, status='done', turns_used=2, active_seconds=15)
            delegation.settle(self.conn, child_id)
        reopened = db.connect(self.cfg.db_path)
        try:
            for child_id in children:
                delegation.settle(reopened, child_id)
            parent = db.get(reopened, self.parent)
            self.assertEqual((parent['total_turns'], parent['timeout_seconds']), (26, 270))
            self.assertEqual(parent['total_turns'] + sum(db.get(reopened, x)['turns_used'] for x in children), 30)
            with self.assertRaisesRegex(ValueError, 'at most two'):
                delegation.reserve(self.cfg, reopened, self.parent, self.requests[:1])
        finally:
            reopened.close()

    def test_real_fake_children_share_slots_then_parent_integrates_without_new_budget(self):
        children = delegation.reserve(self.cfg, self.conn, self.parent, self.requests)
        self.d.workers = Workers(self.d)
        result = self.run_until(self.parent, limit=10)
        self.assertEqual(result['status'], 'done')
        self.assertIn('Read-only child results', result['objective'])
        self.assertEqual(result['total_turns'], 28)
        for child in children:
            self.assertEqual(db.get(self.conn, child)['status'], 'done')
            self.assertLess(db.get(self.conn, child)['finished_at'], result['started_at'])
        self.assertLessEqual(result['active_seconds'] + sum(db.get(self.conn, c)['active_seconds'] for c in children), 300)

    def test_overcommit_caps_and_started_parent_are_atomic(self):
        with self.assertRaisesRegex(ValueError, 'unallocated'):
            delegation.reserve(self.cfg, self.conn, self.parent, [dict(objective='too much',turns=30,seconds=60)])
        self.cfg.raw['mcp']['voice']['allowed'].append('ws:reader')
        # A voice admission refusal (the runaway guard, now that there is no active-task cap)
        # reserves nothing.
        recent = self.conn.execute("SELECT count(*) FROM tasks WHERE source IN ('voice','voice-reply','voice-child')").fetchone()[0]
        self.cfg.raw['mcp']['voice'].update(max_per_burst=max(recent, 1), burst_window_seconds=600)
        if not recent:
            db.update(self.conn, self.parent, source='voice')
        with self.assertRaisesRegex(ValueError, 'runaway guard'):
            Tools(self.cfg).reserve_echo_research_children(self.parent, self.requests)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM child_reservations').fetchone()[0], 0)
        self.assertEqual(db.get(self.conn, self.parent)['total_turns'], 30)
        operations.begin(self.conn, self.parent, 'launch')
        with self.assertRaisesRegex(ValueError, 'preparation already'):
            delegation.reserve(self.cfg, self.conn, self.parent, self.requests[:1])

    def test_cancellation_and_budget_rollback_preserve_reservations(self):
        children = delegation.reserve(self.cfg, self.conn, self.parent, self.requests)
        db.request_cancel(self.conn, self.parent)
        self.assertTrue(all(db.get(self.conn, child)['status'] == 'cancel_requested' for child in children))
        for child in children:
            self.d.close(child, 'cancelled')
        self.assertEqual(db.get(self.conn, self.parent)['total_turns'], 30)
        # Removing global budgets must not silently widen an existing child ledger.
        self.cfg.raw.pop('budgets')
        db.update(self.conn, children[0], status='queued')
        self.d.launch(db.get(self.conn, children[0]), self.cfg.workspace('ws'))
        self.assertEqual(db.get(self.conn, children[0])['status'], 'blocked')
        self.assertEqual(db.get(self.conn, children[0])['attempts'], 0)

    def test_simultaneous_reservations_cannot_overspend_or_exceed_two_children(self):
        barrier = threading.Barrier(2); success, errors = [], []
        def reserve():
            conn = db.connect(self.cfg.db_path)
            try:
                barrier.wait()
                success.append(delegation.reserve(self.cfg, conn, self.parent, self.requests))
            except ValueError as error:
                errors.append(str(error))
            finally:
                conn.close()
        threads = [threading.Thread(target=reserve) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(5)
        self.assertEqual((len(success), len(errors)), (1, 1))
        self.assertEqual(db.get(self.conn, self.parent)['total_turns'], 18)

    def test_atomic_voice_submission_and_failure_leave_no_budgetless_or_orphan_tasks(self):
        self.cfg.raw['mcp']['voice']['allowed'].append('ws:reader')
        self.cfg.raw['mcp']['voice'].update(max_active=10, max_per_day=20)
        api = Tools(self.cfg)
        result = json.loads(api.start_echo_task('fresh work', workspace='ws', agent='fake',
                          budget='small', fresh=True, research_children=[dict(objective='read', turns=6, seconds=30)]))
        self.assertEqual(len(result['research_children']), 1)
        parent = db.get(self.conn, result['queued'])
        self.assertEqual(parent['total_turns'] + 6, 30)
        before = self.conn.execute('SELECT count(*) FROM tasks').fetchone()[0]
        with self.assertRaises(ValueError):
            api.start_echo_task('rejected work', workspace='ws', agent='fake', budget='small',
                                research_children=[dict(objective='too much',turns=1000,seconds=30)])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM tasks').fetchone()[0], before)

    def test_disabling_new_child_admission_keeps_existing_reservations_and_reports(self):
        children = delegation.reserve(self.cfg, self.conn, self.parent, self.requests)
        self.cfg.raw['execution']['managed_research_children'] = False
        self.cfg.raw['execution']['slow_workers'] = False
        with self.assertRaises(ValueError):
            delegation.reserve(self.cfg, self.conn, self.parent, self.requests[:1])
        for child_id in children:
            self.assertEqual(self.run_until(child_id, limit=6)['status'], 'done')
        parent = self.run_until(self.parent, limit=6)
        self.assertEqual(parent['status'], 'done')
        self.assertIn('Read-only child results', parent['objective'])
        self.assertEqual(parent['total_turns'], 28)

    def test_effective_model_defaults_and_overshoot_remain_in_parent_ledger(self):
        db.update(self.conn, self.parent, model=None, effort=None)
        self.cfg.raw['profiles']['read_only'].update(default_model='smart', default_effort='high')
        child = delegation.reserve(self.cfg, self.conn, self.parent, self.requests[:1])[0]
        self.assertEqual((db.get(self.conn, child)['model'], db.get(self.conn, child)['effort']), ('smart','high'))
        db.update(self.conn, child, status='timed_out', turns_used=7, active_seconds=65)
        delegation.settle(self.conn, child)
        parent = db.get(self.conn, self.parent)
        self.assertEqual((parent['total_turns'], parent['timeout_seconds']), (23,235))
        pool = delegation.resource_pool(self.conn, child)
        self.assertEqual((pool['approved_turn_capacity'], pool['approved_seconds'], pool['observed_responses']), (30,300,7))
