import json
import subprocess
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import db, operations, procinfo, validation
from echo_daemon.runner import Running


class OperationTests(unittest.TestCase):
    setUp = fixtures.DaemonTests.setUp
    tearDown = fixtures.DaemonTests.tearDown
    submit = fixtures.DaemonTests.submit

    def test_registered_descendants_exit_reparent_and_pid_reuse(self):
        tid = self.submit('build')
        db.update(self.conn, tid, status='running', pid=100, pid_started='Thu Dec  3 00:00:00 2026', log_path='run')
        task = db.get(self.conn, tid)
        identity = 'Thu Dec 3 00:00:00 2026'
        def row(pid, parent, group=100, stamp=identity):
            return dict(pid=pid, parent=parent, group=group, identity=stamp, state='S')
        snapshot = {100: row(100, 1), 101: row(101, 100), 102: row(102, 101, 102), 900: row(900, 1)}
        observed = operations.inventory(self.conn, task, snapshot, 10)
        self.assertEqual(observed['registered_alive'], 3)
        # A previously attributed escaped child remains in the inventory after reparenting.
        later = procinfo.ProcessSnapshot({102: row(102, 1, 102), 101: row(101, 1, stamp='new owner'), 900: row(900, 1)})
        later.missing_state = lambda pid: 'gone'
        observed = operations.inventory(self.conn, task, later, 12)
        self.assertEqual(observed['registered_alive'], 1)
        self.assertIn('unknown', observed['cleanup'])
        states = {r['pid']: r['state'] for r in self.conn.execute('SELECT * FROM process_inventory')}
        self.assertEqual(states, {100:'gone', 101:'reused', 102:'alive'})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE kind='registered_process_exit'").fetchone()[0], 1)
        operations.inventory(self.conn, task, later, 14)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE kind='registered_process_exit'").fetchone()[0], 1)
        self.assertIsNone(operations.inventory(self.conn, task, None, 16)['registered_alive'])

    def test_denied_diagnostic_is_unknown_and_never_signals(self):
        with patch('echo_daemon.procinfo._lib', return_value=None), \
                patch.object(operations.subprocess, 'run', side_effect=PermissionError('fixture denial')):
            self.assertIsNone(operations.process_snapshot())
        tid = self.submit('build'); db.update(self.conn, tid, pid=123, pid_started='original')
        running = Running(tid, 123, None, 100, self.tmp/'log', 'ws')
        with patch('echo_daemon.runner.pid_started', return_value='reused'), patch('os.killpg') as kill:
            self.d.kill(running, 'cancelled by owner')
            kill.assert_not_called()

    def test_partial_native_snapshot_retains_unknown_children_and_cleanup_bound(self):
        tid = self.submit('build')
        db.update(self.conn, tid, status='running', pid=100, pid_started='root', log_path='run')
        original = {100:dict(pid=100,parent=1,group=100,identity='root',state='S'),
                    101:dict(pid=101,parent=100,group=101,identity='child',state='S')}
        operations.inventory(self.conn, db.get(self.conn, tid), original, 1)
        partial = procinfo.ProcessSnapshot({100: original[100]})
        with patch.object(procinfo.os, 'kill', side_effect=PermissionError):
            observation = operations.inventory(self.conn, db.get(self.conn, tid), partial, 2)
        self.assertIsNone(observation['registered_alive'])
        self.assertEqual(observation['registered_unknown'], 1)
        self.assertFalse(self.conn.execute("SELECT 1 FROM events WHERE kind='registered_process_exit'").fetchone())
        db.update(self.conn, tid, status='cancelled', finished_at=3)
        operations.stop_registered(self.conn, db.get(self.conn, tid), partial, 64)
        self.assertEqual({r[0] for r in self.conn.execute('SELECT state FROM process_inventory')}, {'unresolved'})

    def test_cancel_registered_escape_is_bounded_and_never_signals_reused_pid(self):
        tid = self.submit('build')
        db.update(self.conn, tid, status='running', pid=100, pid_started='root', log_path='run')
        original = {100:dict(pid=100,parent=1,group=100,identity='root',state='S'),
                    101:dict(pid=101,parent=100,group=101,identity='child',state='S')}
        operations.inventory(self.conn, db.get(self.conn, tid), original, 1)
        escaped = {100:dict(original[100], identity='unrelated'), 101:dict(original[101], parent=1)}
        with patch.object(operations.os, 'kill') as kill:
            operations.stop_registered(self.conn, db.get(self.conn, tid), escaped, 2)
            kill.assert_not_called()  # silence or a changed process never means cancel
            db.request_cancel(self.conn, tid)
            operations.stop_registered(self.conn, db.get(self.conn, tid), None, 2)
            kill.assert_not_called()
            operations.stop_registered(self.conn, db.get(self.conn, tid), escaped, 2)
            self.assertEqual(kill.call_args.args[0], 101)
            term = self.conn.execute("SELECT ts FROM events WHERE kind='registered_cancel_term'").fetchone()[0]
            operations.stop_registered(self.conn, db.get(self.conn, tid), escaped, term+5)
            self.assertEqual(kill.call_count, 1)
            operations.stop_registered(self.conn, db.get(self.conn, tid), escaped, term+11)
            operations.stop_registered(self.conn, db.get(self.conn, tid), escaped, term+12)
            self.assertEqual(kill.call_count, 2)
            self.assertTrue(all(call.args[0] == 101 for call in kill.call_args_list))
            db.update(self.conn, tid, status='cancelled', finished_at=term+12, pid=None)
            operations.stop_registered(self.conn, db.get(self.conn, tid), escaped, term+73)
            self.assertEqual(self.conn.execute("SELECT count(*) FROM process_inventory WHERE state='alive'").fetchone()[0], 0)
            self.assertEqual(kill.call_count, 2)

    def test_idempotent_read_retries_once_and_retains_durable_allowance(self):
        tid = self.submit('read'); calls = []
        def read():
            calls.append(1)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired('fixture read', 1)
            return 'verified result'
        result = operations.retry_read(self.conn, tid, 'fixture', read,
                                       transient=lambda error: isinstance(error, subprocess.TimeoutExpired))
        self.assertEqual(result, 'verified result')
        reopened = db.connect(self.cfg.db_path)
        try:
            operations.retry_read(reopened, tid, 'fixture', read, transient=lambda error: True)
            self.assertEqual(len(calls), 2)
        finally:
            reopened.close()
        row = self.conn.execute('SELECT * FROM operations').fetchone()
        self.assertEqual((row['state'], json.loads(row['detail'])['attempts']), ('done', 2))

    def test_permission_interruption_and_cancellation_never_auto_retry(self):
        tid = self.submit('read')
        with patch('builtins.print') as call:
            with self.assertRaises(RuntimeError):
                operations.retry_read(self.conn, tid, 'cancel', call, transient=lambda e: True, cancelled=lambda: True)
            call.assert_not_called()
        def denied():
            raise PermissionError('fixture permission denial')
        with self.assertRaises(PermissionError):
            operations.retry_read(self.conn, tid, 'denied', denied, transient=lambda error: True)
        with self.assertRaisesRegex(RuntimeError, 'not classified'):
            operations.retry_read(self.conn, tid, 'denied', denied, transient=lambda error: True)
        op = operations.begin(self.conn, tid, 'build')
        operations.interrupted(self.conn)
        self.assertEqual(self.conn.execute('SELECT state FROM operations WHERE id=?',(op,)).fetchone()[0], 'unresolved')

    def test_reconciled_fetch_keeps_retry_bound_and_does_not_unlock_unknown_operations(self):
        tid=self.submit('fetch')
        for used in (1, 2):
            key=f'fetch-{used}'; ident=f'read:{tid}:{key}'
            self.conn.execute('INSERT INTO operations VALUES (?,?,?,?,?,?,?)',
                              (ident,tid,'idempotent_read','unresolved',1,2,json.dumps({'attempts':used})))
            with patch('builtins.print') as call:
                with self.assertRaisesRegex(RuntimeError,'reconciliation'):
                    operations.retry_read(self.conn,tid,key,call,transient=lambda e:True)
                if used == 1:
                    operations.retry_read(self.conn,tid,key,call,transient=lambda e:True,reconcile_interrupted=True)
                    call.assert_called_once()
                else:
                    with self.assertRaisesRegex(RuntimeError,'bounded read retry exhausted'):
                        operations.retry_read(self.conn,tid,key,call,transient=lambda e:True,reconcile_interrupted=True)
                    call.assert_not_called()

    def test_candidate_reuse_new_directory_and_failed_build_preserve_previous(self):
        source = self.tmp/'source'; source.write_text('one')
        context = dict(toolchain='Unity', target='web', defines=[], settings={}, builder='version', packages={})
        first = validation.inputs('artifact', self.tmp, ['source'], context, complete=True)
        store = self.tmp/'candidates'
        plan = validation.prepare_candidate(store, 'one', first, reason='player acceptance')
        from pathlib import Path
        candidate = Path(plan['directory']); player = Path(plan['output'])/'player'; player.write_text('good')
        evidence = validation.complete_candidate(candidate, first, coverage=['startup'], success=True,
                                                  metrics={'editor_launches':1, 'imports_reloads':1,'player_builds':1})
        self.assertEqual(validation.prepare_candidate(store, 'two', first, reason='unchanged handoff')['action'], 'reuse')
        with self.assertRaisesRegex(ValueError, 'already terminal'):
            validation.complete_candidate(candidate, first, coverage=[], success=True)
        source.write_text('two')
        changed = validation.inputs('artifact', self.tmp, ['source'], context, complete=True)
        failed = validation.prepare_candidate(store, 'two', changed, reason='runtime dependency changed')
        validation.complete_candidate(failed['directory'], changed, coverage=[], success=False, logs=['first error'])
        self.assertEqual(player.read_text(), 'good')
        self.assertTrue(validation.reusable(json.loads(evidence.read_text()), first)[0])
        with self.assertRaisesRegex(ValueError, 'already terminal'):
            validation.complete_candidate(failed['directory'], changed, coverage=[], success=True)
        next_candidate = validation.prepare_candidate(store, 'three', changed, reason='corrected failure')
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            validation.complete_candidate(next_candidate['directory'], first, coverage=[], success=True)

    def test_candidate_rejects_symlinks_and_unknown_closure(self):
        from pathlib import Path
        source = self.tmp/'source'; source.write_text('one')
        context = dict(toolchain='Unity', target='web', defines=[], settings={}, builder='v1', packages={})
        manifest = validation.inputs('artifact', self.tmp, ['source'], context, complete=False)
        plan = validation.prepare_candidate(self.tmp/'store', 'one', manifest, reason='uncertain surface')
        output = Path(plan['output'])/'player'; output.write_text('candidate')
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            validation.complete_candidate(plan['directory'], manifest, coverage=[], success=True)
        output.unlink(); output.symlink_to(source)
        with self.assertRaisesRegex(ValueError, 'regular files'):
            validation.complete_candidate(plan['directory'], manifest, coverage=[], success=True)


