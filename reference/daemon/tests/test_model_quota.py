"""Model-window regression and upgrade tests; no live state or provider calls."""
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import budget, db, execution, quota, reviewer_routing as routing


class ModelQuotaTests(unittest.TestCase):
    setUpBase = fixtures.DaemonTests.setUp
    def tearDown(self):
        fixtures.DaemonTests.tearDown(self)
        self.conn.close()

    submit = fixtures.DaemonTests.submit

    def setUp(self):
        self.setUpBase()
        self.cfg.raw['execution'] = {'quota_admission': True, 'quota_reset_margin_seconds': 5}
        self.cfg.raw['agents']['fake'].update(kind='claude', model_ids={'art': 'claude-fable-5-2'})
        self.cfg.raw['agents']['alias'] = dict(self.cfg.raw['agents']['fake'])
        self.data = json.loads((Path(__file__).parent/'fixtures/model-quota-369.json').read_text())
        self.now = self.data['now']
        self.reset = self.data['reset']

    def event(self, name=quota.FABLE_WINDOW, reset=None, status='rejected'):
        return {'type': 'rate_limit_event', 'rate_limit_info': {
            'status': status, 'rateLimitType': name, 'resetsAt': reset or self.reset}}

    def logged(self, model='fable', events=None, **kwargs):
        tid = self.submit('quota fixture', model=model, **kwargs)
        path = self.tmp/f'{tid}.jsonl'
        path.write_text('\n'.join(json.dumps(e) for e in (events or [self.data['frames']['364']])))
        db.update(self.conn, tid, log_path=str(path), finished_at=self.now, status='failed')
        return db.get(self.conn, tid)

    def admit(self, model, now=None, **kwargs):
        tid = self.submit('queued', model=model, **kwargs)
        return execution.admission(self.cfg, self.conn, db.get(self.conn, tid), now=now or self.now)

    def record_live_signatures(self, task):
        tracker = budget.Tracker('claude')
        for line in Path(task['log_path']).read_text().splitlines():
            tracker.feed(json.loads(line))
            signature = hashlib.sha256(json.dumps(tracker.quota_windows, sort_keys=True).encode()).hexdigest()
            self.conn.execute('INSERT OR IGNORE INTO live_quota_events VALUES (?,?,?)',
                              (task['id'], task['log_path'], signature))

    def seed_legacy(self):
        task = self.logged()
        self.conn.execute('INSERT INTO reviewer_quota(agent,blocked_until,evidence_task,detail,observed_at) '
                          'VALUES (?,?,?,?,?)', ('fake', self.reset, task['id'], 'provider rate_limit_event: rejected', self.now))
        old_quota = {'until': self.reset, 'detail': 'provider rate_limit_event: rejected', 'rejected': True}
        self.conn.execute('INSERT INTO execution_observations VALUES (?,?,?,?)',
                          (task['id'], task['log_path'], self.now, json.dumps(old_quota)))
        self.conn.execute('INSERT INTO reviewer_observations VALUES (?,?)', (task['id'], json.dumps(old_quota)))
        self.record_live_signatures(task)
        return task

    def test_audit_369_live_366_opus_and_371_sonnet_recover_364_stays_fable(self):
        task = self.logged()
        tracker = budget.Tracker('claude')
        tracker.feed(self.data['frames']['364'])
        execution.live_quota(self.cfg, self.conn, task, tracker.quota_windows, self.now)
        for task_number, model in self.data['waiting_models'].items():
            with self.subTest(task=task_number):
                self.assertTrue(self.admit(model))
        for model in ('fable', 'fable[1m]', 'claude-fable-5-2', 'art', None, 'future-model'):
            self.assertFalse(self.admit(model), model)
        for model in ('opus', 'opus[1m]', 'claude-opus-5-5', 'sonnet', 'haiku'):
            self.assertTrue(self.admit(model, agent='alias'), model)
        self.assertEqual(db.get(self.conn, task['id'])['model'], 'fable')
        self.assertEqual(self.conn.execute('SELECT DISTINCT window FROM reviewer_quota').fetchone()[0], quota.FABLE_WINDOW)

    def test_profile_default_is_used_but_previous_model_is_not(self):
        routing.observe(self.conn, self.logged(), self.cfg)
        self.cfg.raw['profiles']['read_only']['default_model'] = 'opus[1m]'
        self.assertTrue(self.admit(None))
        self.assertFalse(self.admit('fable'))
        self.cfg.raw['profiles']['read_only'].pop('default_model')
        tid = self.submit('unknown CLI default')
        db.update(self.conn, tid, model_used='claude-opus-5-5')
        self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, tid), now=self.now))

    def test_shared_windows_and_unknown_windows_still_block_every_model(self):
        for window in ('five_hour', 'seven_day', 'unrecognized_limit', 'unknown'):
            with self.subTest(window=window):
                self.conn.execute('DELETE FROM reviewer_quota')
                routing.observe(self.conn, self.logged(events=[self.event(window)]), self.cfg)
                for model in ('fable', 'opus', 'sonnet', 'haiku'):
                    self.assertFalse(self.admit(model))

    def test_top_level_window_is_not_lost_when_nested_windows_are_allowed(self):
        event = self.event()
        event['rate_limit_info']['unifiedWindows'] = {'five_hour': {'status': 'allowed', 'resetsAt': self.reset}}
        tracker = budget.Tracker('claude'); tracker.feed(event)
        self.assertEqual(tracker.quota_windows[quota.FABLE_WINDOW]['status'], 'rejected')
        task = self.logged(events=[event])
        proof = routing.observe(self.conn, task, self.cfg)
        self.assertEqual([w['window'] for w in proof['windows']], [quota.FABLE_WINDOW])
        self.assertTrue(self.admit('opus'))
        self.assertFalse(self.admit('fable'))
        event['rate_limit_info'].pop('rateLimitType')
        routing.observe(self.conn, self.logged(events=[event]), self.cfg)
        self.assertFalse(self.admit('opus'))

    def test_aggregate_unlabelled_rejection_uses_nested_window_and_overage_is_not_quota(self):
        event = self.data['frames']['364']
        event['rate_limit_info'].pop('rateLimitType')
        routing.observe(self.conn, self.logged(events=[event]), self.cfg)
        self.assertTrue(self.admit('opus'))
        self.assertIsNone(routing.task_quota(self.logged('opus', [self.data['frames']['365']]), self.cfg))

    def test_terminal_generic_error_with_native_window_keeps_identity_and_prose_is_ignored(self):
        events = [self.event(), {'type': 'result', 'api_error': 'usage_limit_reached'},
                  {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'five_hour rejected'}]}}]
        task = self.logged(events=events)
        proof = routing.observe(self.conn, task, self.cfg)
        self.assertEqual([w['window'] for w in proof['windows']], [quota.FABLE_WINDOW])
        self.assertTrue(self.admit('opus'))
        # A generic rejection following an allowed native frame is unknown/shared.
        routing.observe(self.conn, self.logged(events=[self.event(), self.data['frames']['365'], events[1]]), self.cfg)
        self.assertFalse(self.admit('opus'))

    def test_unknown_reset_backoff_does_not_shorten_known_window(self):
        first = self.logged(events=[self.event('five_hour')])
        routing.observe(self.conn, first, self.cfg)
        event = self.event('five_hour'); event['rate_limit_info'].pop('resetsAt')
        routing.observe(self.conn, self.logged(events=[event]), self.cfg)
        hold = self.conn.execute("SELECT * FROM reviewer_quota WHERE agent='fake'").fetchone()
        self.assertEqual(hold['blocked_until'], self.reset)
        self.assertEqual(hold['evidence_task'], first['id'])
        self.assertFalse(self.admit('opus', now=self.now + 301))

    def test_model_specific_window_does_not_narrow_other_provider_or_account(self):
        self.cfg.raw['agents']['other-account'] = dict(self.cfg.raw['agents']['fake'], quota_scope='other')
        self.cfg.raw['agents']['cx'] = dict(self.cfg.raw['agents']['fake'], kind='codex')
        routing.observe(self.conn, self.logged(), self.cfg)
        self.assertTrue(self.admit('fable', agent='other-account'))
        self.assertTrue(self.admit('fable', agent='cx'))
        routing.observe(self.conn, self.logged('opus', agent='cx'), self.cfg)
        self.assertFalse(self.admit('opus', agent='cx'))

    def test_mixed_windows_use_model_specific_reset_and_scoped_probe_leases(self):
        task = self.logged(events=[self.event(), self.event('five_hour', self.now + 20)])
        routing.observe(self.conn, task, self.cfg)
        self.assertFalse(self.admit('opus', now=self.now + 24))
        probe = self.submit('opus probe', model='opus', agent='alias')
        self.assertTrue(execution.admission(self.cfg, self.conn, db.get(self.conn, probe), reserve=True, now=self.now + 26))
        self.assertFalse(routing.availability(self.conn, 'fake', self.now + 27, self.cfg, 'opus')[0])
        self.assertTrue(routing.availability(self.conn, 'alias', self.now + 27, self.cfg, 'opus', probe)[0])
        self.assertFalse(self.admit('fable', now=self.now + 27))
        db.update(self.conn, probe, log_path='probe', status='running')
        execution.live_quota(self.cfg, self.conn, db.get(self.conn, probe), {}, self.now + 28, accepted=True)
        self.assertTrue(self.admit('sonnet', now=self.now + 29))
        self.assertFalse(self.admit('fable', now=self.now + 29))
        probe = self.submit('fable probe', model='fable')
        self.assertTrue(execution.admission(self.cfg, self.conn, db.get(self.conn, probe), reserve=True, now=self.reset + 6))
        self.assertTrue(self.admit('opus', now=self.reset + 7))
        self.assertFalse(self.admit('fable', now=self.reset + 7))

    def test_terminal_unrelated_window_does_not_retry_an_opus_run(self):
        task = self.logged('opus')
        with patch('echo_daemon.reviewer_routing.time.time', return_value=self.now):
            self.assertFalse(execution.finished(self.cfg, self.conn, task, None, safe=True))
        self.assertEqual(db.get(self.conn, task['id'])['quota_retries'], 0)
        self.assertTrue(self.admit('opus'))
        self.assertFalse(self.admit('fable'))

    def test_upgrade_releases_366_371_only_through_admission_and_is_idempotent(self):
        source = self.seed_legacy()
        ids = [self.submit('waiting ' + str(n), model=model) for n, model in self.data['waiting_models'].items()]
        fable = self.submit('task 364 continuation', model='fable', resume_session='preserved')
        ids.append(fable)
        for tid in ids:
            self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, tid), now=self.now))
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        for tid in ids:
            self.assertEqual(db.get(self.conn, tid)['status'], 'waiting_quota')
            self.assertEqual(db.get(self.conn, tid)['attempts'], 0)
            self.assertEqual(db.get(self.conn, tid)['active_seconds'], 0)
            self.assertEqual(execution.admission(self.cfg, self.conn, db.get(self.conn, tid), now=self.now), tid != fable)
        before = [dict(r) for r in self.conn.execute('SELECT * FROM reviewer_quota')]
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        self.assertEqual(before, [dict(r) for r in self.conn.execute('SELECT * FROM reviewer_quota')])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE kind='quota_reclassified'").fetchone()[0], 1)
        self.assertEqual(db.get(self.conn, fable)['resume_session'], 'preserved')
        self.assertEqual(db.get(self.conn, source['id'])['model'], 'fable')
        # Cached observations cannot re-promote the model hold on refresh/restart.
        with patch('echo_daemon.reviewer_routing.time.time', return_value=self.now):
            routing.refresh(self.conn, self.cfg)
        self.assertTrue(self.admit('opus'))

    def test_upgrade_retains_hidden_shared_live_rejection_and_unknown_cached_evidence(self):
        self.seed_legacy()
        shared = self.logged('opus', events=[self.event('five_hour', self.now + 600), self.data['frames']['365']])
        self.record_live_signatures(shared)
        unknown = self.logged('opus')
        Path(unknown['log_path']).unlink()
        cached = {'until': self.now + 900, 'detail': 'unidentified rejection', 'rejected': True}
        self.conn.execute('INSERT INTO execution_observations VALUES (?,?,?,?)',
                          (unknown['id'], unknown['log_path'], self.now, json.dumps(cached)))
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        rows = {r['window']: r['blocked_until'] for r in self.conn.execute("SELECT * FROM reviewer_quota WHERE agent='fake'")}
        self.assertEqual(rows['five_hour'], self.now + 600)
        self.assertEqual(rows['unknown'], self.now + 900)
        self.assertNotIn('legacy', rows)
        self.assertFalse(self.admit('opus'))

    def test_upgrade_cannot_narrow_without_complete_matching_evidence(self):
        source = self.seed_legacy()
        path = Path(source['log_path'])
        original = path.read_text()
        for content in ('', '{broken', json.dumps(self.event(reset=self.reset - 1))):
            path.write_text(content)
            routing.repair_legacy_holds(self.conn, self.cfg, self.now)
            self.assertTrue(self.conn.execute("SELECT 1 FROM reviewer_quota WHERE window='legacy'").fetchone())
            self.assertFalse(self.admit('opus'))
        path.write_text(original)
        self.conn.execute('INSERT INTO live_quota_events VALUES (?,?,?)', (source['id'], 'missing-log', 'missing'))
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        self.assertFalse(self.admit('opus'))

    def test_upgrade_rollback_and_cancellation_safety(self):
        self.seed_legacy()
        cancelled = self.submit('cancelled', model='opus'); db.request_cancel(self.conn, cancelled)
        held = self.submit('safety hold', model='opus'); db.update(self.conn, held, hold='owner required')
        self.conn.execute("CREATE TRIGGER repair_crash BEFORE DELETE ON reviewer_quota "
                          "WHEN OLD.window='legacy' BEGIN SELECT RAISE(ABORT,'test crash'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM reviewer_quota').fetchone()[0], 1)
        self.conn.execute('DROP TRIGGER repair_crash')
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        for tid in (cancelled, held):
            self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, tid), now=self.now))
        self.assertEqual(db.get(self.conn, cancelled)['status'], 'cancel_requested')
        self.assertEqual(db.get(self.conn, held)['hold'], 'owner required')

    def test_schema_upgrade_preserves_old_row_and_probe_across_reopen(self):
        path = self.tmp/'old.sqlite3'
        c = sqlite3.connect(path)
        c.execute('CREATE TABLE reviewer_quota (agent TEXT PRIMARY KEY, blocked_until REAL NOT NULL, '
                  'evidence_task INTEGER, detail TEXT, observed_at REAL NOT NULL, probe_task INTEGER)')
        c.execute("INSERT INTO reviewer_quota VALUES ('fake',200,364,'old',100,366)")
        c.commit(); c.close()
        for _ in range(2):
            c = db.connect(path)
            row = dict(c.execute('SELECT * FROM reviewer_quota').fetchone())
            self.assertEqual((row['window'], row['blocked_until'], row['probe_task'], row['probe_until']),
                             ('legacy', 200, 366, None))
            c.close()

    def test_review_choice_uses_profile_model_and_mandatory_cross_provider_policy(self):
        routing.observe(self.conn, self.logged(), self.cfg)
        self.cfg.raw['agents']['cx'] = dict(self.cfg.raw['agents']['fake'], kind='codex')
        self.cfg.raw['profiles']['read_only']['default_model'] = 'opus[1m]'
        conf = {'quota_aware_reviews': True, 'reviewer_for': {'cx': 'fake'},
                'same_provider_infrastructure_fallback': True}
        with patch('echo_daemon.reviewer_routing.time.time', return_value=self.now):
            self.assertEqual(routing.choose(self.conn, conf, 'cx', ['wiki/a.md'], True, self.cfg)[:2], ('fake', 'cross_provider'))
            self.cfg.raw['profiles']['read_only']['default_model'] = 'fable'
            self.assertEqual(routing.choose(self.conn, conf, 'cx', ['wiki/a.md'], True, self.cfg)[:2], (None, 'quota_wait'))
            self.assertEqual(routing.choose(self.conn, conf, 'cx', ['daemon/x.py'], True, self.cfg)[:2], ('cx', 'same_provider_fallback'))

    def test_explicit_unknown_reset_after_fable_stays_shared(self):
        error = {'type': 'error', 'error': {'message': 'usage_limit_reached', 'resets_at': self.reset + 100}}
        routing.observe(self.conn, self.logged(events=[self.event(), error]), self.cfg)
        self.assertFalse(self.admit('opus'))
        hold = self.conn.execute("SELECT * FROM reviewer_quota WHERE agent='fake' AND window='unknown'").fetchone()
        self.assertEqual(hold['blocked_until'], self.reset + 100)

    def test_live_source_missing_despite_cached_tail_cannot_narrow_legacy(self):
        self.seed_legacy()
        other = self.logged('opus')
        Path(other['log_path']).unlink()
        cached = {'until': self.now + 600, 'detail': 'tail-only rejection', 'rejected': True}
        self.conn.execute('INSERT INTO execution_observations VALUES (?,?,?,?)',
                          (other['id'], other['log_path'], self.now, json.dumps(cached)))
        self.conn.execute('INSERT INTO live_quota_events VALUES (?,?,?)', (other['id'], other['log_path'], 'older-live'))
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        self.assertTrue(self.conn.execute("SELECT 1 FROM reviewer_quota WHERE window='legacy'").fetchone())
        self.assertFalse(self.admit('opus'))

    def test_scheduler_resumes_opus_followup_and_sonnet_without_switching_fable(self):
        # Keep the historical native fixture unchanged on disk; the real scheduler
        # needs a quota window relative to the clock on the day this test runs.
        now = time.time()
        offset = now - self.now
        self.now = now
        self.reset += offset
        for frame in self.data['frames'].values():
            info = frame['rate_limit_info']
            for window in [info, *info.get('unifiedWindows', {}).values()]:
                if 'resetsAt' in window:
                    window['resetsAt'] += offset
        source = self.seed_legacy()
        db.update(self.conn, source['id'], status='waiting_quota', finished_at=None)
        parent = self.submit('finished parent', model='opus')
        db.update(self.conn, parent, status='done', finished_at=self.now, session_id='parent-session')
        opus = self.submit('normal followup', model='opus', parent_id=parent, depends_on=parent)
        sonnet = self.submit('normal independent task', model='sonnet')
        for tid in (opus, sonnet):
            self.assertFalse(execution.admission(self.cfg, self.conn, db.get(self.conn, tid), now=self.now))
        # Real scheduler + disposable fake CLI: recovery still traverses dependency,
        # lock, budget, prelaunch quota and normal finalization gates.
        for tid in (opus, sonnet):
            finished = fixtures.DaemonTests.run_until(self, tid, limit=10)
            self.assertEqual(finished['status'], 'done')
            self.assertEqual(finished['attempts'], 1)
        self.assertEqual(db.get(self.conn, opus)['resume_session'], 'parent-session')
        self.assertEqual(db.get(self.conn, opus)['model'], 'opus')
        self.assertEqual(db.get(self.conn, sonnet)['model'], 'sonnet')
        fable = db.get(self.conn, source['id'])
        self.assertEqual((fable['status'], fable['model'], fable['attempts']), ('waiting_quota', 'fable', 0))

    def test_terminal_unrelated_window_releases_own_expired_shared_probe(self):
        task = self.logged('opus')
        self.conn.execute("INSERT INTO reviewer_quota(agent,window,blocked_until,observed_at,probe_task,probe_until) "
                          "VALUES ('fake','five_hour',?,?,?,?)", (self.now - 10, self.now - 50, task['id'], self.now + 50))
        with patch('echo_daemon.reviewer_routing.time.time', return_value=self.now):
            execution.finished(self.cfg, self.conn, task, {'status': 'done'}, safe=True)
        self.assertFalse(self.conn.execute("SELECT 1 FROM reviewer_quota WHERE window='five_hour'").fetchone())
        self.assertTrue(self.admit('opus'))
        self.assertFalse(self.admit('fable'))

    def test_owned_probe_cannot_mask_another_applicable_windows_lease(self):
        mine = self.submit('my probe', model='opus')
        other = self.submit('another probe', model='opus', agent='alias')
        for window, owner, reset in (('five_hour', mine, self.now - 1), ('seven_day', other, self.now - 2)):
            self.conn.execute('INSERT INTO reviewer_quota(agent,window,blocked_until,observed_at,probe_task,probe_until) '
                              'VALUES (?,?,?,?,?,?)', ('fake', window, reset, self.now - 10, owner, self.now + 50))
        self.assertFalse(routing.availability(self.conn, 'fake', self.now, self.cfg, 'opus', mine)[0])


    def test_upgrade_missing_whole_live_rejection_keeps_legacy_until_restored(self):
        self.seed_legacy()
        shared = self.logged('opus', events=[self.event('five_hour', self.now + 600),
                                            self.data['frames']['365']])
        self.record_live_signatures(shared)
        original = Path(shared['log_path']).read_text()
        # A later allowed snapshot overwrites the shared rejection in the live
        # window table. The earlier signature is the remaining completeness proof.
        for name, window in self.data['frames']['365']['rate_limit_info']['unifiedWindows'].items():
            self.conn.execute('INSERT INTO provider_windows VALUES (?,?,?,?,?)',
                              (routing.scope(self.cfg, 'fake'), name, json.dumps(window), shared['id'], self.now))
        Path(shared['log_path']).write_text(json.dumps(self.data['frames']['365']) + '\n')
        before = [dict(r) for r in self.conn.execute('SELECT * FROM reviewer_quota')]
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        self.assertEqual(before, [dict(r) for r in self.conn.execute('SELECT * FROM reviewer_quota')])
        self.assertFalse(self.admit('opus'))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE kind='quota_reclassified'").fetchone()[0], 0)
        # Intact control: repair is permitted, but the reconstructed shared limit
        # still blocks Opus through its own reset rather than the Fable reset.
        Path(shared['log_path']).write_text(original)
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        self.assertFalse(self.conn.execute("SELECT 1 FROM reviewer_quota WHERE window='legacy'").fetchone())
        self.assertFalse(self.admit('opus', now=self.now + 604))
        self.assertTrue(self.admit('opus', now=self.now + 606))
        self.assertFalse(self.admit('fable', now=self.now + 606))

    def test_upgrade_verifies_live_signatures_even_for_cached_evidence_source(self):
        source = self.seed_legacy()
        path = Path(source['log_path'])
        original = path.read_text()
        path.write_text(json.dumps(self.event('five_hour', self.now + 600)) + '\n' + original)
        self.record_live_signatures(source)
        path.write_text(original)  # Fable proof and terminal cache still match.
        routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        self.assertTrue(self.conn.execute("SELECT 1 FROM reviewer_quota WHERE window='legacy'").fetchone())
        self.assertFalse(self.admit('opus'))

    def test_upgrade_rechecks_signatures_added_during_reconstruction(self):
        source = self.seed_legacy()
        parse = routing.quota_from_log
        added = False

        def concurrent_observation(*args, **kwargs):
            nonlocal added
            result = parse(*args, **kwargs)
            if not added:
                added = True
                self.conn.execute('INSERT INTO live_quota_events VALUES (?,?,?)',
                                  (source['id'], source['log_path'], '0' * 64))
            return result

        with patch.object(routing, 'quota_from_log', side_effect=concurrent_observation):
            routing.repair_legacy_holds(self.conn, self.cfg, self.now)
        self.assertTrue(added)
        self.assertFalse(self.admit('opus'))
        self.assertTrue(self.conn.execute("SELECT 1 FROM reviewer_quota WHERE window='legacy'").fetchone())

    def test_live_signature_replay_handles_legacy_and_current_cumulative_snapshots(self):
        first = self.event('five_hour', self.now + 600, status='allowed')
        second = self.event()
        second['rate_limit_info']['unifiedWindows'] = {'seven_day': {'status': 'allowed', 'resetsAt': self.reset}}
        source = self.logged(events=[first, second])
        tracker = budget.Tracker('claude')
        legacy = {}
        signatures = {hashlib.sha256(b'{}').hexdigest()}
        for event in (first, second):
            tracker.feed(event)
            info = event['rate_limit_info']
            for name, window in (info.get('unifiedWindows') or {info['rateLimitType']: info}).items():
                legacy[name] = {k: window.get(k) for k in ('status', 'resetsAt', 'utilization')}
            for windows in (legacy, tracker.quota_windows):
                signatures.add(hashlib.sha256(json.dumps(windows, sort_keys=True).encode()).hexdigest())
        observed = routing.quota_from_log(source['log_path'], self.now, complete=True, live_signatures=signatures)
        self.assertEqual([h['window'] for h in observed['windows']], [quota.FABLE_WINDOW])
        with self.assertRaises(ValueError):
            routing.quota_from_log(source['log_path'], self.now, live_signatures=signatures)
        with self.assertRaises(ValueError):
            routing.quota_from_log(source['log_path'], self.now, complete=True, live_signatures=signatures | {'0' * 64})

    def test_scheduler_recovery_after_historical_fixture_reset(self):
        real_time = time.time
        offset = 1796706100 - real_time()
        with patch('time.time', side_effect=lambda: real_time() + offset):
            self.test_scheduler_resumes_opus_followup_and_sonnet_without_switching_fable()

    def test_scheduler_recovery_years_after_historical_fixture_reset(self):
        real_time = time.time
        offset = 1893456000 - real_time()  # January 1, 2030 UTC.
        with patch('time.time', side_effect=lambda: real_time() + offset):
            self.test_scheduler_resumes_opus_followup_and_sonnet_without_switching_fable()


