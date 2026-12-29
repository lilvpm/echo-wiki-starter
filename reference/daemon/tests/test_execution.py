"""Execution regression fixtures; every database, repository and agent is disposable."""
import json
import threading
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import adapters, budget, db, execution, validation
from echo_daemon.runner import Daemon


class ExecutionTests(unittest.TestCase):
    setUp = fixtures.DaemonTests.setUp
    tearDown = fixtures.DaemonTests.tearDown
    submit = fixtures.DaemonTests.submit

    def enable(self):
        self.cfg.raw['execution'] = dict(quota_admission=True, progress_reports=True,
                                         progress_seconds=1800, deterministic_recovery=True)

    def block(self, until=200):
        self.conn.execute('INSERT INTO reviewer_quota(agent,blocked_until,evidence_task,detail,observed_at,probe_task) VALUES (?,?,?,?,?,NULL)',
                          ('fake', until, 184, 'native rejection', 100))

    def test_twenty_deferred_tasks_restart_one_probe_and_cancel(self):
        self.enable(); self.block()
        ids = [self.submit('normal') for _ in range(20)]
        for tid in ids:
            self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, tid), now=150))
        other = db.connect(self.cfg.db_path)
        try:
            self.assertTrue(execution.admission(self.cfg, other, db.get(other, ids[0]), reserve=True, now=201))
            for tid in ids[1:]:
                self.assertFalse(execution.admission(self.cfg, other, db.get(other, tid), reserve=True, now=201))
            db.request_cancel(other, ids[1])
            self.assertFalse(execution.admission(self.cfg, other, db.get(other, ids[1]), now=999))
            self.assertEqual(db.get(other, ids[1])['status'], 'cancel_requested')
            self.assertEqual(db.get(other, ids[2])['active_seconds'], 0)
        finally:
            other.close()

    def test_aliases_share_quota_and_other_provider_proceeds(self):
        self.enable(); self.block()
        self.cfg.raw['agents']['alias'] = dict(self.cfg.raw['agents']['fake'])
        self.cfg.raw['agents']['other'] = dict(self.cfg.raw['agents']['fake'], kind='codex')
        alias = self.submit('normal', agent='alias')
        other = self.submit('normal', agent='other')
        self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, alias), now=150))
        self.assertTrue(execution.admission(self.cfg, self.conn, db.get(self.conn, other), now=150))

    def test_configured_quota_scopes_and_review_probe_share_admission(self):
        from echo_daemon import reviewer_routing as routing
        self.enable(); self.block()
        self.cfg.raw['agents']['alias'] = dict(self.cfg.raw['agents']['fake'])
        self.cfg.raw['agents']['separate'] = dict(self.cfg.raw['agents']['fake'], quota_scope='separate')
        self.assertFalse(routing.availability(self.conn, 'alias', 150, self.cfg)[0])
        self.assertTrue(routing.availability(self.conn, 'separate', 150, self.cfg)[0])
        probe = self.submit('reset probe', agent='alias')
        self.assertTrue(execution.admission(self.cfg, self.conn, db.get(self.conn, probe), reserve=True, now=201))
        self.assertFalse(routing.availability(self.conn, 'fake', 202, self.cfg)[0])
        self.assertTrue(routing.availability(self.conn, 'separate', 202, self.cfg)[0])

    def test_probe_acceptance_releases_aliases_and_preserves_new_rejection(self):
        from echo_daemon import reviewer_routing as routing
        self.enable(); self.block()
        self.cfg.raw['agents']['alias'] = dict(self.cfg.raw['agents']['fake'])
        probe = self.submit('long probe'); other = self.submit('independent', agent='alias')
        self.assertTrue(execution.admission(self.cfg, self.conn, db.get(self.conn, probe), reserve=True, now=201))
        db.update(self.conn, probe, status='running', log_path='native-log')
        task = db.get(self.conn, probe)
        self.assertFalse(routing.availability(self.conn, 'alias', 202, self.cfg)[0])
        execution.live_quota(self.cfg, self.conn, task, {}, 203, accepted=True)
        self.assertTrue(routing.availability(self.conn, 'alias', 204, self.cfg)[0])
        self.assertTrue(execution.admission(self.cfg, self.conn, db.get(self.conn, other), now=204))
        execution.observe_quota(self.cfg, self.conn, task, {'until':500,'detail':'new rejection'}, 205)
        execution.live_quota(self.cfg, self.conn, task, {'window':{'status':'allowed'}}, 206, accepted=True)
        self.assertFalse(routing.availability(self.conn, 'alias', 207, self.cfg)[0])
        self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, other), now=207))

    def test_probe_allowed_window_and_terminal_non_success_release(self):
        self.enable()
        for status in ('done', 'needs_decision', 'blocked', 'failed', 'cancelled'):
            with self.subTest(status=status):
                self.conn.execute('DELETE FROM reviewer_quota'); self.block()
                tid = self.submit('probe')
                execution.admission(self.cfg, self.conn, db.get(self.conn, tid), reserve=True, now=201)
                path = self.tmp / (status + '.jsonl'); path.write_text('')
                db.update(self.conn, tid, status='running', log_path=str(path))
                execution.finished(self.cfg, self.conn, db.get(self.conn, tid), {'status':status},
                                   safe=False, forced=status == 'cancelled')
                self.assertFalse(self.conn.execute('SELECT 1 FROM reviewer_quota').fetchone())
        self.block()
        tid = self.submit('probe with window')
        execution.admission(self.cfg, self.conn, db.get(self.conn, tid), reserve=True, now=201)
        db.update(self.conn, tid, status='running', log_path='native-window')
        execution.live_quota(self.cfg, self.conn, db.get(self.conn, tid), {'five_hour':{'status':'allowed'}}, 202)
        self.assertFalse(self.conn.execute('SELECT 1 FROM reviewer_quota').fetchone())

    def test_unresponsive_probe_lease_expires_for_tasks_and_reviews_after_restart(self):
        from echo_daemon import reviewer_routing as routing
        self.enable(); self.block()
        first = self.submit('silent probe'); second = self.submit('next probe')
        execution.admission(self.cfg, self.conn, db.get(self.conn, first), reserve=True, now=201)
        db.update(self.conn, first, status='running')
        reopened = db.connect(self.cfg.db_path)
        try:
            self.assertFalse(routing.availability(reopened, 'fake', 260, self.cfg)[0])
            self.assertTrue(routing.availability(reopened, 'fake', 261, self.cfg)[0])
            self.assertTrue(execution.admission(self.cfg, reopened, db.get(reopened, second), reserve=True, now=261))
            self.assertEqual(reopened.execute('SELECT probe_task FROM reviewer_quota').fetchone()[0], second)
            self.assertFalse(routing.availability(reopened, 'fake', 262, self.cfg)[0])
        finally:
            reopened.close()

    def test_live_codex_rollout_windows_and_command_dedup(self):
        from echo_daemon import reviewer_routing as routing
        self.enable()
        self.cfg.raw['agents']['cx'] = dict(self.cfg.raw['agents']['fake'], kind='codex',
                                          sessions_dir=str(self.tmp/'sessions'))
        first = self.submit('ongoing', agent='cx'); second = self.submit('queued', agent='cx')
        db.update(self.conn, first, log_path='outer-native', status='running')
        task = db.get(self.conn, first)
        folder = self.tmp/'sessions'/'2026'/'12'/'02'; folder.mkdir(parents=True)
        path = folder/'rollout-test-session-1.jsonl'
        path.write_text(json.dumps({'type':'event_msg', 'payload':{'type':'token_count','rate_limits':{
            'limit_id':'codex','primary':{'used_percent':100,'resets_at':200},
            'secondary':{'used_percent':25,'resets_at':500}}}})+'\n')
        self.assertEqual(routing.rollout_paths(task, self.cfg, 'session-1'), [path])
        self.assertEqual(routing.rollout_paths(task, self.cfg, '../session-1'), [])
        tracker = budget.Tracker.from_log(path, 'codex')
        execution.live_quota(self.cfg, self.conn, task, tracker.quota_windows, 150)
        self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, second), now=151))
        for _ in range(2):
            tracker.feed({'type':'item.started','item':{'id':'cmd','type':'command_execution','command':'read'}})
            tracker.feed({'type':'item.completed','item':{'id':'cmd','type':'command_execution','exit_code':1}})
        self.assertEqual((tracker.tool_calls, tracker.errors), (1, 1))
        self.assertFalse(tracker.pending_calls)

    def test_native_delegation_disabled_on_codex_resume(self):
        self.cfg.raw['execution'] = {'disable_children': True}
        self.cfg.raw['agents']['cx'] = dict(self.cfg.raw['agents']['fake'], kind='codex')
        for session in (None, 'old'):
            with self.subTest(resume_session=session):
                tid = self.submit('normal', agent='cx', resume_session=session)
                with patch.object(adapters, 'cli_version', return_value='codex-cli 0.171.0'):
                    command = adapters.for_agent(self.cfg, 'cx').build(db.get(self.conn, tid), self.cfg.workspace('ws'))
                for setting in ('features.multi_agent_v2=false', 'agents.enabled=false'):
                    self.assertIn(setting, command)
                    if session:
                        self.assertLess(command.index(setting), command.index('resume'))
        self.cfg.raw['execution']['disable_children'] = False
        self.assertTrue(any('child admission' in item for item in self.cfg.check()))

    def test_codex_observed_command_limit_survives_retry_and_counts_no_response_turns(self):
        from echo_daemon.runner import Running, OPERATION_STOP
        self.cfg.raw['agents']['cx'] = dict(self.cfg.raw['agents']['fake'], kind='codex')
        self.cfg.raw['execution'] = {'max_codex_commands_per_task': 3}
        tid = self.submit('commands', agent='cx')
        db.update(self.conn, tid, operations_used=2, log_path='new-run')
        task = db.get(self.conn, tid)
        running = Running(tid, 123, None, 100, self.tmp/'log', None)
        with patch.object(self.d, 'kill') as stop:
            self.assertTrue(self.d.command_limit(running, task, {'tool_calls':1}))
            stop.assert_called_once_with(running, OPERATION_STOP)
        db.update(self.conn, tid, operations_used=3)
        with patch('echo_daemon.runner.adapters.for_agent', side_effect=AssertionError('no model retry')):
            self.d.launch(db.get(self.conn, tid), self.cfg.workspace('ws'))
        self.assertEqual(db.get(self.conn, tid)['status'], 'failed')
        self.assertEqual(db.get(self.conn, tid)['turns_used'], 0)

    def test_resource_stop_cannot_publish_an_earlier_done_report(self):
        from echo_daemon.runner import OPERATION_STOP
        self.enable()
        self.cfg.raw['profiles']['read_only']['daemon_publishes'] = True
        tid = self.submit('interrupted completion')
        path = self.tmp/'resource-stop.jsonl'
        path.write_text(json.dumps({'type':'result', 'subtype':'success', 'result':
            '```echo-report\n'+json.dumps({'status':'done','summary':'earlier report'})+'\n```'})+'\n')
        db.update(self.conn, tid, status='running', log_path=str(path), started_at=time.time())
        with patch.object(self.d, 'publish') as publish:
            self.d.finalize(db.get(self.conn, tid), 0, stopped=OPERATION_STOP)
            publish.assert_not_called()
        self.assertEqual(db.get(self.conn, tid)['status'], 'failed')

    def test_native_rejection_preserves_budget_and_no_approval_unlock(self):
        self.enable()
        tid = self.submit('normal')
        path = self.tmp / 'rejected.jsonl'
        path.write_text(json.dumps({'type':'rate_limit_event','rate_limit_info':
                                   {'status':'rejected','resetsAt':time.time()+600}}))
        db.update(self.conn, tid, status='running', log_path=str(path), active_seconds=5,
                  turns_used=1, session_id='parent', approval_id=5)
        self.assertTrue(execution.finished(self.cfg, self.conn, db.get(self.conn, tid), None, safe=True))
        task = db.get(self.conn, tid)
        self.assertEqual((task['status'], task['active_seconds'], task['turns_used']), ('waiting_quota', 5, 1))
        self.assertEqual(task['phase'], 'extension')
        self.assertEqual(task['resume_session'], 'parent')
        self.assertFalse(execution.finished(self.cfg, self.conn, task, None, safe=False))
        self.assertFalse(execution.finished(self.cfg, self.conn, task, {'status':'blocked'}, safe=True))

    def test_176_failure_text_session_and_aggregate_counters(self):
        path = self.tmp / '176.jsonl'
        events = [
            {'type':'system','subtype':'init','session_id':'parent'},
            {'type':'assistant','message':{'id':'p','content':[{'type':'text','text':'saved partial work'}]}},
            {'type':'assistant','parent_tool_use_id':'child','session_id':'child-session',
             'message':{'id':'c','content':[]}},
            {'type':'result','subtype':'success','is_error':True,'api_error':'usage_limit_reached',
             'num_turns':1, 'result':'quota checkpoint'},
            {'type':'result','subtype':'success','result':''},
            {'type':'result','parent_tool_use_id':'child','session_id':'child-session','result':'child final'},
        ]
        path.write_text(''.join(json.dumps(e)+'\n' for e in events))
        outcome = adapters.for_agent(self.cfg, 'fake').read(path)
        self.assertEqual((outcome.error, outcome.final_text, outcome.session_id),
                         ('usage_limit_reached','saved partial work','parent'))
        tracker = budget.Tracker.from_log(path)
        self.assertEqual((tracker.snapshot()['parent_turns'],tracker.snapshot()['child_turns'], tracker.turns),(1,1,2))
        tracker.feed(events[1])
        self.assertEqual(tracker.turns, 2)
        self.assertIsNone(budget.Tracker('codex').snapshot()['aggregate_turns'])

    def test_minute_30_report_restart_and_healthy_quiet_build(self):
        self.enable()
        tid = self.submit('build')
        db.update(self.conn, tid, status='running', started_at=100)
        t = db.get(self.conn, tid)
        progress = dict(elapsed=1800, last_tool='Unity build', last_text='compile complete', tool_calls=1)
        first = execution.progress_report(self.cfg, self.conn, t, progress, 1900)
        self.assertIn('-05:00', first['timestamp'])
        fresh = db.connect(self.cfg.db_path)
        try:
            self.assertIsNone(execution.progress_report(self.cfg, fresh, t, progress, 1901))
            progress['elapsed'] = 2100
            self.assertIsNone(execution.progress_report(self.cfg, fresh, t, progress, 2200))
            self.assertEqual(db.get(fresh, tid)['status'], 'running')
            point = execution.inspection(fresh, tid)['checkpoint']
            self.assertEqual(point['quiet_seconds'], 300)
            self.assertIn('silence', point['stall'])
        finally:
            fresh.close()

    def test_monitor_reports_while_main_loop_is_busy(self):
        self.enable()
        tid = self.submit('build')
        path = self.tmp / 'quiet.jsonl'; path.write_text('')
        db.update(self.conn, tid, status='running', started_at=time.time()-1801, log_path=str(path))
        stop = threading.Event()
        thread = threading.Thread(target=execution.monitor, args=(self.cfg, stop))
        started = time.monotonic(); thread.start()
        try:
            deadline = started + 5
            while time.monotonic() < deadline:
                if self.conn.execute('SELECT count(*) FROM progress_reports').fetchone()[0]:
                    break
                time.sleep(.02)
            self.assertEqual(self.conn.execute('SELECT count(*) FROM progress_reports').fetchone()[0], 1)
            self.assertLess(time.monotonic()-started, 5)
            self.assertEqual(db.get(self.conn, tid)['status'], 'running')
        finally:
            stop.set(); thread.join(5)

    def test_validation_reuse_invalidation_and_previous_candidate_survives(self):
        source = self.tmp / 'source'; source.write_text('revision one')
        output = self.tmp / 'player'; output.write_text('completed player')
        context = dict(toolchain='unity', target='web', defines=[], settings={}, builder='1', packages={})
        original = validation.inputs('artifact', self.tmp, ['source'], context, complete=True)
        evidence = validation.result(original, [output], run_id='first', coverage=['startup'], success=True, now=100)
        candidate = validation.retain_candidate(self.tmp / 'candidates', evidence)
        self.assertTrue(validation.reusable(evidence, original)[0])
        (self.tmp / 'unrelated.md').write_text('documentation')
        same = validation.inputs('artifact', self.tmp, ['source'], context, complete=True)
        self.assertTrue(validation.reusable(evidence, same)[0])
        self.assertFalse(validation.reusable(evidence, same, max_age=10, now=111)[0])
        self.assertFalse(validation.reusable(evidence, same, required_coverage=['network'])[0])
        source.write_text('revision two')
        changed = validation.inputs('artifact', self.tmp, ['source'], context, complete=True)
        self.assertFalse(validation.reusable(evidence, changed)[0])
        with self.assertRaises(ValueError):
            validation.retain_candidate(self.tmp / 'candidates', dict(evidence, success=False))
        self.assertTrue(candidate.exists())
        output.write_text('corrupt')
        self.assertFalse(validation.reusable(evidence, original)[0])

    def test_live_native_quota_before_terminal_and_restart_dedup(self):
        self.enable()
        first = self.submit('ongoing'); second = self.submit('queued')
        db.update(self.conn, first, log_path='native-log', status='running')
        windows = {'five_hour': {'status':'rejected','resetsAt':200,'utilization':1},
                   'seven_day': {'status':'allowed','resetsAt':1000,'utilization':.1}}
        execution.live_quota(self.cfg,self.conn,db.get(self.conn,first),windows,150)
        self.assertFalse(execution.admission(self.cfg,self.conn,db.get(self.conn,second),now=160))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM provider_windows').fetchone()[0],2)
        self.assertTrue(execution.admission(self.cfg,self.conn,db.get(self.conn,second),reserve=True,now=201))
        # Replayed events do not erase the probe lease or advance the reset indefinitely.
        execution.live_quota(self.cfg,self.conn,db.get(self.conn,first),windows,202)
        hold=self.conn.execute('SELECT * FROM reviewer_quota').fetchone()
        self.assertEqual((hold['blocked_until'],hold['probe_task']),(200,second))

    def test_disabling_quota_admission_releases_wait_without_reclassifying_cancel(self):
        self.enable(); self.block()
        tid=self.submit('normal')
        execution.admission(self.cfg,self.conn,db.get(self.conn,tid),now=150)
        self.cfg.raw['execution']['quota_admission']=False
        self.assertTrue(execution.admission(self.cfg,self.conn,db.get(self.conn,tid)))
        self.assertEqual(db.get(self.conn,tid)['status'],'queued')
        db.request_cancel(self.conn,tid)
        self.assertFalse(execution.admission(self.cfg,self.conn,db.get(self.conn,tid)))

    def test_outcome_checklist_retains_partial_evidence_and_rejects_false_done(self):
        tid=self.submit('two outcomes',outcomes=['prepare candidate','verify candidate'])
        report={'status':'done','outcomes':[{'id':'1','status':'done','evidence':'candidate hash 123'}]}
        amended=execution.outcome_coverage(self.conn,db.get(self.conn,tid),report)
        self.assertEqual(amended['status'],'blocked')
        rows=execution.inspection(self.conn,tid)['outcomes']
        self.assertEqual([r['status'] for r in rows],['done','pending'])
        report['outcomes'].append({'id':'2','status':'done','evidence':'test log 456'})
        self.assertEqual(execution.outcome_coverage(self.conn,db.get(self.conn,tid),report)['status'],'done')

    def test_checkpoint_and_inflight_wait_telemetry_survive_result(self):
        tracker=budget.Tracker()
        point={'completed':['saved draft'],'remaining':['verify'],'next_step':'run affected test',
               'operation':{'type':'player_build','name':'WebGL candidate','expected_next':'startup validation'}}
        tracker.feed({'type':'assistant','message':{'id':'1','content':[
            {'type':'text','text':'```echo-checkpoint\n'+json.dumps(point)+'\n```'},
            {'type':'tool_use','id':'build','name':'Bash','input':{'command':'test'}}]}})
        self.assertEqual(tracker.snapshot()['pending_calls'],['build'])
        tid=self.submit('work');task=db.get(self.conn,tid)
        execution.checkpoint(self.conn,task,tracker.snapshot(),100)
        waiting=execution.checkpoint(self.conn,task,tracker.snapshot(),120)
        self.assertEqual(waiting['observed_tool_wait_seconds'],20)
        self.assertEqual(waiting['expected_next_milestone'], 'startup validation')
        tracker.feed({'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'build','content':'passed'}]}})
        complete=execution.checkpoint(self.conn,task,tracker.snapshot(),121)
        self.assertEqual(complete['observed_tool_wait_seconds'],0)
        self.assertEqual(complete['agent_checkpoint'],point)

    def test_recovery_is_deterministic_without_model_launch(self):
        self.enable(); self.cfg.raw['budgets']=json.loads(json.dumps(fixtures.BUDGETS))
        tid=self.submit('unfinished',budget='small',total_turns=30,max_turns=10,timeout_seconds=120)
        db.update(self.conn,tid,session_id='saved',turns_used=10)
        tracker=budget.Tracker()
        with patch.object(self.d,'schedule',side_effect=AssertionError('must not launch model recovery')):
            self.assertTrue(self.d.continue_budget(db.get(self.conn,tid),adapters.RunOutcome(session_id='saved'),
                                                  tracker,'ran out of time',allow_extension=False))
        self.assertEqual(db.get(self.conn,tid)['status'],'failed')
        db.update(self.conn,tid,status='queued',phase='recovery')
        with patch('echo_daemon.runner.adapters.for_agent',side_effect=AssertionError('no recovery model')):
            self.d.start_ready()
        self.assertEqual(db.get(self.conn,tid)['status'],'failed')

    def test_cancellation_during_slow_work_requires_matching_process_identity(self):
        self.enable()
        tid=self.submit('work')
        db.update(self.conn,tid,status='cancel_requested',pid=123456,pid_started='owned identity')
        task=db.get(self.conn,tid)
        with patch('echo_daemon.runner.pid_started',return_value='reused identity'), patch('echo_daemon.execution.os.killpg') as kill:
            execution.cancel_observation(self.cfg,self.conn,task,{},time.time())
            kill.assert_not_called()
        with patch('echo_daemon.runner.pid_started',return_value='owned identity'), patch('echo_daemon.execution.os.killpg') as kill:
            execution.cancel_observation(self.cfg,self.conn,task,{},time.time())
            self.assertEqual(kill.call_count,1)
            execution.cancel_observation(self.cfg,self.conn,task,{},time.time()+2)
            self.assertEqual(kill.call_count,1)
            execution.cancel_observation(self.cfg,self.conn,task,{},time.time()+11)
            self.assertEqual(kill.call_count,2)
            execution.cancel_observation(self.cfg,self.conn,task,{},time.time()+20)
            self.assertEqual(kill.call_count,2)
        self.assertEqual(len([e for e in db.events_for(self.conn,tid) if e['kind']=='cancel_checkpoint']),1)

    def test_half_hour_notification_is_deduplicated_after_restart(self):
        self.enable();tid=self.submit('work')
        execution.progress_report(self.cfg,self.conn,db.get(self.conn,tid),dict(elapsed=1800),time.time())
        with patch('echo_daemon.runner.notify') as notify:
            self.d.deliver_progress();self.d.deliver_progress()
            restarted=Daemon(self.cfg)
            try:
                restarted.deliver_progress()
            finally:
                restarted.conn.close()
            self.assertEqual(notify.call_count,1)

    def test_restart_after_accounting_does_not_charge_twice(self):
        tid=self.submit('work')
        db.update(self.conn,tid,log_path='unique-run',started_at=time.time()-5)
        tracker=budget.Tracker();tracker.feed({'type':'assistant','message':{'id':'one','content':[]}})
        self.d.account(db.get(self.conn,tid),adapters.RunOutcome(),tracker)
        charged=db.get(self.conn,tid)
        self.d.account(charged,adapters.RunOutcome(),tracker)
        repeated=db.get(self.conn,tid)
        self.assertEqual(charged['active_seconds'],repeated['active_seconds'])
        self.assertEqual(repeated['turns_used'],1)

    def test_fixed_inspection_is_read_only_and_has_no_path_or_sql_argument(self):
        from echo_daemon.inspection import read_task
        tid=self.submit('inspect')
        before=self.conn.execute('SELECT count(*) FROM events').fetchone()[0]
        view=read_task(self.cfg.db_path,tid)
        self.assertEqual(view['id'],tid)
        self.assertNotIn('objective',view)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM events').fetchone()[0],before)
        with self.assertRaises(ValueError):
            read_task(self.cfg.db_path,'1; DROP TABLE tasks')

    def test_real_fake_agent_quota_deferral_and_automatic_resumption(self):
        self.enable();tid=self.submit('NATIVEQUOTAONCE')
        waiting=fixtures.DaemonTests.run_until(self,tid,statuses={'waiting_quota'},limit=10)
        self.assertEqual(waiting['attempts'],1)
        self.assertEqual(waiting['turns_used'],1)
        self.assertIn('partial work',waiting['result_text'])
        self.d.tick()
        self.assertEqual(db.get(self.conn,tid)['attempts'],1)
        self.conn.execute('UPDATE reviewer_quota SET blocked_until=?',(time.time()-1,))
        done=fixtures.DaemonTests.run_until(self,tid,limit=10)
        self.assertEqual(done['status'],'done',done['error'])
        self.assertEqual(done['attempts'],2)
        self.assertEqual(done['quota_retries'],1)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM reviewer_quota').fetchone()[0],0)
        self.assertIsNotNone(execution.inspection(self.conn,tid)['audit'])

    def test_partial_outcome_dependency_proceeds_but_safety_hold_does_not(self):
        from echo_daemon.coordination import launch_gate
        parent=self.submit('two leaves',outcomes=['local validation','external deployment check'])
        execution.outcome_coverage(self.conn,db.get(self.conn,parent),{
            'status':'blocked','outcomes':[{'id':'1','status':'done','evidence':'local suite passed'},
                                          {'id':'2','status':'blocked','blocker':'external check'}]})
        db.update(self.conn,parent,status='blocked')
        independent=self.submit('review local work',dependencies=[{'task':parent,'condition':'outcome','outcome':'1'}])
        dependent=self.submit('requires everything',dependencies=[{'task':parent,'condition':'done'}])
        self.assertIsNone(launch_gate(self.conn,db.get(self.conn,independent)))
        self.assertIn('blocked',launch_gate(self.conn,db.get(self.conn,dependent)))
        db.update(self.conn,parent,hold='unverified cleanup')
        self.assertEqual(launch_gate(self.conn,db.get(self.conn,independent)),'wait')
        count=self.conn.execute('SELECT count(*) FROM tasks').fetchone()[0]
        with self.assertRaises(ValueError):
            self.submit('invalid',dependencies=[{'task':99999}])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM tasks').fetchone()[0],count)

    def test_cancellation_between_spawn_and_registration_is_not_revived(self):
        import subprocess
        self.enable();tid=self.submit('SLEEP 3')
        original=subprocess.Popen
        def spawn(command, *args, **kwargs):
            process=original(command,*args,**kwargs)
            if command[0]==str(fixtures.FAKE) and '--version' not in command:
                db.request_cancel(self.conn,tid)
            return process
        with patch('echo_daemon.runner.subprocess.Popen',side_effect=spawn):
            self.d.start_ready()
        self.assertEqual(db.get(self.conn,tid)['status'],'cancel_requested')
        done=fixtures.DaemonTests.run_until(self,tid,limit=10)
        self.assertEqual(done['status'],'cancelled')
        self.assertEqual(done['attempts'],1)

    def test_codex_brief_does_not_claim_a_response_turn_cap(self):
        from echo_daemon.context import budget_section
        self.enable();self.cfg.raw['agents']['fake']['kind']='codex'
        tid=self.submit('work',budget='small',max_turns=10,total_turns=20)
        brief='\n'.join(budget_section(self.cfg,db.get(self.conn,tid)))
        self.assertIn('response-turn counters/caps are unavailable',brief)
        self.assertIn('without another model run',brief)
        self.assertNotIn('up to 10 turns',brief)


class CheckProgressTests(unittest.TestCase):
    setUp = fixtures.AutoMergeTests.setUp
    tearDown = fixtures.AutoMergeTests.tearDown
    pr = fixtures.AutoMergeTests.pr

    def test_late_missing_failed_check_recovers_without_re_review(self):
        self.pr(author=False, checks=())
        am = self.d.automerge
        am.conf.update(required_checks=['review'], recover_check_waits=True)
        mid = am.request(7, author_agent='fake'); m = am._get(mid)
        am._set(m, state='checks')
        am._try_merge(am._get(mid))
        self.assertIn('Missing required', am._get(mid)['detail'])
        state = json.loads(self.state.read_text())
        state['prs']['7']['statusCheckRollup']=[{'name':'review','status':'COMPLETED','conclusion':'FAILURE'}]
        self.state.write_text(json.dumps(state)); am._try_merge(am._get(mid))
        self.assertEqual(am._get(mid)['state'], 'checks')
        self.assertEqual(am._get(mid)['review_task'], m['review_task'])
        state['prs']['7']['statusCheckRollup'][0]['conclusion']='SUCCESS'
        self.state.write_text(json.dumps(state)); am._try_merge(am._get(mid))
        self.assertEqual(am._get(mid)['state'], 'merged')
        self.assertEqual(am._get(mid)['round'], 1)

    def test_failed_and_timed_out_checks_notify_once_across_restart_and_recover(self):
        from echo_daemon.automerge import AutoMerge
        self.pr(author=False, checks=())
        am = self.d.automerge
        am.conf.update(required_checks=['review'], recover_check_waits=True, checks_timeout_seconds=30)
        mid = am.request(7, author_agent='fake'); am._set(am._get(mid), state='checks')
        original = am._get(mid)
        with patch.object(am, '_notify') as notice, patch('echo_daemon.automerge.time.time', return_value=100):
            am._try_merge(am._get(mid)); self.assertEqual(notice.call_count, 0)
            state = json.loads(self.state.read_text())
            state['prs']['7']['statusCheckRollup'] = [{'name':'review','status':'COMPLETED','conclusion':'FAILURE'}]
            self.state.write_text(json.dumps(state))
            am._try_merge(am._get(mid)); am._try_merge(am._get(mid))
            self.assertEqual(notice.call_count, 1)
        fresh = AutoMerge(self.d); fresh.fetch=am.fetch; fresh.changed_files=am.changed_files
        with patch.object(fresh, '_notify') as notice, patch('echo_daemon.automerge.time.time', return_value=131):
            fresh._try_merge(fresh._get(mid)); fresh._try_merge(fresh._get(mid))
            self.assertEqual(notice.call_count, 1)
            self.assertIn('timed out', fresh._get(mid)['detail'])
            self.assertEqual(fresh._get(mid)['review_task'], original['review_task'])
            state['prs']['7']['statusCheckRollup'][0]['conclusion']='SUCCESS'
            self.state.write_text(json.dumps(state)); fresh._try_merge(fresh._get(mid))
        self.assertEqual(fresh._get(mid)['state'], 'merged')
        self.assertEqual(fresh._get(mid)['round'], original['round'])

    def test_missing_check_does_not_hide_another_check_failure(self):
        self.pr(author=False,checks=())
        am=self.d.automerge; am.conf.update(required_checks=['review','deploy'],recover_check_waits=True)
        mid=am.request(7,author_agent='fake'); am._set(am._get(mid),state='checks')
        state=json.loads(self.state.read_text())
        state['prs']['7']['statusCheckRollup']=[{'name':'deploy','status':'COMPLETED','conclusion':'FAILURE'}]
        self.state.write_text(json.dumps(state))
        with patch.object(am,'_notify') as notice:
            am._try_merge(am._get(mid)); notice.assert_called_once()
        self.assertIn('Missing required',am._get(mid)['detail'])
        self.assertIn('deploy',am._get(mid)['detail'])
        self.assertEqual(am._get(mid)['state'],'checks')

    def test_missing_pending_skipped_and_neutral_cannot_silently_wait_or_merge(self):
        for conclusion in (None, 'PENDING', 'SKIPPED', 'NEUTRAL'):
            with self.subTest(conclusion=conclusion):
                self.pr(author=False, checks=())
                am=self.d.automerge
                am.conf.update(required_checks=['review'], recover_check_waits=True, checks_timeout_seconds=30)
                mid=am.request(7, author_agent='fake'); am._set(am._get(mid), state='checks')
                state=json.loads(self.state.read_text())
                if conclusion:
                    state['prs']['7']['statusCheckRollup']=[{'name':'review','conclusion':conclusion}]
                self.state.write_text(json.dumps(state))
                with patch.object(am, '_notify') as notice:
                    with patch('echo_daemon.automerge.time.time', return_value=100):
                        am._try_merge(am._get(mid))
                    self.assertEqual(notice.call_count, int(conclusion in ('SKIPPED','NEUTRAL')))
                    with patch('echo_daemon.automerge.time.time', return_value=131):
                        am._try_merge(am._get(mid)); am._try_merge(am._get(mid))
                    self.assertEqual(notice.call_count, 1 + int(conclusion in ('SKIPPED','NEUTRAL')))
                self.assertEqual(am._get(mid)['state'], 'checks')
                self.assertNotIn('merged', json.loads(self.state.read_text()))
                am._set(am._get(mid), state='abandoned')

    def test_infrastructure_review_before_authorization_never_merges(self):
        self.pr(author=False, files=('daemon/x.py',))
        am = self.d.automerge; am.conf['review_before_authorization']=True
        mid = am.request(7, author_agent='fake')
        m = am._get(mid); self.assertEqual(m['state'], 'reviewing')
        am._set(m, state='checks'); am._try_merge(am._get(mid))
        self.assertEqual(am._get(mid)['state'], 'authorization')
        self.assertNotIn('merged', json.loads(self.state.read_text()))
        approved = am.request(7, author_agent='fake', owner_approved=True)
        self.assertEqual(approved, mid)
        self.assertEqual(am._get(mid)['review_task'], m['review_task'])
        am._try_merge(am._get(mid))
        self.assertEqual(am._get(mid)['state'], 'merged')

    def test_pr75_pr76_seven_two_round_histories_are_not_truncated(self):
        self.pr(author=False)
        am = self.d.automerge
        mid = am.request(7, author_agent='fake')
        for n in range(9):
            tid = db.create_task(self.conn, objective='review', agent='fake', workspace='ws',
                                profile='read_only', max_attempts=1, timeout_seconds=60)
            db.update(self.conn, tid, status='done', result_json=json.dumps(
                {'commit':f'{n:040x}', 'verdict':'changes_requested', 'findings':[f'finding-{n}']}))
            self.conn.execute('INSERT INTO review_attempts(task_id,merge_id,policy,author_sessions,reviewer_agent,'
                              'selection_reason,quota_evidence,base_sha,head_sha,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                              (tid,mid,'test','[]','fake','cross_provider','{}','base',f'{n:040x}',time.time()))
        self.conn.execute("UPDATE review_attempts SET status='done' WHERE task_id IN "
                          "(SELECT id FROM tasks WHERE status='done')")
        # This fixture explicitly permits a later pass; ordinary re-requests no
        # longer reset the default two-pass allowance.
        am.conf['max_rounds'] = 10
        m=am._get(mid); am._set(m, state='new')
        am._start_review(am._get(mid))
        task=db.get(self.conn,am._get(mid)['review_task'])
        for n in range(9):
            self.assertEqual(task['objective'].count(f'finding-{n}'), 1)     # each once, not once per round
        self.assertIn('verification pass', task['objective'])
        self.assertIn('integration against the pinned base', task['objective'])

    def test_findings_keep_identity_resolution_and_new_unchanged_scope_defects(self):
        self.pr(author=False)
        am=self.d.automerge;mid=am.request(7,author_agent='fake');m=am._get(mid)
        task=db.get(self.conn,m['review_task'])
        finding={'priority':'P2','file':'unchanged.py','lines':'5-6','problem':'lost checkpoint'}
        am._record_findings(m,task,{'verdict':'changes_requested','findings':[finding]})
        am._record_findings(m,task,{'verdict':'changes_requested','findings':[dict(finding,lines='7-8')]})
        rows=self.conn.execute('SELECT * FROM review_findings').fetchall()
        self.assertEqual(len(rows),1);fid=rows[0]['finding_id']
        am._record_findings(m,task,{'verdict':'approve','findings':[],'verification':'checkpoint replay passes'})
        new={'file':'unchanged.py','problem':'newly discovered cancellation race'}
        am._record_findings(m,task,{'verdict':'changes_requested','findings':[new]})
        rows=self.conn.execute('SELECT * FROM review_findings ORDER BY finding_id').fetchall()
        self.assertEqual(len(rows),2)
        self.assertEqual(next(r for r in rows if r['finding_id']==fid)['state'],'resolved')
        self.assertEqual(next(r for r in rows if r['finding_id']!=fid)['state'],'open')

    def test_accelerated_45_minute_records_checks_quota_and_cancellation(self):
        # A clock-driven record/state regression, not a real-time release qualification.
        self.cfg.raw['execution']=dict(quota_admission=True,progress_reports=True,progress_seconds=1800)
        self.pr(author=False,checks=())
        am=self.d.automerge;am.conf.update(required_checks=['review'],recover_check_waits=True)
        mid=am.request(7,author_agent='fake');m=am._get(mid);am._set(m,state='checks')
        self.assertIn('review',json.loads(am._get(mid)['checks_json'])['missing_required'])
        tid=db.create_task(self.conn,objective='healthy build',agent='fake',workspace='ws',profile='reader',
                           max_attempts=1,timeout_seconds=3600)
        db.update(self.conn,tid,status='running',started_at=100)
        waiting=db.create_task(self.conn,objective='quota work',agent='fake',workspace='ws',profile='reader',
                               max_attempts=1,timeout_seconds=60)
        self.conn.execute('INSERT INTO reviewer_quota(agent,blocked_until,evidence_task,detail,observed_at,probe_task) VALUES (?,?,?,?,?,NULL)',('fake',1300,184,'quota',100))
        self.assertFalse(execution.admission(self.cfg,self.conn,db.get(self.conn,waiting),now=100))
        self.assertTrue(execution.admission(self.cfg,self.conn,db.get(self.conn,waiting),reserve=True,now=1301))
        for minute in range(46):
            now=100+minute*60
            execution.progress_report(self.cfg,self.conn,db.get(self.conn,tid),
                dict(elapsed=minute*60,last_tool='build',last_text='candidate retained',tool_calls=1),now)
            if minute==30:
                reopened=db.connect(self.cfg.db_path)
                try:
                    self.assertEqual(len(execution.inspection(reopened,tid)['progress_reports']),1)
                finally:
                    reopened.close()
            if minute==35:
                self.assertEqual(db.get(self.conn,tid)['status'],'running')
            if minute==40:
                state=json.loads(self.state.read_text())
                state['prs']['7']['statusCheckRollup']=[{'name':'review','status':'COMPLETED','conclusion':'SUCCESS'}]
                self.state.write_text(json.dumps(state));am._try_merge(am._get(mid))
                self.assertEqual(am._get(mid)['state'],'merged')
            if minute==42:
                db.request_cancel(self.conn,waiting)
                execution.cancel_observation(self.cfg,self.conn,db.get(self.conn,waiting),{},now)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM progress_reports WHERE task_id=?',(tid,)).fetchone()[0],1)
        self.assertEqual(db.get(self.conn,waiting)['status'],'cancel_requested')
        self.assertEqual(am._get(mid)['review_task'],m['review_task'])


class RoutingSizingTests(unittest.TestCase):
    def setUp(self):
        import test_coordination
        test_coordination.CoordinationTests.setUp(self)
        self.cfg.raw['budgets'] = json.loads(json.dumps(fixtures.BUDGETS))

    def tearDown(self):
        import test_coordination
        test_coordination.CoordinationTests.tearDown(self)

    def test_fresh_roots_and_budgeted_research_first(self):
        from echo_daemon.mcp_server import Tools
        api = Tools(self.cfg)
        first = json.loads(api.start_echo_task('first', workspace='dev', profile='dev', agent='fake'))['queued']
        second = json.loads(api.start_echo_task('unrelated', workspace='dev', profile='dev', agent='fake', fresh=True))['queued']
        self.assertIsNone(db.get(self.conn, second)['parent_id'])
        self.assertIsNone(db.get(self.conn, second)['resume_session'])
        self.assertNotEqual(db.root_of(self.conn, db.get(self.conn, first))['id'], second)
        pair = json.loads(api.start_research_first('investigate', workspace='dev', agent='fake',
                          fresh=True, research_budget='narrow', budget='small'))
        research = db.get(self.conn, pair['research']); edit = db.get(self.conn, pair['edit'])
        self.assertEqual((research['budget'],research['total_turns']),('narrow',80))
        self.assertEqual((edit['budget'],edit['total_turns']),('small',30))
        self.assertIsNone(edit['parent_id'])


class WikiPublicationTests(unittest.TestCase):
    setUp = fixtures.EchoDevTests.setUp
    tearDown = fixtures.EchoDevTests.tearDown
    git = fixtures.EchoDevTests.git
    commit = fixtures.EchoDevTests.commit
    signed = staticmethod(fixtures.EchoDevTests.signed)
    set_gh = fixtures.EchoDevTests.set_gh
    gh = fixtures.EchoDevTests.gh
    submit = fixtures.EchoDevTests.submit
    run_until = fixtures.EchoDevTests.run_until

    def wiki(self):
        self.cfg.raw['profiles']['dev']['publish_wiki_only'] = True
        self.d.automerge.conf.update(eligible_paths=['wiki/'], eligible_new_paths=['raw/'])

    def test_wiki_publication_and_ineligible_paths(self):
        self.wiki()
        task=self.run_until(self.submit('RUNCMD[mkdir -p wiki && echo content > wiki/page.md]'))
        self.assertEqual(task['status'], 'done', task['hold'])
        pr=next(iter(self.gh()['prs'].values()))
        self.assertNotIn('needs owner OK', pr['title'])
        self.assertIn('cross-provider',pr['body'])
        bad=self.run_until(self.submit('RUNCMD[echo code > daemon.py]'))
        self.assertEqual(bad['status'],'needs_decision')
        self.assertIn('ineligible',bad['hold'])

    def test_wiki_rejects_symlinks_and_existing_raw_edits(self):
        self.wiki()
        # Even if the working-file view changes after staging, validate the immutable index.
        with patch('pathlib.Path.is_symlink',return_value=False):
            bad=self.run_until(self.submit('RUNCMD[mkdir -p wiki && ln -s /etc/hosts wiki/link]'))
        self.assertEqual(bad['status'],'needs_decision')
        self.assertIn('symbolic',bad['hold'])
        first=self.run_until(self.submit('RUNCMD[mkdir -p raw && echo source > raw/source.md]'))
        self.assertEqual(first['status'],'done',first['hold'])
        # Simulate the raw file becoming part of main before the next task.
        self.git('fetch','origin')
        self.git('merge','--ff-only',first['branch'])
        self.git('push','origin','main')
        bad=self.run_until(self.submit('RUNCMD[echo altered > raw/source.md]'))
        self.assertEqual(bad['status'],'needs_decision')
        self.assertIn('ineligible',bad['hold'])

    def test_main_advancing_infrastructure_does_not_reject_wiki_branch(self):
        self.wiki()
        original = self.d.publish
        def advance(task, report):
            # Another daemon fetch updates the shared origin/main while this
            # worktree is still based on the old main.
            (self.repo/'daemon.py').write_text('unrelated infrastructure')
            self.git('add', 'daemon.py'); self.commit('advance main')
            self.git('push', 'origin', 'main'); self.git('fetch', 'origin')
            return original(task, report)
        with patch.object(self.d, 'publish', side_effect=advance):
            task=self.run_until(self.submit('RUNCMD[mkdir -p wiki && echo content > wiki/page.md]'))
        self.assertEqual(task['status'], 'done', task['hold'])
        self.assertTrue(self.gh()['prs'])

    def test_wiki_merge_base_validation_includes_earlier_task_commits(self):
        self.wiki()
        tid=self.submit('wiki candidate'); task=db.get(self.conn,tid)
        ws=self.d.prepare_workdir(task,self.cfg.workspace('infra')); wt=ws['path']
        (wt/'daemon.py').write_text('ineligible prior commit')
        self.git('add','daemon.py',cwd=wt); self.commit('prior task change',cwd=wt)
        (wt/'wiki').mkdir(); (wt/'wiki'/'page.md').write_text('eligible current index')
        db.update(self.conn,tid,workdir=str(wt))
        result=self.d.publish(db.get(self.conn,tid),{'summary':'fixture'})
        self.assertIn('ineligible',result)
        self.assertFalse(self.gh().get('prs'))

    def test_initial_fetch_interruption_reconciles_once_without_resetting_allowance(self):
        import subprocess
        from echo_daemon import operations
        tid=self.submit('initial work'); task=db.get(self.conn,tid)
        original=subprocess.run
        def crash_fetch(command, *args, **kw):
            if command[:1] == ['git'] and 'fetch' in command:
                raise KeyboardInterrupt('fixture daemon crash')
            return original(command,*args,**kw)
        with patch('echo_daemon.runner.subprocess.run',side_effect=crash_fetch):
            with self.assertRaises(KeyboardInterrupt):
                self.d.prepare_workdir(task,self.cfg.workspace('infra'))
        operations.interrupted(self.conn)
        ws=self.d.prepare_workdir(task,self.cfg.workspace('infra'))
        self.assertTrue(ws['path'].is_dir())
        record=self.conn.execute("SELECT * FROM operations WHERE id=?",(f'read:{tid}:prepare-fetch-0',)).fetchone()
        self.assertEqual(record['state'],'done')
        self.assertEqual(json.loads(record['detail'])['attempts'],2)
        self.assertEqual(db.get(self.conn,tid)['attempts'],0)

    def test_auth_repair_requires_explicit_followup_and_preserves_denial(self):
        import subprocess
        tid=self.submit('initial work'); task=db.get(self.conn,tid)
        with patch('echo_daemon.runner.subprocess.run',side_effect=subprocess.CalledProcessError(
                128,['git','fetch'],stderr=b'Authentication failed')) as fetch:
            with self.assertRaises(subprocess.CalledProcessError):
                self.d.prepare_workdir(task,self.cfg.workspace('infra'))
            with self.assertRaisesRegex(RuntimeError,'not classified'):
                self.d.prepare_workdir(task,self.cfg.workspace('infra'))
            self.assertEqual(fetch.call_count,1)
        db.update(self.conn,tid,status='needs_decision',hold='authentication failed')
        follow=db.create_followup(self.conn,db.get(self.conn,tid),'credentials repaired; retry',source='cli-answer')
        self.assertIsNone(db.get(self.conn,follow)['resume_session'])
        db.clear_holds(self.conn,follow)  # same owner-only path used by cmd_answer
        ws=self.d.prepare_workdir(db.get(self.conn,follow),self.cfg.workspace('infra'))
        self.assertEqual(ws['path'].name,f'task-{tid}')
        old=self.conn.execute('SELECT * FROM operations WHERE id=?',(f'read:{tid}:prepare-fetch-0',)).fetchone()
        self.assertEqual(old['state'],'failed')
        self.assertFalse(json.loads(old['detail'])['retryable'])
        db.update(self.conn,tid,started_at=1,log_path='lost-session')
        with self.assertRaisesRegex(ValueError,'no resumable session'):
            db.create_followup(self.conn,db.get(self.conn,tid),'retry',source='cli-answer')

    def test_preflight_failure_stops_before_model_work(self):
        self.cfg.raw['profiles']['dev']['preflight_publish']=True
        tid=self.submit('normal')
        with patch.object(self.d,'publication_preflight',side_effect=RuntimeError('authentication unavailable')):
            with patch('echo_daemon.runner.adapters.for_agent') as adapter:
                self.d.start_ready()
        task=db.get(self.conn,tid)
        self.assertEqual(task['status'],'blocked')
        self.assertEqual(task['attempts'],0)
        adapter.return_value.build.assert_not_called()
