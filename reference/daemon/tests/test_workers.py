"""Scheduler concurrency fixtures: local fake agents, no service or provider calls."""
import threading
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import db
from echo_daemon.runner import Daemon
from echo_daemon.workers import Workers


class WorkerTests(unittest.TestCase):
    setUp = fixtures.DaemonTests.setUp
    submit = fixtures.DaemonTests.submit
    run_until = fixtures.DaemonTests.run_until

    def tearDown(self):
        self.d._stop()
        if self.d.workers:
            self.d.workers.close()
        fixtures.DaemonTests.tearDown(self)
        self.conn.close()

    def enable(self):
        self.d.workers = Workers(self.d)

    def test_slow_context_does_not_block_independent_launch_or_cancel(self):
        self.enable()
        first = self.submit('slow writer')
        same_lock = self.submit('next writer')
        reader = self.submit('normal reader', profile='reader')
        entered, release = threading.Event(), threading.Event()
        original = Daemon.prompt_for

        def prompt(worker, task, *args):
            if task['id'] == first:
                entered.set()
                self.assertTrue(release.wait(10))
            return original(worker, task, *args)

        with patch.object(Daemon, 'prompt_for', prompt):
            try:
                started = time.monotonic()
                self.d.tick()
                self.assertLess(time.monotonic() - started, 1)
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.run_until(reader, limit=6)['status'], 'done')
                self.assertEqual(db.get(self.conn, same_lock)['attempts'], 0)
                db.request_cancel(self.conn, first)
                self.d.tick()
                self.assertEqual(db.get(self.conn, first)['status'], 'cancel_requested')
            finally:
                release.set()
            self.assertEqual(self.run_until(first, limit=6)['status'], 'cancelled')
            self.assertEqual(db.get(self.conn, first)['attempts'], 0)
            self.assertEqual(self.run_until(same_lock, limit=6)['status'], 'done')

    def test_shutdown_during_setup_keeps_task_queued_without_spawning(self):
        self.enable()
        tid = self.submit('normal')
        entered, release = threading.Event(), threading.Event()
        original = Daemon.prompt_for

        def prompt(worker, *args):
            entered.set()
            self.assertTrue(release.wait(10))
            return original(worker, *args)

        with patch.object(Daemon, 'prompt_for', prompt):
            try:
                self.d.tick()
                self.assertTrue(entered.wait(5))
                self.d._stop()
            finally:
                release.set()
            self.d.workers.close()
        self.assertEqual(db.get(self.conn, tid)['status'], 'queued')
        self.assertEqual(db.get(self.conn, tid)['attempts'], 0)
        self.assertFalse(self.d.running)

    def test_slow_finalization_retains_writer_slot_and_allows_reader(self):
        self.enable()
        first = self.submit('normal writer')
        other = self.submit('normal reader', profile='reader')
        queued = self.submit('next writer')
        entered, release = threading.Event(), threading.Event()
        original = Daemon.finalize

        def finalize(worker, task, *args, **kwargs):
            if task['id'] == first:
                entered.set()
                self.assertTrue(release.wait(10))
            return original(worker, task, *args, **kwargs)

        with patch.object(Daemon, 'finalize', finalize):
            try:
                self.assertEqual(self.run_until(other, limit=6)['status'], 'done')
                end = time.monotonic() + 5
                while not entered.is_set() and time.monotonic() < end:
                    self.d.tick()
                    time.sleep(.02)
                self.assertTrue(entered.is_set())
                self.assertEqual(db.get(self.conn, queued)['attempts'], 0)
                db.request_cancel(self.conn, first)
            finally:
                release.set()
            self.assertEqual(self.run_until(first, limit=6)['status'], 'cancelled')
        self.assertEqual(self.run_until(queued, limit=6)['status'], 'done')

    def test_worker_failure_preserves_hold_and_prevents_repeated_setup(self):
        self.enable()
        tid = self.submit('normal')
        with patch.object(Daemon, 'prepare_workdir', side_effect=RuntimeError('fixture setup failure')):
            result = self.run_until(tid, limit=5)
        self.assertEqual(result['status'], 'needs_decision')
        self.assertIn('reconciliation required', result['hold'])
        self.d.tick()
        self.assertEqual(db.get(self.conn, tid)['attempts'], 0)

    def post_commit_error(self, live, restart):
        from echo_daemon import approvals, steering
        import subprocess
        self.enable()
        marker = self.tmp / 'must-not-run'
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        self.cfg.raw['approvals'] = dict(categories=dict(messages=dict(summary='fixture')))
        self.cfg.raw['steering'] = dict(enabled=True, live_claude=live)
        self.cfg.raw['daemon']['keep_awake'] = not live
        parent = self.submit('approval fixture')
        db.update(self.conn, parent, status='needs_approval')
        aid = approvals.request(self.cfg, self.conn, db.get(self.conn, parent),
                                {'approval': {'category': 'messages', 'action': f'SLEEP 3 TOUCH[{marker}]'}})
        tid = approvals.decide(self.cfg, self.conn, aid, True, source='fixture')
        self.conn.execute("INSERT INTO claims(root_task,task_id,workspace,path,created_at) VALUES (?,?,?,?,?)",
                          (parent, tid, 'ws', '/ws/file', 1))
        real = subprocess.Popen
        def launch(*args, **kwargs):
            if args[0][0] == 'caffeinate':
                raise RuntimeError('post-registration failure')
            return real(*args, **kwargs)
        with patch.object(subprocess, 'Popen', side_effect=launch), \
                patch.object(steering.Pump, 'start', side_effect=RuntimeError('pump failed')):
            running, _ = self.d.workers._run('launch', tid, ())
        self.assertIsNotNone(running)
        self.assertEqual(db.get(self.conn, tid)['status'], 'cancel_requested')
        if restart:
            self.d.recover()
            self.d.handle_cancels()
            running.proc.wait(timeout=3)
        else:
            self.d.running[tid] = running
            running.deadline = time.time() - 1
            self.d.handle_cancels()
        result = self.run_until(tid, limit=6)
        self.assertEqual(result['status'], 'cancelled')
        self.assertTrue(result['hold'])
        self.assertFalse(marker.exists())
        self.assertTrue(self.conn.execute('SELECT 1 FROM claims WHERE released_at IS NULL').fetchone())
        self.assertIn('exited', [r['kind'] for r in db.events_for(self.conn, tid)])
        self.assertEqual(approvals.get(self.conn, aid)['status'], 'used')

    def test_worker_retains_unlocked_process_after_setup_failure(self):
        self.post_commit_error(False, False)

    def test_worker_retains_live_process_for_restart_and_finalization(self):
        self.post_commit_error(True, True)

    def test_partial_outcome_unblocks_independent_leaf_without_owner_intervention(self):
        self.enable()
        parent = self.submit('PARTIALOUTCOMES', outcomes=['prepare candidate', 'external validation'])
        independent = self.submit('local follow-through', profile='reader',
            dependencies=[{'task':parent, 'condition':'outcome', 'outcome':'1'}])
        dependent = self.submit('complete release', dependencies=[{'task':parent,'condition':'done'}])
        self.assertEqual(self.run_until(independent, limit=6)['status'], 'done')
        self.assertEqual(self.run_until(dependent, limit=6)['status'], 'blocked')
        self.assertEqual(db.get(self.conn, parent)['status'], 'blocked')
        self.assertEqual(db.get(self.conn, dependent)['attempts'], 0)
        self.assertEqual(db.get(self.conn, independent)['attempts'], 1)

    def test_never_started_cancel_bypasses_busy_writer_and_full_launch_capacity(self):
        writer=self.submit('SLEEP 30')
        self.d.start_ready()
        self.assertIn(writer,self.d.running)
        self.cfg.daemon['max_concurrent']=1
        self.enable()
        queued=self.submit('must not launch')
        db.request_cancel(self.conn,queued)
        result=self.run_until(queued,limit=3)
        self.assertEqual(result['status'],'cancelled')
        self.assertEqual(result['attempts'],0)
        self.assertIn(writer,self.d.running)
        self.assertEqual(db.get(self.conn,writer)['status'],'running')

    def test_recovered_finalizations_queue_with_reservations_above_reduced_cap(self):
        self.cfg.daemon['max_concurrent']=1
        self.enable()
        ids=[self.submit('exited writer during restart')]
        ids += [self.submit('exited reader during restart', profile='reader') for _ in range(4)]
        for tid in ids:
            db.update(self.conn,tid,status='running',started_at=1)
        db.update(self.conn,ids[-1],status='cancel_requested')
        queued=self.submit('must wait for finalizers')
        release=threading.Event(); entered=threading.Event(); calls=[]; active=[]; peak=[]
        guard=threading.Lock()
        def finalize(worker,task,*args,**kwargs):
            with guard:
                calls.append(task['id']); active.append(task['id']); peak.append(len(active))
                if len(active)==2: entered.set()
            self.assertTrue(release.wait(10))
            worker.close(task['id'],kwargs.get('forced') or 'done',summary='fixture finalized')
            with guard: active.remove(task['id'])
        with patch.object(Daemon,'finalize',finalize), patch('echo_daemon.runner.agent_alive',return_value=False):
            try:
                self.d.recover()
                self.assertTrue(entered.wait(5))
                self.assertEqual(len(self.d.workers.finalizations),3)
                self.assertEqual(len(self.d.workers.active_tasks()),5)
                self.d.tick()
                self.assertEqual(db.get(self.conn,queued)['attempts'],0)
            finally:
                release.set()
            end=time.monotonic()+5
            while time.monotonic()<end and any(db.get(self.conn,tid)['status'] not in db.TERMINAL for tid in ids):
                self.d.workers.collect(); time.sleep(.01)
        self.assertEqual(sorted(calls),ids)
        self.assertEqual(max(peak),2)
        self.assertTrue(all(db.get(self.conn,tid)['status']=='done' for tid in ids[:-1]))
        self.assertEqual(db.get(self.conn,ids[-1])['status'],'cancelled')
        self.assertEqual(db.get(self.conn,queued)['attempts'],0)

    def test_finalization_respects_live_writer_lock_and_shutdown_preserves_pending(self):
        writer=self.submit('SLEEP 30')
        self.d.start_ready(); self.enable()
        exited=self.submit('exited before restart')
        db.update(self.conn,exited,status='running',started_at=1)
        self.assertTrue(self.d.workers.submit(('task',exited),'finalize',task_id=exited,
                                            lock=self.d.lock_for(db.get(self.conn,exited)),args=((0,),{})))
        self.assertIn(('task',exited),self.d.workers.finalizations)
        self.d._stop()
        started=time.monotonic(); self.d.workers.close()
        self.assertLess(time.monotonic()-started,2)
        self.assertEqual(db.get(self.conn,exited)['status'],'running')
        self.assertEqual(db.get(self.conn,writer)['status'],'running')

    def test_restart_preserves_deferred_stop_reason_but_not_for_a_new_run(self):
        from echo_daemon.runner import OPERATION_STOP
        writer=self.submit('SLEEP 30'); self.d.start_ready(); self.enable()
        exited=self.submit('stopped before finalization')
        db.update(self.conn,exited,status='running',started_at=1,log_path='original-run')
        self.d.workers.submit(('task',exited),'finalize',task_id=exited,
                              lock=self.d.lock_for(db.get(self.conn,exited)),
                              args=((0,),{'stopped':OPERATION_STOP}))
        self.d._stop(); self.d.workers.close()
        fresh=Daemon(self.cfg)
        try:
            with patch.object(fresh,'finalize') as finalize:
                fresh.recover()
                self.assertEqual(finalize.call_count,1)
                self.assertEqual(finalize.call_args.args[0]['id'],exited)
                self.assertEqual(finalize.call_args.kwargs,{'stopped':OPERATION_STOP})
            db.update(self.conn,exited,started_at=2,log_path='new-run')
            with patch.object(fresh,'finalize') as finalize:
                fresh.recover()
                self.assertEqual(finalize.call_args.kwargs,{'interrupted':True})
        finally:
            fresh.conn.close()

    def test_reap_retains_exited_task_when_finalization_submission_is_rejected(self):
        tid=self.submit('normal')
        self.d.start_ready()
        self.d.running[tid].proc.wait(timeout=5)
        self.enable()
        with patch.object(self.d.workers,'submit',return_value=False):
            self.d.reap()
        self.assertIn(tid,self.d.running)
        self.d.reap()
        self.assertNotIn(tid,self.d.running)
        self.assertEqual(self.run_until(tid,limit=5)['status'],'done')
        self.d.workers.close()
        count=self.conn.execute("SELECT count(*) FROM events WHERE task_id=? AND kind='finished'",(tid,)).fetchone()[0]
        self.assertEqual(count,1)

    def test_queued_closures_are_bounded_and_hold_workspace_reservations(self):
        self.enable()
        ids = [self.submit('queued writer') for _ in range(20)]
        entered, release = threading.Event(), threading.Event()
        original = Daemon.cleanup_workdir
        def cleanup(worker, *args):
            entered.set(); self.assertTrue(release.wait(10)); return original(worker, *args)
        with patch.object(Daemon, 'cleanup_workdir', cleanup):
            try:
                for tid in ids:
                    self.d.close(tid, 'blocked')
                self.assertTrue(entered.wait(5))
                self.assertEqual(len(self.d.workers.active_tasks()), 1)
                self.d.start_ready()
                self.assertTrue(all(db.get(self.conn, tid)['attempts'] == 0 for tid in ids))
            finally:
                release.set()
