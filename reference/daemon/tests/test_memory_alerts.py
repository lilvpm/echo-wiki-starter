"""Pressure advisories use synthetic readings; no live probe/desktop notification."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_daemon as fixtures
import test_force_resources as force_fixtures
from echo_daemon import db, memory_alerts as alerts, capacity, runner


class PressureStateTests(unittest.TestCase):
    def sequence(self, samples, state=None):
        state = state or {}
        notices = []
        for now, pressure in samples:
            state, notice = alerts.advance(state, pressure, now)
            if notice:
                notices.append((now, notice))
        return state, notices

    def test_sustained_warning_and_no_repeated_reminders(self):
        state, notices = self.sequence([(t, 'warning') for t in range(0, 1801, 30)])
        self.assertEqual(notices, [(60, 'warning')])
        self.assertEqual(state['notified_level'], 1)

    def test_short_spike_does_not_alert(self):
        _, notices = self.sequence([(0, 'critical'), (30, 'critical'), (60, 'normal'),
                                    (90, 'warning'), (120, 'normal'), (150, 'normal'), (180, 'normal')])
        self.assertEqual(notices, [])

    def test_critical_escalates_once_after_its_own_sustained_window(self):
        samples = [(t, 'warning' if t < 90 else 'critical') for t in range(0, 601, 30)]
        _, notices = self.sequence(samples)
        self.assertEqual(notices, [(60, 'warning'), (150, 'critical')])

    def test_mixed_high_pressure_is_elevated_not_continuously_critical(self):
        _, notices = self.sequence([(0, 'critical'), (30, 'warning'), (60, 'critical'), (90, 'warning')])
        self.assertEqual(notices, [(90, 'warning')])

    def test_stable_normal_resets_episode_but_retains_cooldown(self):
        state, notices = self.sequence([(0, 'warning'), (30, 'warning'), (60, 'warning'),
                                        (90, 'normal'), (120, 'normal'), (150, 'normal')])
        self.assertEqual(notices, [(60, 'warning'), (150, 'recovered')])
        self.assertEqual(state['notified_level'], 0)
        self.assertEqual(state['last_alert_at'], 60)
        state, notices = self.sequence([(t, 'critical') for t in range(180, 991, 30)], state)
        self.assertEqual(notices, [(960, 'critical')])

    def test_brief_normal_and_unknown_do_not_reset_alert_deduplication(self):
        state, _ = self.sequence([(0, 'warning'), (30, 'warning'), (60, 'warning')])
        state, notices = self.sequence([(90, 'normal'), (120, 'unknown'), (150, 'warning'),
                                        (180, 'warning'), (210, 'warning')], state)
        self.assertEqual(notices, [])
        self.assertEqual(state['notified_level'], 1)

    def test_unknown_gap_or_clock_reversal_never_counts_as_sustained(self):
        for interruption in ((60, 'unknown'), (1000, 'warning'), (-30, 'warning')):
            with self.subTest(interruption=interruption):
                state, _ = self.sequence([(0, 'warning'), (30, 'warning')])
                state, notice = alerts.advance(state, interruption[1], interruption[0])
                self.assertIsNone(notice)
                start = interruption[0] + 30
                state, notices = self.sequence([(start, 'warning'), (start + 30, 'warning'),
                                                (start + 60, 'warning')], state)
                expected = start + 60 if interruption[1] == 'unknown' else start + 30
                self.assertEqual(notices, [(expected, 'warning')])

    def test_long_gap_does_not_invent_normal_recovery(self):
        state, _ = self.sequence([(0, 'critical'), (30, 'critical'), (60, 'critical')])
        state, notices = self.sequence([(1000, 'normal'), (1030, 'normal')], state)
        self.assertEqual(notices, [])
        self.assertEqual(state['notified_level'], 2)
        _, notices = self.sequence([(1060, 'normal')], state)
        self.assertEqual(notices, [(1060, 'recovered')])


class PressureRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cfg = fixtures.make_config(Path(self.temp.name))
        self.conn = db.connect(self.cfg.db_path)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def notes(self):
        return self.conn.execute('SELECT * FROM notes ORDER BY id').fetchall()

    def state(self):
        return json.loads(self.conn.execute('SELECT detail FROM memory_pressure_state WHERE id=1').fetchone()[0])

    def seed(self, pressure='warning'):
        alerts.record(self.conn, pressure, 1000)
        alerts.record(self.conn, pressure, 1030)

    def test_durable_context_note_does_not_change_tasks_or_leases(self):
        tid = db.create_task(self.conn, objective='existing Unity task', agent='fake', workspace='ws',
                             profile='read_only', max_attempts=1, timeout_seconds=60)
        db.update(self.conn, tid, status='running')
        self.conn.execute("INSERT INTO resource_leases VALUES (1,?,?, 'host','unity_batch',1000,NULL)", (tid, tid))
        before = dict(db.get(self.conn, tid))
        self.seed()
        title, message = alerts.record(self.conn, 'warning', 1060)
        self.assertIn('warning', title)
        self.assertIn(f'Unity lease: #{tid}', message)
        self.assertIn('1 active Echo tasks', message)
        self.assertIn('Activity Monitor > Memory', message)
        self.assertIn('no automatic action', message)
        self.assertLessEqual(len(message), 200)
        self.assertEqual(dict(db.get(self.conn, tid)), before)
        self.assertIsNone(self.conn.execute('SELECT released_at FROM resource_leases').fetchone()[0])
        self.assertEqual(len(self.notes()), 1)
        self.assertEqual(self.notes()[0]['source'], 'echo')
        self.assertFalse(self.notes()[0]['pinned'])
        self.assertIn('not proof of process liveness or cause', self.notes()[0]['text'])

    def test_restart_keeps_dedup_and_recovery_note_is_once_without_popup(self):
        self.seed()
        self.assertIsNotNone(alerts.record(self.conn, 'warning', 1060))
        self.conn.close()
        self.conn = db.connect(self.cfg.db_path)
        for t in (1090, 1120, 1150):
            self.assertIsNone(alerts.record(self.conn, 'warning', t))
        for t in (1180, 1210, 1240, 1270):
            self.assertIsNone(alerts.record(self.conn, 'normal', t))
        self.assertEqual(len(self.notes()), 2)
        self.assertIn('returned to normal', self.notes()[1]['text'])
        self.assertEqual(self.state()['notified_level'], 0)
        self.assertEqual(self.state()['last_alert_at'], 1060)

    def test_note_and_dedup_commit_together_or_both_rollback(self):
        self.seed()
        original = db.add_note
        def fail_after_insert(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('fixture note write interrupted')
        with patch.object(db, 'add_note', side_effect=fail_after_insert):
            with self.assertRaises(RuntimeError):
                alerts.record(self.conn, 'warning', 1060)
        self.assertEqual(len(self.notes()), 0)
        self.assertEqual(self.state()['observed_at'], 1030)
        self.assertIsNotNone(alerts.record(self.conn, 'warning', 1060))
        self.assertEqual(len(self.notes()), 1)

    def test_concurrent_recorders_cannot_duplicate_alert(self):
        self.seed()
        barrier = threading.Barrier(2)
        results, errors = [], []
        def record():
            conn = db.connect(self.cfg.db_path)
            try:
                barrier.wait(timeout=5)
                results.append(alerts.record(conn, 'warning', 1060))
            except Exception as error:
                errors.append(error)
            finally:
                conn.close()
        threads = [threading.Thread(target=record) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=10)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(len(self.notes()), 1)

    def drive_monitor(self, readings, *, notify_result=False):
        class Stop:
            now = 1000
            waits = []
            def is_set(self): return len(self.waits) >= len(readings)
            def wait(self, delay):
                self.waits.append(delay)
                self.now += delay
        stop = Stop()
        with patch.object(capacity, 'memory_pressure', side_effect=readings) as probe, \
                patch.object(alerts.time, 'time', side_effect=lambda: stop.now), \
                patch.object(runner, 'notify', return_value=notify_result) as notify:
            alerts.monitor(self.cfg, stop)
        return stop, probe, notify

    def test_failed_notification_is_not_retried_and_note_survives(self):
        _, probe, notify = self.drive_monitor(['warning'] * 6)
        self.assertEqual(probe.call_count, 6)
        notify.assert_called_once()
        self.assertEqual(len(self.notes()), 1)
        self.assertEqual(self.state()['notified_level'], 1)

    def test_probe_denial_stays_unknown_backed_off_and_does_not_alert(self):
        with self.assertLogs('echod', 'WARNING') as logs:
            stop, _, notify = self.drive_monitor([PermissionError('fixture denial')] * 2 + ['normal'])
        self.assertEqual(stop.waits, [alerts.ERROR_SECONDS, alerts.ERROR_SECONDS, alerts.SAMPLE_SECONDS])
        self.assertEqual(len(logs.output), 1)
        notify.assert_not_called()
        self.assertEqual(len(self.notes()), 0)
        self.assertIsNone(self.state()['probe_error'])
        self.assertEqual(self.state()['pressure'], 'normal')

    def test_notification_io_happens_after_transaction_commits(self):
        self.seed()
        def inspect(*args):
            self.assertEqual(self.state()['notified_level'], 1)
            self.assertEqual(len(self.notes()), 1)
            self.conn.execute('BEGIN IMMEDIATE')
            self.conn.execute('ROLLBACK')
        with patch.object(runner, 'notify', side_effect=inspect):
            # drive_monitor patches notify, so run this single iteration directly.
            stop = Mock()
            stop.is_set.side_effect = [False, False, False, False, True]
            with patch.object(capacity, 'memory_pressure', return_value='warning'), \
                    patch.object(alerts.time, 'time', return_value=1060):
                alerts.monitor(self.cfg, stop)
            stop.wait.assert_called_once_with(alerts.SAMPLE_SECONDS)

    def test_disabled_nonmac_and_thread_start_failure_are_nonfatal(self):
        stop = threading.Event()
        self.cfg.raw['daemon']['memory_pressure_notifications'] = False
        with patch.object(alerts.threading, 'Thread') as thread:
            self.assertIsNone(alerts.start(self.cfg, stop))
            thread.assert_not_called()
        self.cfg.raw['daemon']['memory_pressure_notifications'] = True
        with patch.object(alerts.sys, 'platform', 'linux'), patch.object(alerts.threading, 'Thread') as thread:
            self.assertIsNone(alerts.start(self.cfg, stop))
            thread.assert_not_called()
        with patch.object(alerts.sys, 'platform', 'darwin'), \
                patch.object(alerts.threading, 'Thread') as thread, self.assertLogs('echod', 'ERROR'):
            thread.return_value.start.side_effect = RuntimeError('fixture cannot start thread')
            self.assertIsNone(alerts.start(self.cfg, stop))


class PressureSchedulingTests(unittest.TestCase):
    setUp = force_fixtures.ForceResourcesTests.setUp
    tearDown = force_fixtures.ForceResourcesTests.tearDown
    submit = force_fixtures.ForceResourcesTests.submit
    row = force_fixtures.ForceResourcesTests.row
    queued = force_fixtures.ForceResourcesTests.queued

    def test_slow_probe_does_not_block_task_launch(self):
        entered, release, stop = threading.Event(), threading.Event(), threading.Event()
        self.cfg.raw['daemon']['memory_pressure_notifications'] = True
        def probe():
            entered.set()
            if not release.wait(10):
                raise RuntimeError('fixture release timed out')
            return 'critical'
        with patch.object(alerts.sys, 'platform', 'darwin'), \
                patch.object(capacity, 'memory_pressure', side_effect=probe), patch.object(runner, 'notify') as notify:
            thread = alerts.start(self.cfg, stop)
            try:
                self.assertTrue(entered.wait(5))
                task = self.queued()
                self.d.start_ready()
                self.assertIn(task, self.d.running)
                self.assertFalse(release.is_set())
                self.assertIsNone(self.row(task)['hold'])
            finally:
                stop.set(); release.set(); thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            notify.assert_not_called()

    def test_slow_notification_does_not_block_launch_or_unity_lease(self):
        from echo_daemon import force_resources as resources
        entered, release, stop = threading.Event(), threading.Event(), threading.Event()
        self.cfg.raw['daemon']['memory_pressure_notifications'] = True
        now = time.time()
        alerts.record(self.conn, 'critical', now - 60)
        alerts.record(self.conn, 'critical', now - 30)
        def notify(*args):
            entered.set()
            self.assertTrue(release.wait(10))
            return True
        with patch.object(alerts.sys, 'platform', 'darwin'), \
                patch.object(capacity, 'memory_pressure', return_value='critical'), \
                patch.object(runner, 'notify', side_effect=notify), \
                patch.object(capacity, 'sample', return_value={**force_fixtures.HEALTHY,
                             'available_memory_mb': 0, 'memory_pressure': 'critical'}):
            thread = alerts.start(self.cfg, stop)
            try:
                self.assertTrue(entered.wait(5))
                task_id = self.queued()
                self.d.start_ready()
                self.assertIn(task_id, self.d.running)
                task = self.row(task_id)
                resources.acquire_wait(self.cfg, self.conn, task, 'unity_batch', 300)
                self.assertEqual(len(resources.leases(self.conn)), 1)
                resources.release(self.cfg, self.conn, task, 'unity_batch')
                self.assertFalse(release.is_set())
                self.assertIsNone(self.row(task_id)['hold'])
            finally:
                stop.set(); release.set(); thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

    def test_daemon_lifecycle_starts_and_stops_observer_without_workers(self):
        with patch.object(alerts, 'start') as start, \
                patch.object(runner.signal, 'signal'), patch.object(self.d, 'recover'), \
                patch('echo_daemon.activation.recover'), \
                patch.object(self.d, 'tick', side_effect=self.d._stop), patch.object(runner.time, 'sleep'):
            self.d.run_forever()
        start.assert_called_once_with(self.cfg, self.d.shutdown_requested)
        self.assertTrue(self.d.shutdown_requested.is_set())
        start.return_value.join.assert_called_once_with(timeout=15)
