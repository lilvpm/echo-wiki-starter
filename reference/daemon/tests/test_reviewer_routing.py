import json
import time
from unittest.mock import patch
import unittest
import test_daemon as fixtures
from echo_daemon import db, reviewer_routing as routing


class ReviewerRoutingTests(unittest.TestCase):
    tearDown = fixtures.AutoMergeTests.tearDown
    pr = fixtures.AutoMergeTests.pr
    def setUp(self):
        fixtures.AutoMergeTests.setUp(self)
        # Fake executables allow real daemon lifecycle tests without model calls.
        # Both fixture executables speak Claude's format, but represent distinct
        # provider/account capacities. Real aliases sharing a scope must wait.
        self.cfg.raw['agents']['fake']['quota_scope'] = 'fixture-author'
        self.cfg.raw['agents']['other'] = dict(self.cfg.raw['agents']['fake'], quota_scope='fixture-reviewer')
        self.cfg.raw['automerge'].update(quota_aware_reviews=True,
            same_provider_infrastructure_fallback=True,
            mandatory_cross_provider_paths=['wiki/', 'raw/'],
            reviewer_for={'fake': 'other', 'other': 'fake'})

    def block(self, agent, until=None):
        self.conn.execute('INSERT OR REPLACE INTO reviewer_quota(agent,blocked_until,evidence_task,detail,observed_at) VALUES (?,?,?,?,?)',
                          (agent, until or time.time()+3600, 184, 'verified quota', time.time()))

    def test_fresh_same_provider_fallback_and_duplicate_suppression(self):
        author = self.pr(files=('daemon/x.py',))
        self.block('other')
        mid = self.d.automerge.request(7, owner_approved=True)
        m = self.d.automerge._get(mid); t = db.get(self.conn, m['review_task'])
        self.assertEqual(t['agent'], 'fake')
        self.assertIsNone(t['parent_id']); self.assertIsNone(t['resume_session'])
        self.assertNotEqual(t['id'], author)
        record = self.conn.execute('SELECT * FROM review_attempts WHERE task_id=?', (t['id'],)).fetchone()
        self.assertEqual(record['selection_reason'], 'same_provider_fallback')
        self.assertIn('fake-session-1', record['author_sessions'])
        self.assertEqual(self.d.automerge.request(7, owner_approved=True), mid)
        self.conn.execute('DELETE FROM reviewer_quota')
        self.d.automerge.poll()
        self.assertEqual(self.d.automerge._get(mid)['review_task'], t['id'])

    def test_wiki_mixed_and_missing_owner_never_fallback(self):
        for files, approved, state in [(('wiki/a.md',), True, 'quota_wait'),
                                      (('daemon/x.py','wiki/a.md'), True, 'quota_wait'),
                                      (('daemon/x.py',), False, 'needs_owner')]:
            self.pr(files=files, author=False); self.block('other')
            mid = self.d.automerge.request(7, owner_approved=approved, author_agent='fake')
            self.assertEqual(self.d.automerge._get(mid)['state'], state)
            self.conn.execute("UPDATE merges SET state='abandoned' WHERE id=?", (mid,))

    def test_both_exhausted_restart_then_single_probe(self):
        self.pr(files=('daemon/x.py',)); self.block('fake'); self.block('other')
        mid = self.d.automerge.request(7, owner_approved=True)
        self.assertEqual(self.d.automerge._get(mid)['state'], 'quota_wait')
        from echo_daemon.automerge import AutoMerge
        fresh = AutoMerge(self.d); fresh.fetch = self.d.automerge.fetch; fresh.changed_files = self.d.automerge.changed_files
        self.conn.execute('UPDATE reviewer_quota SET blocked_until=?', (time.time()-1,))
        fresh.poll(); t = db.get(self.conn, fresh._get(mid)['review_task'])
        self.assertEqual(t['agent'], 'other')
        fresh.poll(); self.assertEqual(fresh._get(mid)['review_task'], t['id'])
        self.assertFalse(routing.availability(self.conn, 'other', time.time())[0])
        self.assertFalse(fresh.defer_queued_review(t))

    def test_quota_telemetry_releases_round_but_prose_does_not(self):
        self.pr(files=('daemon/x.py',)); mid = self.d.automerge.request(7, owner_approved=True)
        m = self.d.automerge._get(mid); tid = m['review_task']
        log = self.tmp / 'quota.jsonl'
        log.write_text(json.dumps({'type':'rate_limit_event', 'rate_limit_info':
            {'status':'rejected','resetsAt':time.time()+3600}}))
        db.update(self.conn, tid, status='failed', log_path=str(log), finished_at=time.time())
        self.d.automerge._review_finished(db.get(self.conn, tid), 'failed')
        self.assertEqual(self.d.automerge._get(mid)['round'], 0)
        self.d.automerge.poll()
        self.assertEqual(db.get(self.conn,self.d.automerge._get(mid)['review_task'])['agent'], 'fake')
        log.write_text(json.dumps({'type':'assistant','message':'usage_limit_reached'}))
        self.assertIsNone(routing.quota_from_log(log, time.time()))

    def test_review_context_and_author_session_rejection(self):
        author = self.pr(files=('daemon/x.py',)); self.block('other')
        mid = self.d.automerge.request(7, owner_approved=True)
        t = db.get(self.conn, self.d.automerge._get(mid)['review_task'])
        db.add_note(self.conn, 'AUTHOR PRIVATE REASONING', source='codex')
        with patch('echo_daemon.runner.wiki_hits', side_effect=AssertionError('review must not query memory')):
            prompt = self.d.prompt_for(t, self.cfg.workspace('ws'))
        self.assertNotIn('AUTHOR PRIVATE REASONING', prompt)
        self.assertNotIn('Shared knowledge', prompt)
        db.update(self.conn, t['id'], session_id=db.get(self.conn, author)['session_id'],
                  result_json=json.dumps({'verdict':'approve','commit':'abc123','findings':[]}))
        self.d.automerge._review_finished(db.get(self.conn,t['id']), 'done')
        self.assertIn('not independent', self.d.automerge._get(mid)['detail'])

    def test_changed_base_rejects_old_verdict(self):
        self.pr(files=('daemon/x.py',)); mid = self.d.automerge.request(7, owner_approved=True)
        m = self.d.automerge._get(mid)
        self.d.automerge._set(m, state='checks')
        raw = json.loads(self.state.read_text()); raw['prs']['7']['baseRefOid']='new-base'; self.state.write_text(json.dumps(raw))
        self.d.automerge._try_merge(self.d.automerge._get(mid))
        self.assertNotEqual(self.d.automerge._get(mid)['review_task'], m['review_task'])
        self.assertNotIn('merged', json.loads(self.state.read_text()))

    def test_queued_review_rechecks_quota_before_launch(self):
        self.pr(files=('daemon/x.py',))
        mid = self.d.automerge.request(7, owner_approved=True)
        tid = self.d.automerge._get(mid)['review_task']
        self.block('other')
        self.assertTrue(self.d.automerge.defer_queued_review(db.get(self.conn, tid)))
        self.assertEqual(db.get(self.conn, tid)['attempts'], 0)
        self.assertEqual(self.d.automerge._get(mid)['round'], 0)
        self.d.automerge.poll()
        self.assertEqual(db.get(self.conn, self.d.automerge._get(mid)['review_task'])['agent'], 'fake')

    def test_simultaneous_requests_share_one_review_lease(self):
        import threading
        from types import SimpleNamespace
        from echo_daemon.automerge import AutoMerge
        self.pr(files=('daemon/x.py',)); self.block('other')
        info = self.d.automerge.pr_info(7)
        barrier = threading.Barrier(2); results = []; errors = []
        def request():
            conn = db.connect(self.cfg.db_path)
            try:
                am = AutoMerge(SimpleNamespace(cfg=self.cfg, conn=conn))
                am.pr_info = lambda _: info
                am.fetch = lambda _: None
                am.changed_files = lambda _: [('M', 'daemon/x.py')]
                barrier.wait()
                results.append(am.request(7, owner_approved=True))
            except Exception as e:
                errors.append(e)
            finally:
                conn.close()
        workers = [threading.Thread(target=request) for _ in range(2)]
        for worker in workers: worker.start()
        for worker in workers: worker.join(10)
        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM review_attempts').fetchone()[0], 1)

    def test_routing_is_symmetric(self):
        self.block('fake')
        chosen, reason, _ = routing.choose(self.conn, self.cfg.raw['automerge'], 'other', ['daemon/x.py'], True)
        self.assertEqual((chosen, reason), ('other', 'same_provider_fallback'))

    def test_missing_session_and_unknown_author_fail_closed(self):
        self.pr(files=('daemon/x.py',), author=False)
        mid = self.d.automerge.request(7, owner_approved=True)
        self.assertEqual(self.d.automerge._get(mid)['state'], 'needs_owner')
        mid = self.d.automerge.request(7, owner_approved=True, author_agent='fake')
        tid = self.d.automerge._get(mid)['review_task']
        db.update(self.conn, tid, result_json=json.dumps({'verdict':'approve','commit':'abc123','findings':[]}))
        self.d.automerge._review_finished(db.get(self.conn, tid), 'done')
        self.assertIn('not independent', self.d.automerge._get(mid)['detail'])

    def test_codex_rollout_quota_and_human_readable_provider_error(self):
        self.cfg.raw['agents']['cx'] = {'kind':'codex','sessions_dir':str(self.tmp/'sessions')}
        tid = db.create_task(self.conn, objective='x', agent='cx', workspace='ws', profile='read_only',
                             max_attempts=1, timeout_seconds=30)
        stdout = self.tmp/'codex.jsonl'
        stdout.write_text(json.dumps({'type':'turn.failed','error':{'message':"You've hit your usage limit."}}))
        root = self.tmp/'sessions/2026/12/02'; root.mkdir(parents=True)
        rollout = root/'rollout-test-codex-session.jsonl'
        reset = time.time()+7200
        frame = lambda pct: json.dumps({'type':'event_msg','payload':{'type':'token_count',
            'rate_limits':{'limit_id':'codex','primary':{'used_percent':pct,'resets_at':reset}}}})
        rollout.write_text(frame(100))
        db.update(self.conn, tid, session_id='codex-session', log_path=str(stdout), finished_at=time.time())
        proof = routing.observe(self.conn, db.get(self.conn, tid), self.cfg)
        self.assertEqual(proof['until'], reset)
        self.assertFalse(routing.availability(self.conn, 'cx', time.time())[0])
        rollout.write_text(frame(100)+'\n'+frame(10))
        self.assertIsNone(routing.quota_from_log(rollout,time.time()))

    def test_completed_verdict_is_kept_when_last_window_is_exhausted(self):
        self.pr(files=('daemon/x.py',))
        mid = self.d.automerge.request(7,owner_approved=True)
        tid = self.d.automerge._get(mid)['review_task']
        log = self.tmp/'last-window.jsonl'
        log.write_text(json.dumps({'type':'event_msg','payload':{'type':'token_count',
            'rate_limits':{'primary':{'used_percent':100,'resets_at':time.time()+7200}}}}))
        db.update(self.conn,tid,status='done',session_id='fresh-review',log_path=str(log),finished_at=time.time(),
                  result_json=json.dumps({'verdict':'approve','commit':'abc123','findings':[]}))
        self.d.automerge._review_finished(db.get(self.conn,tid),'done')
        self.assertEqual(self.d.automerge._get(mid)['state'],'checks')
        self.assertFalse(routing.availability(self.conn,'other',time.time())[0])

    def test_approval_with_blocking_findings_is_not_accepted(self):
        self.pr(files=('daemon/x.py',)); mid=self.d.automerge.request(7,owner_approved=True)
        tid=self.d.automerge._get(mid)['review_task']
        db.update(self.conn,tid,session_id='fresh-review',result_json=json.dumps({
            'verdict':'approve','commit':'abc123','findings':['A blocking defect']}))
        self.d.automerge._review_finished(db.get(self.conn,tid),'done')
        self.assertEqual(self.d.automerge._get(mid)['state'],'needs_owner')
        self.assertIn('blocking findings',self.d.automerge._get(mid)['detail'])

    def test_quota_observation_is_atomic_on_failure(self):
        tid=db.create_task(self.conn,objective='x',agent='fake',workspace='ws',profile='read_only',max_attempts=1,timeout_seconds=30)
        log=self.tmp/'quota-atomic.jsonl'
        log.write_text(json.dumps({'type':'rate_limit_event','rate_limit_info':{'status':'rejected','resetsAt':time.time()+3600}}))
        db.update(self.conn,tid,log_path=str(log),finished_at=time.time())
        self.conn.execute("CREATE TRIGGER fail_quota BEFORE INSERT ON reviewer_quota BEGIN SELECT RAISE(ABORT,'test crash'); END")
        with self.assertRaises(Exception): routing.observe(self.conn,db.get(self.conn,tid),self.cfg)
        self.assertIsNone(self.conn.execute('SELECT * FROM reviewer_observations WHERE task_id=?',(tid,)).fetchone())
        self.conn.execute('DROP TRIGGER fail_quota')
        self.assertTrue(routing.observe(self.conn,db.get(self.conn,tid),self.cfg))

    def test_claude_review_disables_automatic_memory_at_launch(self):
        self.pr(title='MEMORYCHECK',files=('daemon/x.py',))
        merged=fixtures.AutoMergeTests.run_merge(self,owner_approved=True)
        self.assertEqual(merged['state'],'merged')
        self.assertEqual(db.get(self.conn,merged['review_task'])['result_summary'],'1')

    def test_native_codex_quota_rejection_routes_fresh_fallback(self):
        self.pr(files=('daemon/x.py',))
        self.cfg.raw['agents']['other']['kind']='codex'
        self.cfg.raw['agents']['other']['sessions_dir']=str(self.tmp/'sessions')
        mid=self.d.automerge.request(7,owner_approved=True)
        tid=self.d.automerge._get(mid)['review_task']
        log=self.tmp/'native-error.jsonl'
        log.write_text(json.dumps({'type':'error','message':"You've hit your usage limit."}))
        db.update(self.conn,tid,status='failed',session_id='quota-session',log_path=str(log),
                  finished_at=time.time(),turns_used=3)
        self.d.automerge._review_finished(db.get(self.conn,tid),'failed')
        self.d.automerge.poll()
        fresh=db.get(self.conn,self.d.automerge._get(mid)['review_task'])
        self.assertEqual(fresh['agent'],'fake')
        self.assertNotEqual(fresh['id'],tid)
        self.assertEqual(db.get(self.conn,tid)['turns_used'],3)
        self.assertEqual(self.d.automerge._get(mid)['round'],1)

    def test_malformed_findings_fail_closed(self):
        # Exercise all four malformed verdicts deliberately. Ordinary re-requests
        # now share a two-pass cap instead of resetting it for each fixture case.
        self.d.automerge.conf['max_rounds'] = 4
        for findings in (None, {}, '', 'none'):
            self.pr(files=('daemon/x.py',))
            mid=self.d.automerge.request(7,owner_approved=True)
            tid=self.d.automerge._get(mid)['review_task']
            db.update(self.conn,tid,session_id='fresh-review',result_json=json.dumps({
                'verdict':'approve','commit':'abc123','findings':findings}))
            self.d.automerge._review_finished(db.get(self.conn,tid),'done')
            self.assertEqual(self.d.automerge._get(mid)['state'],'needs_owner')

    def test_quota_does_not_override_cancellation_or_safety_hold(self):
        for status, hold in [('cancelled',None),('needs_decision','security boundary changed')]:
            self.pr(files=('daemon/x.py',))
            mid=self.d.automerge.request(7,owner_approved=True)
            tid=self.d.automerge._get(mid)['review_task']
            log=self.tmp/f'quota-{tid}.jsonl'
            log.write_text(json.dumps({'type':'rate_limit_event','rate_limit_info':{'status':'rejected','resetsAt':time.time()+3600}}))
            db.update(self.conn,tid,status=status,hold=hold,log_path=str(log),finished_at=time.time())
            self.d.automerge._review_finished(db.get(self.conn,tid),status)
            self.assertEqual(self.d.automerge._get(mid)['state'],'needs_owner')
            self.assertIn('must not restart',self.d.automerge._get(mid)['detail'])

    def test_forced_cancel_is_not_reclassified_as_quota_failure(self):
        self.pr(files=('daemon/x.py',))
        mid=self.d.automerge.request(7,owner_approved=True)
        tid=self.d.automerge._get(mid)['review_task']
        log=self.tmp/'cancel-quota.jsonl'
        log.write_text(json.dumps({'type':'rate_limit_event','rate_limit_info':{'status':'rejected','resetsAt':time.time()+3600}}))
        db.update(self.conn,tid,log_path=str(log))
        self.d.finalize(db.get(self.conn,tid),0,forced='cancelled')
        self.assertEqual(db.get(self.conn,tid)['status'],'cancelled')
        self.assertEqual(self.d.automerge._get(mid)['state'],'needs_owner')

    def test_restart_reconciles_completed_fix_callback(self):
        from echo_daemon.automerge import AutoMerge
        self.pr(files=('daemon/x.py',))
        mid=self.d.automerge.request(7,owner_approved=True)
        tid=self.d.automerge._get(mid)['review_task']
        db.update(self.conn,tid,session_id='fresh-review',status='done',result_json=json.dumps({
            'verdict':'changes_requested','commit':'abc123','findings':['Fix a defect']}))
        self.d.automerge._review_finished(db.get(self.conn,tid),'done')
        m=self.d.automerge._get(mid)
        self.assertEqual(m['state'],'fixing')
        db.update(self.conn,m['fix_task'],status='done',finished_at=time.time())
        fresh=AutoMerge(self.d); fresh.fetch=self.d.automerge.fetch; fresh.changed_files=self.d.automerge.changed_files
        fresh.poll()
        resumed=fresh._get(mid)
        self.assertEqual(resumed['state'],'reviewing')
        self.assertNotEqual(resumed['review_task'],tid)
        fresh.poll()
        self.assertEqual(fresh._get(mid)['review_task'],resumed['review_task'])

    def test_fix_creation_and_merge_link_are_atomic(self):
        self.pr(files=('daemon/x.py',))
        mid=self.d.automerge.request(7,owner_approved=True)
        tid=self.d.automerge._get(mid)['review_task']
        db.update(self.conn,tid,session_id='fresh-review',status='done',result_json=json.dumps({
            'verdict':'changes_requested','commit':'abc123','findings':['Fix a defect']}))
        self.conn.execute("CREATE TRIGGER fail_fix BEFORE UPDATE ON merges WHEN NEW.state='fixing' BEGIN SELECT RAISE(ABORT,'test interruption'); END")
        with self.assertRaises(Exception): self.d.automerge._review_finished(db.get(self.conn,tid),'done')
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE source='automerge-fix'").fetchone()[0],0)
        self.conn.execute('DROP TRIGGER fail_fix')
        self.d.automerge.poll(); self.d.automerge.poll()
        m=self.d.automerge._get(mid)
        self.assertEqual(m['state'],'fixing')
        self.assertIsNotNone(m['fix_task'])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE source='automerge-fix'").fetchone()[0],1)

    def test_restart_reconciles_failed_fix_without_retrying(self):
        self.pr(files=('daemon/x.py',))
        mid=self.d.automerge.request(7,owner_approved=True)
        tid=self.d.automerge._get(mid)['review_task']
        db.update(self.conn,tid,session_id='fresh-review',status='done',result_json=json.dumps({
            'verdict':'changes_requested','commit':'abc123','findings':['Fix a defect']}))
        self.d.automerge._review_finished(db.get(self.conn,tid),'done')
        m=self.d.automerge._get(mid)
        db.update(self.conn,m['fix_task'],status='failed',finished_at=time.time())
        self.d.automerge.poll()
        self.assertEqual(self.d.automerge._get(mid)['state'],'needs_owner')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM review_attempts').fetchone()[0],1)

    def test_quota_preflight_prioritizes_latest_evidence_in_large_history(self):
        empty=self.tmp/'empty.jsonl'; empty.write_text('{}')
        for n in range(101):
            tid=db.create_task(self.conn,objective='old',agent='fake',workspace='ws',profile='read_only',max_attempts=1,timeout_seconds=30)
            db.update(self.conn,tid,status='done',finished_at=time.time()-1000+n,log_path=str(empty))
        tid=db.create_task(self.conn,objective='new rejection',agent='other',workspace='ws',profile='read_only',max_attempts=1,timeout_seconds=30)
        log=self.tmp/'newest-quota.jsonl'
        log.write_text(json.dumps({'type':'rate_limit_event','rate_limit_info':{'status':'rejected','resetsAt':time.time()+3600}}))
        db.update(self.conn,tid,status='failed',finished_at=time.time(),log_path=str(log))
        routing.refresh(self.conn,self.cfg)
        self.assertFalse(routing.availability(self.conn,'other',time.time())[0])

    def test_explicit_decision_reports_survive_final_quota_window(self):
        for status in ('needs_decision','blocked'):
            self.pr(files=('daemon/x.py',))
            mid=self.d.automerge.request(7,owner_approved=True)
            tid=self.d.automerge._get(mid)['review_task']
            report={'status':status,'summary':'Owner input required','questions':['Choose an option']}
            log=self.tmp/f'decision-window-{tid}.jsonl'
            log.write_text(json.dumps({'type':'event_msg','payload':{'type':'token_count',
                'rate_limits':{'primary':{'used_percent':100,'resets_at':time.time()+3600}}}})+'\n'+
                json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'fresh-review',
                            'result':'```echo-report\n'+json.dumps(report)+'\n```'}))
            db.update(self.conn,tid,log_path=str(log))
            self.d.finalize(db.get(self.conn,tid),0)
            task=db.get(self.conn,tid)
            self.assertEqual(task['status'],status)
            self.assertEqual(json.loads(task['result_json'])['questions'],['Choose an option'])
            self.assertEqual(self.d.automerge._get(mid)['state'],'needs_owner')
            self.d.automerge.poll()
            self.assertEqual(self.d.automerge._get(mid)['review_task'],tid)

    def test_recovery_github_outage_is_contained_and_retried(self):
        self.pr(files=('daemon/x.py',))
        mid=self.d.automerge.request(7,owner_approved=True)
        tid=self.d.automerge._get(mid)['review_task']
        db.update(self.conn,tid,session_id='fresh-review',status='done',result_json=json.dumps({
            'verdict':'changes_requested','commit':'abc123','findings':['Fix a defect']}))
        self.d.automerge._review_finished(db.get(self.conn,tid),'done')
        m=self.d.automerge._get(mid); db.update(self.conn,m['fix_task'],status='done',finished_at=time.time())
        self.conn.execute("INSERT INTO merges(pr,branch,title,state,round,created_at,updated_at) VALUES (8,'other','Other','checks',1,?,?)",(time.time(),time.time()))
        progressed=[]
        with patch.object(self.d.automerge,'_try_merge',side_effect=lambda m:progressed.append(m['pr'])):
            with patch.object(self.d.automerge,'pr_info',side_effect=RuntimeError('HTTP 502')):
                self.d.automerge.poll()
            self.assertEqual(self.d.automerge._get(mid)['state'],'fixing')
            self.assertIn(8,progressed)
            self.d.automerge.poll()
            resumed=self.d.automerge._get(mid)
            self.assertEqual(resumed['state'],'reviewing')
            self.d.automerge.poll()
            self.assertEqual(self.d.automerge._get(mid)['review_task'],resumed['review_task'])

    def test_delayed_initial_admission_cannot_bypass_outstanding_fix(self):
        self.pr(files=('daemon/x.py',))
        am = self.d.automerge
        original = am._start_review
        def delayed(snapshot, info=None):
            # Another process admits and completes the first review while the
            # original CLI request is delayed after committing its new lease.
            original(snapshot, info)
            current = am._get(snapshot['id']); tid = current['review_task']
            db.update(self.conn, tid, status='done', session_id='fresh-review',
                      result_json=json.dumps({'verdict':'changes_requested',
                                              'commit':'abc123','findings':['Fix defect']}))
            am._review_finished(db.get(self.conn,tid),'done')
            self.assertEqual(am._get(snapshot['id'])['state'],'fixing')
            original(snapshot, info)
        with patch.object(am, '_start_review', side_effect=delayed):
            mid = am.request(7,owner_approved=True)
        current = am._get(mid)
        self.assertEqual(current['state'],'fixing')
        self.assertEqual(current['round'],1)
        self.assertEqual(db.get(self.conn,current['fix_task'])['status'],'queued')
        original(current)  # Even a current token cannot admit an unfinished fix.
        self.assertEqual(am._get(mid)['state'],'fixing')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM review_attempts').fetchone()[0],1)
        self.assertNotIn('merged',json.loads(self.state.read_text()))
        db.update(self.conn,current['fix_task'],status='done')
        original(am._get(mid))
        self.assertEqual(am._get(mid)['state'],'reviewing')
        self.assertEqual(am._get(mid)['round'],2)

    def test_incomplete_quota_evidence_cannot_shorten_known_reset(self):
        now = time.time(); reset = now + 86400; tids = []
        for index, event in enumerate((
            {'type':'event_msg','payload':{'type':'token_count','rate_limits':
                {'primary':{'used_percent':100,'resets_at':reset}}}},
            {'type':'error','message':"You've hit your usage limit."})):
            tid = db.create_task(self.conn,objective='quota',agent='other',workspace='ws',
                                 profile='read_only',max_attempts=1,timeout_seconds=30)
            log = self.tmp/f'quota-strength-{tid}.jsonl'; log.write_text(json.dumps(event))
            db.update(self.conn,tid,status='failed',finished_at=now-10+index,log_path=str(log))
            tids.append(tid)
        for order in (tids, list(reversed(tids))):
            self.conn.execute('DELETE FROM reviewer_quota')
            self.conn.execute('DELETE FROM reviewer_observations')
            for tid in order: routing.observe(self.conn,db.get(self.conn,tid),self.cfg)
            hold = self.conn.execute('SELECT * FROM reviewer_quota WHERE agent=?',('other',)).fetchone()
            self.assertEqual(hold['blocked_until'],reset)
            self.assertEqual(hold['evidence_task'],tids[0])
            self.assertFalse(routing.availability(self.conn,'other',now+360)[0])
        self.conn.execute('DELETE FROM reviewer_quota')
        self.conn.execute('DELETE FROM reviewer_observations')
        routing.refresh(self.conn,self.cfg)  # Restart/history replay, newest first.
        self.assertFalse(routing.availability(self.conn,'other',now+360)[0])
        proof=json.loads(self.conn.execute('SELECT quota FROM reviewer_observations WHERE task_id=?',(tids[0],)).fetchone()[0])
        self.assertEqual(proof['explicit_reset'],reset)
        weak=json.loads(self.conn.execute('SELECT quota FROM reviewer_observations WHERE task_id=?',(tids[1],)).fetchone()[0])
        self.assertIsNone(weak['explicit_reset'])

    def test_quota_wait_survives_transient_fetch_then_admits_once(self):
        import subprocess
        from echo_daemon.automerge import AutoMerge, ReviewFetchUnavailable
        self.pr(files=('daemon/x.py',)); self.block('fake'); self.block('other')
        am=self.d.automerge; mid=am.request(7,owner_approved=True)
        self.assertEqual(am._get(mid)['state'],'quota_wait')
        info=am.pr_info(7)
        with patch.object(am,'_git',side_effect=subprocess.CalledProcessError(128,['git','fetch'],
                              stderr='fatal: unable to access origin: The requested URL returned error: 503')):
            with self.assertRaises(ReviewFetchUnavailable): AutoMerge.fetch(am,info)
        with patch.object(am,'fetch',side_effect=ReviewFetchUnavailable('temporary network outage')):
            am._last_poll=0; am.poll()
        self.assertEqual(am._get(mid)['state'],'quota_wait')
        self.conn.execute('DELETE FROM reviewer_quota')
        am._last_poll=0; am.poll()
        tid=am._get(mid)['review_task']
        self.assertEqual(am._get(mid)['state'],'reviewing')
        am._last_poll=0; am.poll()
        self.assertEqual(am._get(mid)['review_task'],tid)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM review_attempts').fetchone()[0],1)

    def test_fetch_integrity_and_authentication_failures_still_stop(self):
        import subprocess
        from echo_daemon.automerge import AutoMerge
        self.pr(files=('daemon/x.py',)); am=self.d.automerge; info=am.pr_info(7)
        with patch.object(am,'_git',side_effect=subprocess.CalledProcessError(128,['git','fetch'],
                               stderr='fatal: Authentication failed')):
            with self.assertRaises(subprocess.CalledProcessError): AutoMerge.fetch(am,info)
        with patch.object(am,'fetch',side_effect=RuntimeError('pinned commit missing')):
            mid=am.request(7,owner_approved=True)
        self.assertEqual(am._get(mid)['state'],'needs_owner')