class ModelQuotaReviewTests(unittest.TestCase):
    setUp = fixtures.AutoMergeTests.setUp
    tearDown = fixtures.AutoMergeTests.tearDown
    pr = fixtures.AutoMergeTests.pr

    def test_review_creation_and_queued_recheck_use_actual_model(self):
        # Keep fixture provider/account identities independent.
        self.cfg.raw['agents']['fake']['quota_scope'] = 'author'
        self.cfg.raw['agents']['other'] = dict(self.cfg.raw['agents']['fake'], quota_scope='reviewer')
        self.cfg.raw['profiles']['read_only']['default_model'] = 'opus[1m]'
        self.cfg.raw['execution'] = {'quota_admission': True}
        self.cfg.raw['automerge'].update(quota_aware_reviews=True, reviewer_for={'fake': 'other'})
        self.pr(files=('daemon/x.py',))
        self.conn.execute('INSERT INTO reviewer_quota(agent,window,blocked_until,detail,observed_at) '
                          'VALUES (?,?,?,?,?)', ('other', quota.FABLE_WINDOW, time.time() + 3600, 'Fable only', time.time()))
        mid = self.d.automerge.request(7, owner_approved=True)
        merge = self.d.automerge._get(mid)
        self.assertEqual(merge['state'], 'reviewing')
        task = db.get(self.conn, merge['review_task'])
        self.assertEqual(task['agent'], 'other')
        self.assertIsNone(task['resume_session'])
        self.assertFalse(self.d.automerge.defer_queued_review(task))
        self.assertTrue(execution.admission(self.cfg, self.conn, task))
        hold = self.conn.execute("SELECT * FROM reviewer_quota WHERE agent='other'").fetchone()
        self.assertIsNone(hold['probe_task'])
        # A subsequent explicit Fable selection must be checked before launch.
        db.update(self.conn, task['id'], model='fable')
        self.assertTrue(self.d.automerge.defer_queued_review(db.get(self.conn, task['id'])))
        self.assertEqual(db.get(self.conn, task['id'])['attempts'], 0)
