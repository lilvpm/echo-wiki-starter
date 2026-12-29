"""Opt-in real-time scheduler qualification, entirely disposable.

ECHO_UNATTENDED=1 python3 -m unittest discover -s daemon/tests -p test_unattended.py
Run three times consecutively against the same final runtime inputs for the
release gate. A shortened run is a fault regression, never real-time evidence.
The simulated build is an actual long-lived fake-agent process, not Unity.
"""
import hashlib
import json
import os
from pathlib import Path
import signal
import shutil
import threading
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import db, execution, procinfo
from echo_daemon.automerge import AutoMerge
from echo_daemon.runner import Daemon, pid_started
from echo_daemon.workers import Workers


@unittest.skipUnless(os.environ.get('ECHO_UNATTENDED') == '1', 'opt-in real-time unattended qualification')
class UnattendedTests(unittest.TestCase):
    setUp = fixtures.AutoMergeTests.setUp
    pr = fixtures.AutoMergeTests.pr
    submit = fixtures.DaemonTests.submit

    def tearDown(self):
        if hasattr(self, 'stop'):
            self.stop.set()
            self.monitor.join(5)
        self.d._stop()
        if self.d.workers:
            self.d.workers.close()
        for running in self.d.running.values():
            try:
                os.killpg(running.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if running.proc:
                running.proc.wait(timeout=5)
        self.conn.close()
        if os.environ.get('ECHO_QUALIFICATION_ARTIFACTS'):
            destination = Path(os.environ['ECHO_QUALIFICATION_ARTIFACTS'])
            destination.mkdir(parents=True, exist_ok=True)
            shutil.copytree(self.cfg.state_dir, destination / 'state', dirs_exist_ok=True)
            shutil.copy2(self.state, destination / 'fake-github.json')
        fixtures.AutoMergeTests.tearDown(self)

    def observer(self):
        self.stop = threading.Event()
        self.monitor = threading.Thread(target=execution.monitor, args=(self.cfg, self.stop))
        self.monitor.start()

    def test_unattended_scenario(self):
        def interrupted(signum, frame):
            raise RuntimeError(f'Qualification interrupted by signal {signum}; not a pass')
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, interrupted)
            self.addCleanup(signal.signal, sig, previous)
        print('UNATTENDED_LAUNCH ' + json.dumps(dict(pid=os.getpid(),
            identity=pid_started(os.getpid()), state_dir=str(self.cfg.state_dir))), flush=True)
        self.assertIsNotNone(pid_started(os.getpid()),
            'Qualification blocked: native process identity inspection is unavailable. '
            'Run in an authorized qualification environment; do not substitute simulated identity evidence.')
        capability = procinfo.preflight()
        self.assertNotEqual(capability['process_identity'], 'unavailable', capability)
        print('UNATTENDED_PREFLIGHT ' + json.dumps(capability), flush=True)
        duration = float(os.environ.get('ECHO_UNATTENDED_SECONDS', '2700'))
        self.assertGreaterEqual(duration, 45)
        minute = duration / 45
        self.cfg.raw['daemon'].update(max_concurrent=5, max_concurrent_writers=1)
        self.cfg.raw['execution'] = dict(quota_admission=True, progress_reports=True,
            progress_seconds=30*minute, deterministic_recovery=True, slow_workers=True,
            process_inventory=True)
        self.cfg.raw['automerge'].update(required_checks=['review'], review_before_authorization=True,
            recover_check_waits=True, review_profile='reader', poll_seconds=1)
        self.pr(author=False, files=('daemon/candidate.py',), checks=('FAILURE',))
        self.d.workers = Workers(self.d)
        self.observer()
        candidate = self.tmp / 'previous-candidate'; candidate.write_text('complete unchanged candidate')
        candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
        writer = self.submit(f'SLEEP {35*minute}', timeout_seconds=duration+60)
        fresh = self.submit('fresh independent objective', timeout_seconds=60)
        research = self.submit('normal research', profile='reader')
        cancelled = self.submit(f'SLEEP {duration+60}', profile='reader', timeout_seconds=duration+120)
        latencies, events = [], {}
        started = time.monotonic()
        start_wall = time.time()
        build_identity = None
        quota = None
        mid = None
        next_progress = 0
        printed_events = set()
        # Only Git transport and remote state are fixtures; review tasks execute
        # the local fake CLI through the real scheduler and accounting path.
        with patch.object(AutoMerge, 'fetch', lambda am, info: None), patch.object(
                AutoMerge, 'changed_files', lambda am, info: [('M', 'daemon/candidate.py')]):
            mid = self.d.automerge.request(7, author_agent='fake')
            while time.monotonic() - started < duration:
                now = time.monotonic() - started
                before = time.monotonic(); self.d.tick(); latencies.append(time.monotonic()-before)
                build = db.get(self.conn, writer)
                if build['pid'] and build_identity is None:
                    build_identity = (build['pid'], build['pid_started'])
                    self.assertIsNotNone(build_identity[1], 'native build identity inspection became unavailable')
                if now >= 2*minute and 'quota' not in events:
                    quota = self.submit('NATIVEQUOTAONCE', profile='reader', timeout_seconds=120)
                    events['quota'] = now
                if now >= 15*minute and 'restart' not in events:
                    self.stop.set(); self.monitor.join(5)
                    self.d._stop(); self.d.workers.close(); self.conn.close()
                    self.d = Daemon(self.cfg); self.conn = self.d.conn
                    self.d.recover(); self.d.workers = Workers(self.d); self.observer()
                    events['restart'] = now
                    self.assertEqual((db.get(self.conn, writer)['pid'], db.get(self.conn, writer)['pid_started']), build_identity)
                if 29*minute <= now < 34*minute:
                    self.assertEqual(build['status'], 'running')
                    self.assertEqual(pid_started(build_identity[0]), build_identity[1])
                if now >= 31*minute and 'report' not in events:
                    reports = execution.inspection(self.conn, writer)['progress_reports']
                    self.assertEqual(len(reports), 1)
                    report_time = self.conn.execute('SELECT created_at FROM progress_reports WHERE task_id=?', (writer,)).fetchone()[0]
                    self.assertLessEqual(abs(report_time-start_wall-30*minute), 60)
                    events['report'] = now
                if now >= 40*minute and 'check' not in events:
                    remote = json.loads(self.state.read_text())
                    remote['prs']['7']['statusCheckRollup'][0]['conclusion'] = 'SUCCESS'
                    self.state.write_text(json.dumps(remote)); events['check'] = now
                if now >= 42*minute and 'cancel' not in events:
                    db.request_cancel(self.conn, cancelled); events['cancel'] = now
                if 'cancel' in events and db.get(self.conn, cancelled)['status'] == 'cancelled':
                    events.setdefault('cancel_done', now)
                if now >= next_progress or set(events) != printed_events:
                    print('UNATTENDED_PROGRESS ' + json.dumps(dict(
                        utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                        elapsed_seconds=round(now, 2), duration_seconds=duration,
                        build_status=build['status'], build_pid=build['pid'],
                        events=events, review_state=self.d.automerge._get(mid)['state'])), flush=True)
                    next_progress = now + 5*minute
                    printed_events = set(events)
                time.sleep(min(.5, minute/10))
            self.assertEqual(db.get(self.conn, writer)['status'], 'done')
            self.assertEqual(db.get(self.conn, fresh)['status'], 'done')
            self.assertIsNone(db.get(self.conn, fresh)['parent_id'])
            self.assertEqual(db.get(self.conn, research)['status'], 'done')
            self.assertEqual(db.get(self.conn, quota)['status'], 'done')
            self.assertEqual(db.get(self.conn, quota)['quota_retries'], 1)
            self.assertEqual(db.get(self.conn, cancelled)['status'], 'cancelled')
            self.assertLessEqual(events['cancel_done'] - events['cancel'], 60)
            for tid in (writer, fresh, research, cancelled):
                self.assertEqual(db.get(self.conn, tid)['attempts'], 1)
            self.assertEqual(self.d.automerge._get(mid)['state'], 'authorization')
            self.assertNotIn('merged', json.loads(self.state.read_text()))
            self.assertEqual(hashlib.sha256(candidate.read_bytes()).hexdigest(), candidate_hash)
            self.assertEqual(len(execution.inspection(self.conn, writer)['progress_reports']), 1)
            self.assertTrue(execution.inspection(self.conn, cancelled)['checkpoint'])
        latencies.sort()
        evidence = dict(duration_seconds=time.monotonic()-started, real_time=duration>=2700,
                        p95_tick_seconds=latencies[int(len(latencies)*.95)], events=events,
                        limitations=['Simulated build and GitHub; no Unity/provider qualification',
                                     'Idempotent child-operation recovery covered separately'])
        self.assertLessEqual(evidence['p95_tick_seconds'], 5)
        print('UNATTENDED_EVIDENCE ' + json.dumps(evidence), flush=True)
