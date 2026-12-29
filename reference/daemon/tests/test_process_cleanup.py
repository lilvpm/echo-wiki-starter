"""End-to-end child cleanup using temporary daemon state and scripted kernel observations."""
import json
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import approvals, coordination, db, execution, operations, procinfo


def row(pid, identity, parent=1, state='S'):
    return dict(pid=pid, parent=parent, group=100, identity=identity, state=state)


def sample(*rows, unknown=()):
    snapshot = procinfo.ProcessSnapshot({r['pid']: r for r in rows})
    snapshot.missing_state = lambda pid: 'unknown' if pid in unknown else 'gone'
    return snapshot


class ProcessCleanupTests(unittest.TestCase):
    setUp = fixtures.DaemonTests.setUp
    submit = fixtures.DaemonTests.submit

    def tearDown(self):
        self.conn.close()
        fixtures.DaemonTests.tearDown(self)

    def run_with_child(self, status='done'):
        self.cfg.raw['execution'] = dict(process_inventory=True)
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        self.tid = self.submit('validated work')
        log = self.tmp / 'run.jsonl'
        self.report = dict(status=status, summary='Validated', questions=['Separate question?'],
                           changed=['file'], verification='passed')
        text = '```echo-report\n' + json.dumps(self.report) + '\n```'
        log.write_text(json.dumps(dict(type='result', result=text, subtype='success')) + '\n')
        db.update(self.conn, self.tid, status='running', started_at=time.time()-5, attempts=1,
                  log_path=str(log), pid=100, pid_started='root')
        self.record_launch(log, [])
        self.conn.execute('INSERT INTO claims(root_task,task_id,workspace,path,created_at) VALUES (?,?,?,?,?)',
                          (self.tid, self.tid, 'ws', '/ws/file', 1))
        operations.inventory(self.conn, self.task(), sample(row(100, 'root'), row(101, 'helper', 100)), 1)

    def record_launch(self, log, unlocked):
        db.event(self.conn, self.tid, 'started', dict(attempt=1, unlocked=unlocked, log_path=str(log),
                 started_at=self.task()['started_at'], watch_sha256=approvals.write_watch(self.cfg, log, unlocked)))

    def task(self):
        return db.get(self.conn, self.tid)

    def claimed(self):
        return bool(self.conn.execute('SELECT 1 FROM claims WHERE released_at IS NULL').fetchone())

    def events(self, kind):
        return [json.loads(r['detail']) for r in db.events_for(self.conn, self.tid) if r['kind'] == kind]

    def finish(self, *samples, **kwargs):
        with patch.object(operations, 'process_snapshot', side_effect=samples) as observe, \
                patch.object(operations.time, 'sleep'), patch.object(operations.os, 'kill') as kill:
            self.d.finalize(self.task(), 0, **kwargs)
            kill.assert_not_called()
            return observe.call_count

    def reconcile(self, snapshot):
        execution.reconcile_held(self.conn, snapshot, time.time(), cfg=self.cfg)
        approvals.reconcile_claims(self.conn)

    def test_helper_exits_during_grace_without_a_safety_stop(self):
        self.run_with_child()
        count = self.finish(sample(row(101, 'helper')), sample())
        self.assertEqual(self.task()['status'], 'done')
        self.assertEqual(count, 2)
        self.assertEqual(json.loads(self.task()['result_json']), self.report)
        self.assertFalse(self.events('flagged'))
        self.assertFalse(self.claimed())

    def test_proven_exit_is_not_revoked_by_later_pid_invisibility(self):
        self.run_with_child()
        operations.inventory(self.conn, self.task(), sample(row(100, 'root')), 2)
        self.finish(sample(unknown={101}))
        self.assertEqual(self.task()['status'], 'done')
        self.assertFalse(self.claimed())

    def test_previous_attempt_helper_cannot_escape_the_final_check(self):
        self.run_with_child()
        self.conn.execute('INSERT INTO process_inventory VALUES (?,?,?,?,?,?,?,?,?)',
                          (self.tid, 'earlier', 102, 'old helper', 1, 102, 1, 2, 'alive'))
        live = sample(row(102, 'old helper'))
        self.finish(live, live, live)
        self.assertTrue(self.claimed())
        self.assertEqual(self.task()['hold'], operations.PROCESS_HOLD)

    def test_unknown_then_reused_pid_recovers_without_signalling_or_rerunning(self):
        self.run_with_child()
        self.assertEqual(self.finish(None, sample(unknown={101}), sample(row(101, 'different'))), 3)
        self.assertEqual(self.task()['status'], 'done')
        self.assertFalse(self.claimed())
        checks = self.events('process_cleanup_checked')[0]['checks']
        self.assertIsNone(checks[0])
        self.assertEqual((checks[1]['unknown'], checks[2]['reused']), (1, 1))
        self.assertEqual(len(self.events('exited')), 1)

    def test_invisible_or_reparented_child_retains_claims_until_verified_after_restart(self):
        self.run_with_child()
        self.assertEqual(self.finish(None, None, None), 3)
        self.assertEqual(self.task()['status'], 'blocked')
        self.assertEqual(self.task()['hold'], operations.PROCESS_HOLD)
        self.assertFalse(self.events('flagged'))
        self.assertTrue(self.claimed())
        self.conn.close()
        self.conn = db.connect(self.cfg.db_path)
        for unresolved in (sample(unknown={101}), sample(row(101, 'helper')), sample(row(101, '')),
                           sample(row(101, None)), {}, sample(row(101, 'helper', parent=1))):
            self.reconcile(unresolved)
            self.assertEqual(self.task()['hold'], operations.PROCESS_HOLD)
            self.assertTrue(self.claimed())
        self.reconcile(sample(row(101, 'helper', state='Z')))
        self.reconcile(sample())
        task = self.task()
        self.assertEqual((task['status'], task['result_status']), ('done', 'done'))
        self.assertIsNone(task['hold'])
        self.assertIsNone(task['error'])
        self.assertEqual(json.loads(task['result_json']), self.report)
        self.assertFalse(self.claimed())
        for kind in ('process_cleanup_completed', 'claims_released', 'hold_cleared', 'exited'):
            self.assertEqual(len(self.events(kind)), 1, kind)

    def test_a_real_decision_keeps_its_original_questions_after_cleanup(self):
        self.run_with_child('needs_decision')
        self.finish(None, None, None)
        self.assertTrue(self.claimed())
        self.reconcile(sample())
        self.assertFalse(self.claimed())
        self.assertEqual(self.task()['status'], 'needs_decision')
        self.assertEqual(json.loads(self.task()['result_json']), self.report)

    def test_never_restore_agent_blocked_report_as_success(self):
        self.run_with_child('blocked')
        self.finish(None, None, None)
        self.reconcile(sample())
        self.assertFalse(self.claimed())
        self.assertEqual(self.task()['status'], 'blocked')
        self.assertEqual(json.loads(self.task()['result_json']), self.report)

    def test_late_tripwire_cannot_be_erased_by_process_exit(self):
        self.run_with_child()
        watched = self.tmp / 'fixture.txt'
        self.cfg.raw['approvals'] = dict(categories=dict(publish=dict(watch=[str(watched)])))
        self.record_launch(self.tmp / 'run.jsonl', [])
        self.finish(None, None, None)
        watched.write_text('changed after exit')
        self.reconcile(sample())
        self.reconcile(sample())
        self.assertTrue(self.claimed())
        self.assertIn('without approval', self.task()['hold'])
        self.assertEqual(self.task()['status'], 'needs_decision')
        self.assertEqual(len(self.events('unapproved_change')), 1)

    def test_independent_model_flag_survives_and_does_not_restore_done(self):
        self.run_with_child()
        with patch.object(self.d, 'model_mismatch', return_value=['Model mismatch']):
            self.finish(None, None, None)
        self.reconcile(sample())
        self.assertTrue(self.claimed())
        self.assertEqual(self.task()['hold'], 'Model mismatch')
        self.assertEqual(self.task()['status'], 'needs_decision')
        self.assertFalse(self.events('process_cleanup_completed'))

    def test_publishing_step_cannot_claim_success_after_skipped_publication(self):
        self.run_with_child()
        self.cfg.raw['profiles']['read_only']['daemon_publishes'] = True
        with patch.object(self.d, 'publish') as publish:
            self.finish(None, None, None)
            self.assertTrue(self.claimed())
            self.reconcile(sample())
            publish.assert_not_called()
        self.assertEqual(self.task()['status'], 'needs_decision')
        self.assertFalse(self.events('process_cleanup_completed'))

    def test_superseded_monitor_sample_cannot_register_after_final_check(self):
        self.run_with_child()
        stale = self.task()
        self.finish(sample())
        operations.inventory(self.conn, stale, sample(row(100, 'root'), row(102, 'late', 100)), 9)
        self.assertFalse(self.conn.execute("SELECT 1 FROM process_inventory WHERE state='alive'").fetchone())

    def test_new_run_cannot_be_released_by_old_snapshot(self):
        self.run_with_child()
        self.finish(None, None, None)
        previous = self.task()
        db.update(self.conn, self.tid, status='running', log_path='next')
        operations.reconcile_process_hold(self.conn, previous, sample(), 10, cfg=self.cfg)
        self.assertEqual(self.task()['hold'], operations.PROCESS_HOLD)
        self.assertTrue(self.claimed())

    def test_atomic_result_update_retries_after_interruption(self):
        self.run_with_child()
        self.finish(None, None, None)
        self.conn.execute("CREATE TEMP TRIGGER fail_completion BEFORE UPDATE OF status ON tasks "
                          "WHEN NEW.status='done' BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            self.reconcile(sample())
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.task()['status'], 'blocked')
        self.assertEqual(self.task()['hold'], operations.PROCESS_HOLD)
        self.assertTrue(self.claimed())
        self.assertFalse(self.events('hold_cleared'))
        self.conn.execute('DROP TRIGGER fail_completion')
        self.reconcile(sample())
        self.assertEqual(self.task()['status'], 'done')
        self.assertFalse(self.claimed())

    def test_missing_watch_evidence_never_certifies_delayed_success(self):
        self.run_with_child()
        self.finish(None, None, None)
        (self.tmp / 'run.watch.json').write_text('incomplete')
        self.reconcile(sample())
        self.assertEqual(self.task()['status'], 'needs_decision')
        self.assertIn('watched files', self.task()['hold'])
        self.assertTrue(self.claimed())

    def test_started_event_failure_rolls_back_running_row(self):
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        tid = self.submit('extension')
        db.update(self.conn, tid, phase='extension', log_path='previous.jsonl', started_at=1)
        db.event(self.conn, tid, 'started', dict(attempt=1, unlocked=['server']))
        self.conn.execute("CREATE TEMP TRIGGER fail_start BEFORE INSERT ON events "
                          "WHEN NEW.kind='started' BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
        with patch('echo_daemon.runner.subprocess.Popen') as spawn, \
                patch('echo_daemon.runner.pid_started', return_value='fixture'), \
                patch('echo_daemon.runner.adapters.cli_version', return_value='test'), \
                patch.object(approvals, 'login_path', return_value=''):
            spawn.return_value.pid = 101
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'interrupted'):
                self.d.launch(db.get(self.conn, tid), self.cfg.workspace('ws'))
            spawn.return_value.terminate.assert_called_once()
        task = db.get(self.conn, tid)
        self.assertEqual((task['status'], task['log_path'], task['started_at']), ('queued', 'previous.jsonl', 1))

    def crash_launch(self, *, approved=False, live=False, after=False):
        """Hard-exit a separate daemon process around the actual launch transaction."""
        marker = self.tmp / 'watched'
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        self.cfg.raw['approvals'] = dict(categories=dict(server=dict(watch=[str(marker)])))
        self.cfg.raw['steering'] = dict(enabled=True, live_claude=live)
        self.tid = self.submit(f'TOUCH[{marker}]', max_attempts=1)
        if approved:
            now = time.time()
            aid = self.conn.execute(
                "INSERT INTO approvals(task_id,step_task,category,action,status,created_at,updated_at) "
                "VALUES (?,?,'server','fixture','approved',?,?)",
                (self.tid, self.tid, now, now)).lastrowid
            db.update(self.conn, self.tid, approval_id=aid)
        self.conn.execute("INSERT INTO claims(root_task,task_id,workspace,path,created_at) VALUES (?,?,?,?,?)",
                          (self.tid, self.tid, 'ws', '/ws/file', 1))
        script = """
import json, os, sys, time
from pathlib import Path
from echo_daemon import db, operations
from echo_daemon.config import Config
from echo_daemon.runner import Daemon
raw, path, tid, after = json.load(sys.stdin)
daemon = Daemon(Config(raw, Path(path)))
operations.begin(daemon.conn, tid, 'launch')
original = db.event
def interrupt(conn, task_id, kind, detail=None):
    if kind == 'started' and not after:
        time.sleep(0.3)  # the fake provider would already have modified the file
        os._exit(71)
    return original(conn, task_id, kind, detail)
db.event = interrupt
daemon.launch(db.get(daemon.conn, tid), daemon.cfg.workspace('ws'))
daemon.running[tid].proc.wait(timeout=5)
os._exit(72)
"""
        result = subprocess.run([sys.executable, '-B', '-c', script], cwd=fixtures.DAEMON,
                                input=json.dumps([self.cfg.raw, str(self.cfg.path), self.tid, after]),
                                text=True, timeout=12)
        self.assertEqual(result.returncode, 72 if after else 71)
        self.assertEqual(self.task()['attempts'], int(after))
        self.assertEqual(marker.exists(), after)
        if approved:
            self.assertEqual(approvals.get(self.conn, aid)['status'], 'in_use' if after else 'approved')
        self.d.recover()
        task = fixtures.DaemonTests.run_until(self, self.tid)
        self.assertEqual(marker.read_text(), 'x')
        self.assertEqual(task['attempts'], 1)
        self.assertEqual(len(self.events('started')), 1)
        if approved:
            self.assertEqual(task['status'], 'done')
            self.assertEqual(approvals.get(self.conn, aid)['status'], 'used')
            self.assertFalse(self.claimed())
        else:
            self.assertEqual(task['status'], 'needs_decision')
            self.assertIn('without approval', task['hold'])
            self.assertTrue(self.claimed())

    def test_crash_before_registration_preserves_locked_check(self):
        self.crash_launch()

    def test_crash_before_registration_executes_approved_action_once(self):
        self.crash_launch(approved=True)

    def test_crash_before_live_registration(self):
        self.crash_launch(live=True)

    def test_crash_after_committed_approved_action(self):
        self.crash_launch(approved=True, after=True)

    def test_crash_after_committed_locked_action(self):
        self.crash_launch(after=True)

    def approved_retry(self, failure, attempts=2, *, steer=True):
        from echo_daemon import steering
        marker = self.tmp / 'instruction-applied'
        instruction = f'TOUCH[{marker}]'
        action = 'fixture only' if steer else instruction
        self.cfg.raw['daemon']['extra_path'] = [str(self.tmp)]
        command = self.tmp / 'fixture-action'
        command.write_text(f"#!{sys.executable}\nimport sys\nopen(sys.argv[1], 'a').write('x')\n")
        command.chmod(0o755)
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        self.cfg.raw['approvals'] = dict(categories=dict(server=dict(watch=[str(marker)], programs=['fixture-action'])))
        parent = self.submit('request approval', max_attempts=attempts)
        db.update(self.conn, parent, status='needs_approval', session_id='prior-session')
        aid = approvals.request(self.cfg, self.conn, db.get(self.conn, parent),
                                {'approval': {'category': 'server', 'action': action}})
        self.tid = approvals.decide(self.cfg, self.conn, aid, True, source='fixture')
        self.assertEqual(self.task()['resume_session'], 'prior-session')
        if steer:
            rid = steering.steer(self.cfg, self.conn, self.tid, instruction, source='cli-steer')['steering']
        self.conn.execute("INSERT INTO claims(root_task,task_id,workspace,path,created_at) VALUES (?,?,?,?,?)",
                          (parent, self.tid, 'ws', '/ws/file', 1))
        if failure in ('partial', 'restart', 'silent'):
            # Execute the approved instruction, then lose the provider before its final response.
            script = self.tmp / 'partial'
            script.write_text(f"#!{sys.executable}\n" + """
import sys
prompt = sys.stdin.read()
if 'TOUCH[' in prompt:
    import subprocess
    subprocess.run(['fixture-action', prompt.split('TOUCH[', 1)[1].split(']', 1)[0]], check=True)
""" + ('' if failure == 'silent' else """
print('{"type":"system","subtype":"init","session_id":"prior-session"}')
print('{"type":"user","message":{"content":[{"type":"tool_result","content":"ok","is_error":false}]}}')
"""))
            script.chmod(0o755)
            self.cfg.raw['agents']['fake']['command'] = str(script)
            self.d.launch(self.task(), self.cfg.workspace('ws'))
            if failure == 'restart':
                self.d.running.pop(self.tid).proc.wait(timeout=5)
                self.d.recover()
            task = fixtures.DaemonTests.run_until(self, self.tid)
            self.assertEqual((task['attempts'], marker.read_text()), (1, 'x'))
            self.assertEqual(task['status'], 'needs_decision')
            self.assertIn('may already have run', task['hold'])
            self.assertTrue(self.claimed())
            self.assertEqual(self.events('started')[0]['unlocked'], ['server'])
            if steer:
                self.assertEqual(steering.describe(self.conn, self.tid)[0]['state'], 'uncertain')
            return
        def receipt():
            if not steer:
                self.assertEqual(steering.describe(self.conn, self.tid), [])
                return None
            return self.conn.execute('SELECT state FROM steering WHERE id=?', (rid,)).fetchone()[0]
        script = """
import json, os, sys
from pathlib import Path
from echo_daemon import db
from echo_daemon.config import Config
from echo_daemon.runner import Daemon
raw, path, tid, failure = json.load(sys.stdin)
if failure == 'exec':
    raw['agents']['fake']['command'] = str(Path(path).parent / 'absent-provider')
daemon = Daemon(Config(raw, Path(path)))
write = os.write
def interrupt(fd, data):
    if data == b'1' and failure == 'release':
        assert not daemon.conn.in_transaction and db.get(daemon.conn, tid)['status'] == 'running'
        os._exit(73)
    return write(fd, data)
os.write = interrupt
daemon.launch(db.get(daemon.conn, tid), daemon.cfg.workspace('ws'))
daemon.running[tid].proc.wait(timeout=5)
"""
        result = subprocess.run([sys.executable, '-B', '-c', script], cwd=fixtures.DAEMON,
                                input=json.dumps([self.cfg.raw, str(self.cfg.path), self.tid, failure]),
                                text=True, timeout=12)
        self.assertEqual(result.returncode, 73 if failure == 'release' else 0)
        self.assertEqual(receipt(), 'pending' if steer else None)
        self.assertEqual(marker.exists(), failure == 'success')
        self.d.recover()
        task = fixtures.DaemonTests.run_until(self, self.tid)
        if failure != 'success' and attempts == 1:
            self.assertEqual((task['status'], receipt()), ('failed', 'uncertain'))
            self.assertFalse(marker.exists())
            self.assertIn('unconfirmed', task['result_summary'])
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
        else:
            self.assertEqual((task['status'], receipt()), ('done', 'delivered' if steer else None))
            self.assertEqual(marker.read_text(), 'x')
            self.assertEqual(task['attempts'], 1 if failure == 'success' else 2)
            self.assertEqual(self.events('started')[-1]['unlocked'], ['server'])
            self.assertEqual(steering.for_launch(self.conn, task), ([], ''))

    def test_unsteered_guarded_action_not_replayed(self):
        self.approved_retry('partial', steer=False)

    def test_unsteered_guarded_action_not_replayed_after_restart(self):
        self.approved_retry('restart', steer=False)

    def test_unsteered_pre_exec_retry(self):
        self.approved_retry('exec', steer=False)

    def test_unsteered_approved_success(self):
        self.approved_retry('success', steer=False)

    def test_unbudgeted_quota_does_not_reissue_approved_prompt(self):
        self.approved_quota()

    def test_disappearing_log_after_native_quota_cannot_renew_approval(self):
        self.lose_quota_log(False)

    def test_recovered_quota_does_not_repeat_action_after_log_loss(self):
        self.lose_quota_log(True)

    def lose_quota_log(self, restart):
        from pathlib import Path
        read = execution.routing.task_quota
        def disappear(task, cfg):
            quota = read(task, cfg)
            if quota and quota.get('rejected'):
                Path(task['log_path']).unlink()
            return quota
        with patch.object(execution.routing, 'task_quota', side_effect=disappear):
            self.approved_quota(restart)

    def approved_quota(self, restart=False):
        from pathlib import Path
        self.cfg.raw['execution'] = dict(quota_admission=True)
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        marker = self.tmp / 'do-once'
        script = self.tmp / 'quota-provider'
        script.write_text(fixtures.FAKE.read_text().replace(
            "if 'NATIVEQUOTAONCE' in prompt and not resumed:",
            f"if 'NATIVEQUOTAONCE single action' in prompt: open({str(marker)!r}, 'a').write('x')\n"
            "if 'NATIVEQUOTAONCE' in prompt and not resumed:"))
        script.chmod(0o755)
        self.cfg.raw['agents']['fake']['command'] = str(script)
        self.cfg.raw['approvals'] = dict(categories=dict(server=dict(watch=[str(marker)])))
        parent = self.submit('request approval')
        db.update(self.conn, parent, status='needs_approval')
        aid = approvals.request(self.cfg, self.conn, db.get(self.conn, parent),
                                {'approval': {'category': 'server', 'action': 'NATIVEQUOTAONCE single action'}})
        self.tid = approvals.decide(self.cfg, self.conn, aid, True, source='fixture')
        if restart:
            self.d.launch(self.task(), self.cfg.workspace('ws'))
            self.d.running.pop(self.tid).proc.wait(timeout=5)
            self.d.recover()
        waiting = fixtures.DaemonTests.run_until(self, self.tid, statuses={'waiting_quota','needs_decision'}, limit=6)
        self.assertEqual(waiting['status'], 'waiting_quota', waiting['hold'])
        self.conn.execute('UPDATE reviewer_quota SET blocked_until=?', (time.time()-1,))
        done = fixtures.DaemonTests.run_until(self, self.tid, limit=6)
        self.assertEqual(done['status'], 'done', done['hold'])
        self.assertEqual(marker.read_text(), 'x')
        self.assertEqual([e['unlocked'] for e in self.events('started')], [['server'], []])
        prompt = Path(done['log_path']).with_suffix('.prompt.md').read_text()
        self.assertFalse('NATIVEQUOTAONCE single action' in prompt, 'original action repeated after quota')
        self.assertIn('All actions are locked again', prompt)

    def test_disabled_budget_extension_drops_prompt_only_approval(self):
        from pathlib import Path
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        self.cfg.raw['approvals'] = dict(categories=dict(messages=dict(summary='fixture')))
        marker = self.tmp / 'prompt-only'
        parent = self.submit('request approval')
        db.update(self.conn, parent, status='needs_approval')
        aid = approvals.request(self.cfg, self.conn, db.get(self.conn, parent),
                                {'approval': {'category': 'messages', 'action': f'TOUCH[{marker}]'}})
        self.tid = approvals.decide(self.cfg, self.conn, aid, True, source='fixture')
        marker.write_text('x')  # initial action completed before scheduling an extension
        approvals.mark(self.conn, self.task(), 'used')
        db.update(self.conn, self.tid, phase='extension', extensions=1, continuation='prior budget note',
                  resume_session='prior-session', attempts=1)
        done = fixtures.DaemonTests.run_until(self, self.tid, limit=6)
        self.assertEqual(done['status'], 'done')
        self.assertEqual(marker.read_text(), 'x')
        self.assertEqual(self.events('started')[-1]['unlocked'], [])
        self.assertIn('All actions are locked again', Path(done['log_path']).with_suffix('.prompt.md').read_text())

    def test_locked_native_recovery_with_launch_clarification(self):
        import os
        from echo_daemon import budget, steering
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        self.cfg.raw['budgets'] = json.loads(json.dumps(fixtures.BUDGETS))
        self.cfg.raw['execution'] = dict(quota_admission=True)
        for objective in ('BUDGETSCENARIO', 'NATIVEQUOTAONCE'):
            self.tid = self.submit(objective, **budget.resolve(self.cfg, 'read_only', 'small'))
            steering.steer(self.cfg, self.conn, self.tid, 'one instruction', source='cli-steer')
            with patch.dict(os.environ, FAKE_MEMO=str(self.tmp / objective)):
                if objective == 'NATIVEQUOTAONCE':
                    waiting = fixtures.DaemonTests.run_until(self, self.tid, statuses={'waiting_quota'}, limit=6)
                    self.assertEqual(waiting['phase'], 'extension')
                    self.conn.execute('UPDATE reviewer_quota SET blocked_until=?', (time.time()-1,))
                task = fixtures.DaemonTests.run_until(self, self.tid, limit=6)
            self.assertEqual(task['status'], 'done', task['hold'])
            self.assertEqual(steering.describe(self.conn, self.tid)[0]['state'], 'delivered')
            self.assertEqual([e['unlocked'] for e in self.events('started')], [[], []])
            from pathlib import Path
            self.assertNotIn('one instruction', Path(task['log_path']).with_suffix('.prompt.md').read_text())

    def test_applied_instruction_not_replayed_after_tool_result(self):
        self.approved_retry('partial')

    def test_applied_instruction_not_replayed_after_restart(self):
        self.approved_retry('restart')

    def test_silent_execution_is_not_an_abort_receipt(self):
        self.approved_retry('silent')

    def test_approved_resume_keeps_instruction_after_commit_before_release(self):
        self.approved_retry('release')

    def test_approved_resume_keeps_instruction_after_failed_exec(self):
        self.approved_retry('exec')

    def test_failed_start_without_retry_never_claims_delivery(self):
        self.approved_retry('release', attempts=1)

    def test_confirmed_gated_prompt_is_not_sent_again_on_resume(self):
        self.approved_retry('success')

    def check_substitution(self, deferred, mode):
        protected = self.tmp / 'art'
        self.cfg.raw['approvals'] = dict(categories=dict(art=dict(watch=[str(protected)], watch_mode='deletions')))
        self.run_with_child()
        old = self.tmp / 'run.jsonl'
        self.record_launch(old, ['art'] if mode == 'approved' else [])
        protected.write_text('original')
        log = self.tmp / 'run-ext1.jsonl'
        log.write_bytes(old.read_bytes())
        db.update(self.conn, self.tid, phase='extension', started_at=time.time(), log_path=str(log))
        self.record_launch(log, [])
        operations.inventory(self.conn, self.task(), sample(row(100, 'root'), row(101, 'helper', 100)), 2)
        if deferred:
            self.finish(None, None, None)
            self.assertTrue(operations.pending_success(self.task()))
        watch = log.with_suffix('.watch.json')
        if mode == 'omitted':
            state = json.loads(watch.read_bytes())
            del state['files']['art'][str(protected)]
            watch.write_text(json.dumps(state))
        else:
            watch.write_bytes(old.with_suffix('.watch.json').read_bytes())
            if mode == 'approved':
                # Simulate a legacy interruption between running and started.
                self.conn.execute("DELETE FROM events WHERE id=(SELECT max(id) FROM events "
                                  "WHERE task_id=? AND kind='started')", (self.tid,))
        protected.unlink()
        self.assertEqual(approvals.rebaseline(self.cfg, self.conn, {'art': {str(protected): [1, 1]}},
                                             {'art': {}}, [protected]), [])
        if deferred:
            self.reconcile(sample())
        else:
            self.finish(sample(), interrupted=True)
        self.assertEqual(self.task()['status'], 'needs_decision')
        self.assertIn('watched files', self.task()['hold'])
        self.assertTrue(self.claimed())

    def test_interrupted_extension_cannot_inherit_approval(self):
        self.check_substitution(False, 'approved')

    def test_deferred_extension_cannot_inherit_approval(self):
        self.check_substitution(True, 'approved')

    def test_same_unlock_replay(self):
        self.check_substitution(False, 'replay')

    def test_deferred_same_unlock_replay(self):
        self.check_substitution(True, 'replay')

    def test_omitted_deletion(self):
        self.check_substitution(False, 'omitted')

    def test_deferred_omitted_deletion(self):
        self.check_substitution(True, 'omitted')

    def test_forced_stop_skips_grace_and_cannot_recover_as_success(self):
        self.run_with_child()
        self.assertEqual(self.finish(None, forced='cancelled'), 1)
        self.assertTrue(self.claimed())
        self.reconcile(sample())
        self.assertEqual(self.task()['status'], 'cancelled')
        self.assertFalse(self.events('process_cleanup_completed'))

    def test_equal_start_after_whitespace_normalization_is_live_not_reuse(self):
        self.run_with_child()
        self.conn.execute("UPDATE process_inventory SET identity='Dec  7' WHERE pid=101")
        live = sample(row(101, 'Dec 7'))
        self.finish(live, live, live)
        self.assertTrue(self.claimed())
        self.assertEqual(self.events('process_cleanup_checked')[0]['checks'][-1]['alive'], 1)

    def test_monitor_announces_verified_result_once_after_automatic_release(self):
        self.run_with_child()
        stop = threading.Event()
        with patch('echo_daemon.runner.notify') as notify:
            self.finish(None, None, None)
            notify.assert_not_called()
            notify.side_effect = lambda *args: stop.set()
            with patch.object(operations, 'process_snapshot', return_value=sample()), \
                    patch.object(execution, 'HELD_PROCESS_INTERVAL', 0):
                thread = threading.Thread(target=execution.monitor, args=(self.cfg, stop))
                thread.start()
                try:
                    self.assertTrue(stop.wait(5))
                finally:
                    stop.set()
                    thread.join(5)
            notify.assert_called_once_with(self.cfg, f'Echo task #{self.tid}: done', 'Validated')
        self.assertFalse(self.claimed())
        self.assertEqual(self.events('execution_audit')[-1]['status'], 'done')

    def test_research_dependent_waits_for_verification_instead_of_failing(self):
        self.run_with_child()
        edit = self.submit('work depending on research')
        self.conn.execute('INSERT INTO research_links(edit_task, research_task) VALUES (?,?)', (edit, self.tid))
        self.finish(None, None, None)
        self.assertEqual(coordination.launch_gate(self.conn, db.get(self.conn, edit)), 'wait')
        self.reconcile(sample())
        self.assertIsNone(coordination.launch_gate(self.conn, db.get(self.conn, edit)))

    def test_no_automatic_success_from_older_run_evidence_alone(self):
        self.run_with_child()
        self.conn.execute("UPDATE process_inventory SET log_path='prior'")
        self.finish(sample())
        self.reconcile(sample())
        self.assertEqual(self.task()['status'], 'needs_decision')
        self.assertTrue(self.claimed())
        self.assertEqual(self.task()['hold'], operations.PROCESS_HOLD)