class ProcessHoldReconciliationTests(unittest.TestCase):
    """Dec 8, 2026 (#381, #422): a step that ended needing a decision kept a leftover-process
    hold for a day after the processes were gone, because nothing observed it again."""
    setUp = fixtures.DaemonTests.setUp
    tearDown = fixtures.DaemonTests.tearDown
    submit = fixtures.DaemonTests.submit

    def held_step(self, extra=None):
        tid = self.submit('build')
        db.update(self.conn, tid, status='running', pid=100, pid_started='root', log_path='run')
        alive = {100: dict(pid=100, parent=1, group=100, identity='root', state='S'),
                 101: dict(pid=101, parent=100, group=101, identity='helper', state='S'),
                 102: dict(pid=102, parent=101, group=101, identity='licensing', state='S')}
        operations.inventory(self.conn, db.get(self.conn, tid), alive, 1)
        hold = '; '.join(filter(None, [extra, operations.PROCESS_HOLD]))
        db.update(self.conn, tid, status='needs_decision', finished_at=2, hold=hold, session_id='s')
        return tid, alive

    def snap(self, rows):
        return procinfo.ProcessSnapshot(rows)

    def test_hold_lifts_only_when_every_registered_process_is_positively_gone(self):
        tid, alive = self.held_step()
        follow = db.create_followup(self.conn, db.get(self.conn, tid), 'next', source='voice-reply')
        # Re-parented helpers still running (root exited): the hold stays.
        orphans = {101: dict(alive[101], parent=1), 102: dict(alive[102], parent=1)}
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            from echo_daemon import execution
            execution.reconcile_held(self.conn, self.snap(orphans), 10)
        self.assertEqual(db.get(self.conn, tid)['hold'], operations.PROCESS_HOLD)
        # One helper exits, the other's identity is unobservable: still held.
        def kill(pid, sig):
            raise PermissionError if pid == 102 else ProcessLookupError
        with patch.object(procinfo.os, 'kill', side_effect=kill):
            execution.reconcile_held(self.conn, self.snap({}), 20)
        self.assertEqual(db.get(self.conn, tid)['hold'], operations.PROCESS_HOLD)
        # PID 102 now belongs to an unrelated process: the original is gone. Lifted.
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            execution.reconcile_held(self.conn, self.snap({102: dict(alive[102], identity='someone else')}), 30)
        self.assertIsNone(db.get(self.conn, tid)['hold'])
        event = self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='hold_cleared'", (tid,)).fetchone()
        self.assertEqual(json.loads(event[0])['by'], 'process reconciliation')
        self.assertEqual(db.get(self.conn, tid)['status'], 'needs_decision')   # status untouched
        from echo_daemon import scheduling
        self.assertNotEqual(scheduling.wait(self.cfg, self.conn, db.get(self.conn, follow), []),
                            'workstream safety hold')

    def test_other_flags_survive_and_an_owner_change_wins(self):
        tid, _ = self.held_step(extra='Model mismatch: asked opus, ran sonnet')
        gone = self.snap({})
        stale = db.get(self.conn, tid)
        db.update(self.conn, tid, hold='owner changed this meanwhile')
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            operations.reconcile_process_hold(self.conn, stale, gone, 10)
        self.assertEqual(db.get(self.conn, tid)['hold'], 'owner changed this meanwhile')
        db.update(self.conn, tid, hold=stale['hold'])
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            operations.reconcile_process_hold(self.conn, db.get(self.conn, tid), gone, 11)
        self.assertEqual(db.get(self.conn, tid)['hold'], 'Model mismatch: asked opus, ran sonnet')

    def test_running_steps_and_unrelated_holds_are_left_to_their_owners(self):
        tid, _ = self.held_step()
        other = self.submit('other')
        db.update(self.conn, other, status='needs_decision', hold='Recorded process PID was reused; cleanup unverified')
        db.update(self.conn, tid, status='running')
        from echo_daemon import execution
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            observed = dict(execution.reconcile_held(self.conn, self.snap({}), 10))
        self.assertNotIn(tid, observed)                  # running steps belong to the main loop
        self.assertEqual(observed[other]['total'], 0)    # no recorded identity = no evidence: kept
        self.assertEqual(db.get(self.conn, tid)['hold'], operations.PROCESS_HOLD)
        self.assertIn('PID was reused', db.get(self.conn, other)['hold'])
        self.assertIsNone(operations.reconcile_process_hold(self.conn, db.get(self.conn, tid), None, 11))

    def test_real_monitor_lifts_a_stale_hold_from_kernel_evidence(self):
        import os, threading, time
        from echo_daemon import execution
        pid = next(p for p in range(99990, 30000, -7) if not _exists(p))
        tid = self.submit('build')
        db.update(self.conn, tid, status='needs_decision', pid=pid, pid_started='gone root', log_path='run',
                  finished_at=time.time(), hold=operations.PROCESS_HOLD)
        self.conn.execute('INSERT INTO process_inventory VALUES (?,?,?,?,?,?,?,?,?)',
                          (tid, 'run', pid, 'Mon Dec 7 19:52:03 2026', 1, pid, 1, 1, 'alive'))
        self.cfg.raw['execution'] = dict(process_inventory=True)
        stop = threading.Event()
        with patch.object(execution, 'HELD_PROCESS_INTERVAL', 0.1):
            thread = threading.Thread(target=execution.monitor, args=(self.cfg, stop)); thread.start()
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and db.get(self.conn, tid)['hold']:
                    time.sleep(0.05)
            finally:
                stop.set(); thread.join(10)
        self.assertIsNone(db.get(self.conn, tid)['hold'])
        self.assertEqual(self.conn.execute('SELECT state FROM process_inventory WHERE task_id=?', (tid,)).fetchone()[0], 'gone')


def _exists(pid):
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class CleanupHoldAndClaimReconciliationTests(unittest.TestCase):
    """Dec 10, 2026 (audit #481): #412 kept a timeout cleanup hold 65 h after all 1,775
    recorded processes were gone; #346 kept claims 113 h after its step stopped."""
    setUp = fixtures.DaemonTests.setUp
    tearDown = fixtures.DaemonTests.tearDown
    submit = fixtures.DaemonTests.submit
    TIMEOUT_HOLD = 'Process cleanup unverified after stop; retain claims until reconciled'

    def stopped(self, status, hold, pids=(100, 101)):
        tid = self.submit('build')
        db.update(self.conn, tid, status='running', pid=pids[0], pid_started='root', log_path='run')
        rows = {pid: dict(pid=pid, parent=1 if i == 0 else pids[0], group=pids[0], identity=f'id{pid}', state='S')
                for i, pid in enumerate(pids)}
        rows[pids[0]]['identity'] = 'root'
        operations.inventory(self.conn, db.get(self.conn, tid), procinfo.ProcessSnapshot(rows), 1)
        db.update(self.conn, tid, status=status, finished_at=2, hold=hold, pid=None, session_id='s')
        return tid, rows

    def claim(self, tid, *paths):
        for path in paths:
            self.conn.execute('INSERT INTO claims(root_task, task_id, workspace, path, created_at) VALUES (?,?,?,?,?)',
                              (tid, tid, 'ws', f'/proj/{path}', 1))

    def active(self, tid):
        return sorted(r[0] for r in self.conn.execute(
            'SELECT path FROM claims WHERE root_task=? AND released_at IS NULL', (tid,)))

    def test_timeout_hold_lifts_with_its_processes_then_claims_and_leases_follow(self):
        from echo_daemon import approvals, execution
        tid, rows = self.stopped('timed_out', self.TIMEOUT_HOLD + '; Shared resources still leased; reconcile stopped processes: unity_batch')
        self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) VALUES (?,?,?,?,?)',
                          (tid, tid, 'host', 'unity_batch', 1))
        self.claim(tid, 'Tools/TerrainFix412', 'Assets/Terrain.cs')
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            execution.reconcile_held(self.conn, procinfo.ProcessSnapshot({101: rows[101]}), 10)   # a helper lives
        self.assertIn(self.TIMEOUT_HOLD, db.get(self.conn, tid)['hold'])
        approvals.reconcile_claims(self.conn)
        self.assertEqual(len(self.active(tid)), 2)        # hold keeps every claim
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            execution.reconcile_held(self.conn, procinfo.ProcessSnapshot({}), 20)
        self.assertIsNone(db.get(self.conn, tid)['hold'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM resource_leases WHERE released_at IS NULL').fetchone()[0], 0)
        approvals.reconcile_claims(self.conn)
        self.assertEqual(self.active(tid), [])
        released = self.conn.execute("SELECT detail FROM events WHERE kind='claims_released'").fetchone()
        self.assertEqual(json.loads(released[0])['by'], 'claim reconciliation')

    def test_security_holds_and_unknown_processes_are_never_lifted(self):
        from echo_daemon import execution
        tripwire = "'publish' files changed during this step without approval: added x"
        tid, rows = self.stopped('needs_decision', tripwire + '; ' + self.TIMEOUT_HOLD)
        def kill(pid, sig):
            raise PermissionError if pid == 101 else ProcessLookupError
        with patch.object(procinfo.os, 'kill', side_effect=kill):
            execution.reconcile_held(self.conn, procinfo.ProcessSnapshot({}), 10)
        self.assertEqual(db.get(self.conn, tid)['hold'], tripwire + '; ' + self.TIMEOUT_HOLD)
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            execution.reconcile_held(self.conn, procinfo.ProcessSnapshot({}), 20)
        self.assertEqual(db.get(self.conn, tid)['hold'], tripwire)   # only the cleanup flag lifts

    def test_stopped_workstream_keeps_only_claims_unfinished_work_needs(self):
        from echo_daemon import approvals
        # #346-like: needs_decision, no hold, no pending approval or integration -> released.
        a, _ = self.stopped('needs_decision', None)
        self.claim(a, 'Assets/Aqualyth', 'LabReports/Aqualyth')
        # Pending owner approval: the work resumes on these files -> kept.
        b, _ = self.stopped('needs_approval', None)
        self.claim(b, 'Tools/GameServer/social.py')
        self.conn.execute("INSERT INTO approvals(task_id,category,action,status,created_at,updated_at) "
                          "VALUES (?,?,?,?,?,?)", (b, 'server', 'install', 'pending', 1, 1))
        # Unresolved copy-back: exactly its files (and folders containing them) are kept.
        c, _ = self.stopped('failed', None)
        self.claim(c, 'Assets/Combat', 'Assets/Other.cs', 'LabReports/Run')
        self.conn.execute('INSERT INTO asset_integrations(task_id,root_task,manifest,state,created_at) VALUES (?,?,?,?,?)',
                          (c, c, json.dumps([{'path': 'Assets/Combat/Hit.cs', 'before': None}]), 'prepared', 1))
        # A queued follow-up means the workstream is not stopped -> kept.
        d, _ = self.stopped('needs_decision', None)
        self.claim(d, 'Assets/Queued.cs')
        db.create_followup(self.conn, db.get(self.conn, d), 'go on', source='voice-reply')
        approvals.reconcile_claims(self.conn)
        self.assertEqual(self.active(a), [])
        self.assertEqual(self.active(b), ['/proj/Tools/GameServer/social.py'])
        self.assertEqual(self.active(c), ['/proj/Assets/Combat'])
        self.assertEqual(self.active(d), ['/proj/Assets/Queued.cs'])


class ReconciliationEvidenceTests(unittest.TestCase):
    """Review #495 (Dec 10, 2026) of PR #113, R2 and R4."""
    setUp = fixtures.DaemonTests.setUp
    tearDown = fixtures.DaemonTests.tearDown
    submit = fixtures.DaemonTests.submit
    HOLD = 'Process cleanup unverified after stop; retain claims until reconciled'

    def row(self, tid, log, pid, identity, parent=1):
        self.conn.execute('INSERT INTO process_inventory VALUES (?,?,?,?,?,?,?,?,?)',
                          (tid, log, pid, identity, parent, pid, 1, 1, 'alive'))

    def reconcile(self, rows):
        from echo_daemon import execution
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            return dict(execution.reconcile_held(self.conn, procinfo.ProcessSnapshot(rows), 10))

    def test_r2_an_earlier_run_never_certifies_the_current_one(self):
        tid = self.submit('build')
        self.row(tid, 'run-1', 100, 'first root')                    # attempt 1, long gone
        db.update(self.conn, tid, status='timed_out', log_path='run-2', pid=200, pid_started='second root',
                  hold=self.HOLD)
        live = {200: dict(pid=200, parent=1, group=200, identity='second root', state='S')}
        observed = self.reconcile(live)[tid]                         # attempt 2 never observed, root alive
        self.assertEqual((observed['current'], observed['alive']), (0, 1))
        self.assertEqual(db.get(self.conn, tid)['hold'], self.HOLD)
        db.update(self.conn, tid, pid=None)                          # closed: no live root to see either
        self.assertIsNone(self.reconcile({})[tid]['registered_alive'])
        self.assertEqual(db.get(self.conn, tid)['hold'], self.HOLD)  # no current evidence: kept
        self.row(tid, 'run-2', 200, 'second root')
        self.row(tid, 'run-2', 201, 'second helper', parent=200)
        self.reconcile({201: dict(pid=201, parent=1, group=200, identity='second helper', state='S')})
        self.assertEqual(db.get(self.conn, tid)['hold'], self.HOLD)  # current helper alive: kept
        self.reconcile({})
        self.assertIsNone(db.get(self.conn, tid)['hold'])

    def test_r2_a_descendant_retained_from_an_earlier_run_still_holds(self):
        tid = self.submit('build')
        self.row(tid, 'run-1', 101, 'old helper', parent=100)
        self.row(tid, 'run-2', 200, 'second root')
        db.update(self.conn, tid, status='timed_out', log_path='run-2', hold=self.HOLD)
        self.reconcile({101: dict(pid=101, parent=1, group=100, identity='old helper', state='S')})
        self.assertEqual(db.get(self.conn, tid)['hold'], self.HOLD)
        self.reconcile({})
        self.assertIsNone(db.get(self.conn, tid)['hold'])

    def test_r4_hold_and_lease_change_together_or_not_at_all(self):
        import sqlite3
        tid = self.submit('build')
        self.row(tid, 'run', 100, 'root')
        lease_flag = 'Shared resources still leased; reconcile stopped processes: unity_batch'
        db.update(self.conn, tid, status='timed_out', log_path='run', hold=self.HOLD + '; ' + lease_flag)
        self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) VALUES (?,?,?,?,?)',
                          (tid, tid, 'host', 'unity_batch', 1))
        # Interruption after the hold update, at the lease release.
        self.conn.execute("CREATE TEMP TRIGGER interrupt BEFORE UPDATE ON resource_leases "
                          "BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            self.reconcile({})
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(db.get(self.conn, tid)['hold'], self.HOLD + '; ' + lease_flag)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM resource_leases WHERE released_at IS NULL').fetchone()[0], 1)
        self.assertFalse(self.conn.execute("SELECT 1 FROM events WHERE kind='hold_cleared'").fetchone())
        self.conn.execute('DROP TRIGGER interrupt')
        self.reconcile({})                                           # the next pass completes it
        self.assertIsNone(db.get(self.conn, tid)['hold'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM resource_leases WHERE released_at IS NULL').fetchone()[0], 0)

    def test_r4_state_is_revalidated_inside_the_transaction(self):
        tid = self.submit('build')
        self.row(tid, 'run', 100, 'root')
        db.update(self.conn, tid, status='timed_out', log_path='run', hold=self.HOLD)
        stale = db.get(self.conn, tid)
        db.update(self.conn, tid, hold=None)                         # owner released meanwhile
        self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) VALUES (?,?,?,?,?)',
                          (tid, tid, 'host', 'unity_batch', 1))      # and a new step leased it
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            self.assertIsNone(operations.reconcile_process_hold(self.conn, stale, procinfo.ProcessSnapshot({}), 10))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM resource_leases WHERE released_at IS NULL').fetchone()[0], 1)
        # Inside a caller's transaction it uses a savepoint and leaves the commit to the caller.
        db.update(self.conn, tid, hold=self.HOLD)
        self.conn.execute('BEGIN IMMEDIATE')
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            operations.reconcile_process_hold(self.conn, db.get(self.conn, tid), procinfo.ProcessSnapshot({}), 11)
        self.assertTrue(self.conn.in_transaction)
        self.conn.execute('ROLLBACK')
        self.assertEqual(db.get(self.conn, tid)['hold'], self.HOLD)
