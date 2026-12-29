"""Quota fallback is review permission, never merge or restart authorization."""
import json
import time
import unittest
from unittest.mock import patch

import test_review_policy as policy_fixtures
from echo_daemon import db, mcp_server, reviewer_routing as routing


class BoundaryFallbackTests(unittest.TestCase):
    setUp = policy_fixtures.ReviewPolicyTests.setUp
    tearDown = policy_fixtures.ReviewPolicyTests.tearDown
    pr = policy_fixtures.ReviewPolicyTests.pr
    request = policy_fixtures.ReviewPolicyTests.request
    finish = policy_fixtures.ReviewPolicyTests.finish
    change = policy_fixtures.ReviewPolicyTests.change
    restart = policy_fixtures.ReviewPolicyTests.restart
    count = policy_fixtures.ReviewPolicyTests.count

    def enable(self):
        self.cfg.raw['agents']['fake']['quota_scope'] = 'author'
        self.cfg.raw['agents']['other'] = dict(self.cfg.raw['agents']['fake'], quota_scope='reviewer')
        self.am.conf.update(quota_aware_reviews=True, same_provider_infrastructure_fallback=True,
                            same_provider_boundary_fallback=True,
                            same_provider_review_before_authorization=True,
                            reviewer_for={'fake': 'other'}, mandatory_cross_provider_paths=['wiki/', 'raw/'])
        self.conn.execute('INSERT INTO reviewer_quota(agent,blocked_until,evidence_task,detail,observed_at) '
                          'VALUES (?,?,?,?,?)', ('other', time.time()+3600, 184, 'native rejection', time.time()))

    def start(self, **kwargs):
        self.enable()
        self.pr(files=('daemon/config/echo.toml',), **kwargs)
        return self.request()

    def test_boundary_review_is_fresh_pinned_and_stops_for_formal_authorization(self):
        mid = self.start()
        m = self.am._get(mid)
        task = db.get(self.conn, m['review_task'])
        attempt = self.conn.execute('SELECT * FROM review_attempts WHERE task_id=?', (task['id'],)).fetchone()
        self.assertEqual(task['agent'], 'fake')
        self.assertEqual(task['source'], 'automerge-review')
        self.assertIsNone(task['parent_id'])
        self.assertIsNone(task['resume_session'])
        self.assertNotEqual(task['id'], m['author_task'])
        self.assertEqual(attempt['policy'], routing.POLICY)
        self.assertEqual(attempt['selection_reason'], 'same_provider_fallback')
        info = self.am.pr_info(7)
        self.assertEqual((attempt['head_sha'], attempt['base_sha']), (info['headRefOid'], info['baseRefOid']))
        self.assertIn('Review tier: boundary', task['objective'])
        self.assertIn('correlated-error risk remains', task['objective'])
        self.assertIn('fake-session-1', attempt['author_sessions'])
        db.add_note(self.conn, 'PRIVATE_AUTHOR_REASONING', source='fake')
        with patch('echo_daemon.runner.wiki_hits', side_effect=AssertionError('no shared context')):
            prompt = self.d.prompt_for(task, self.cfg.workspace('ws'))
        self.assertNotIn('PRIVATE_AUTHOR_REASONING', prompt)
        self.assertNotIn('Shared knowledge', prompt)
        self.assertEqual(self.request(), mid)  # existing lease, no second review
        self.finish(mid)
        self.am._try_merge(self.am._get(mid))
        m = self.am._get(mid)
        self.assertEqual(m['state'], 'authorization')
        self.assertFalse(m['owner_approved'])
        self.assertNotIn('merged', json.loads(self.state.read_text()))
        # Exercise the existing exact-revision authorization API in a fixture only.
        self.am.authorize(7, m['head_sha'], m['base_ref'], 'fixture-owner', run=mid,
                          review_task=m['review_task'], base_sha=attempt['base_sha'])
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'merged')
        self.assertEqual(self.count(), 1)

    def test_opt_ins_required_and_mixed_wiki_raw_still_wait(self):
        self.enable()
        conf = dict(self.am.conf)
        for key in ('quota_aware_reviews', 'same_provider_infrastructure_fallback',
                    'same_provider_boundary_fallback', 'same_provider_review_before_authorization',
                    'review_before_authorization'):
            with self.subTest(key=key):
                self.assertFalse(routing.fallback_allowed(dict(conf, **{key: False}),
                                                         ['daemon/config/echo.toml'], False))
        self.assertFalse(routing.fallback_allowed(conf, [], True))
        for path in ('wiki/game/overview.md', 'wiki/log.md', 'raw/new.md'):
            for approved in (False, True):
                with self.subTest(path=path, approved=approved):
                    choice = routing.choose(self.conn, conf, 'fake', ['daemon/config/echo.toml', path], approved)
                    self.assertEqual(choice[:2], (None, 'quota_wait'))
        legacy = {k: v for k, v in conf.items() if k not in
                  ('same_provider_boundary_fallback', 'same_provider_review_before_authorization')}
        self.assertFalse(routing.fallback_allowed(legacy, ['daemon/config/echo.toml'], True))
        self.assertFalse(routing.fallback_allowed(legacy, ['daemon/x.py'], False))
        self.assertTrue(routing.fallback_allowed(legacy, ['daemon/x.py'], True))
        self.assertEqual(routing.choose(self.conn, conf, 'unknown', ['daemon/x.py'], True)[:2],
                         (None, 'unknown_author'))

    def test_fallback_disclosure_reaches_all_owner_authorization_surfaces(self):
        mid = self.start()
        tid = self.finish(mid)
        with patch.object(self.am, '_notify') as notify:
            self.am._try_merge(self.am._get(mid))
        m = self.am._get(mid)
        self.assertEqual(m['state'], 'authorization')
        notification = next(call.args[1] for call in notify.call_args_list
                            if 'ready for owner authorization' in call.args[0])
        tools = mcp_server.Tools(self.cfg)
        with patch.object(tools, '_automerge', return_value=self.am), \
                patch.object(self.am, '_git', return_value='daemon/config/echo.toml\n'):
            request = json.loads(tools.authorize_echo_merge(7))
        briefing = json.loads(tools.echo_briefing())['pull_requests'][0]
        for surface in (notification, request['read_to_owner'], briefing['review_routing'],
                        briefing['awaiting_owner_authorization']):
            for fact in ('author provider fake', 'reviewer provider fake',
                         'same-provider quota fallback, no provider diversity',
                         'risk tier: boundary', 'policy: ' + routing.POLICY):
                with self.subTest(surface=surface, fact=fact):
                    self.assertIn(fact, surface)
        self.assertIn(f'task {tid}', request['read_to_owner'])
        confirmation = self.conn.execute('SELECT readback FROM voice_confirmations').fetchone()
        self.assertEqual(confirmation['readback'], request['read_to_owner'])
        self.assertFalse(self.am._get(mid)['owner_approved'])
        self.assertNotIn('merged', json.loads(self.state.read_text()))
        # Exercise the actual 200-character notification rendering boundary without
        # showing a notification. Put routing facts before the potentially long title.
        from echo_daemon.runner import notify as render_notification
        self.cfg.raw['daemon']['notify'] = True
        with patch('echo_daemon.runner.subprocess.run') as run:
            run.return_value.returncode = 0
            self.assertTrue(render_notification(self.cfg, 'Ready', notification))
        script = run.call_args.args[0][2]
        rendered, _ = json.JSONDecoder().raw_decode(script.removeprefix('display notification '))
        self.assertIn(self.am.fallback_disclosure(m), rendered)

    def test_disclosure_uses_recorded_policy_and_tier_after_reuse(self):
        mid = self.start()
        tid = self.finish(mid)
        self.conn.execute('DELETE FROM reviewer_quota')
        self.am._set(self.am._get(mid), state='needs_owner')
        self.restart()
        mid = self.request()
        self.assertEqual(self.am._get(mid)['review_task'], tid)
        original_policy = routing.POLICY
        self.am.conf['boundary_paths'] = []
        with patch.object(routing, 'POLICY', 'future-policy'), \
                patch.object(self.am, '_git', side_effect=AssertionError('use recorded tier')):
            disclosure = self.am.fallback_disclosure(self.am._get(mid))
        self.assertIn('risk tier: boundary', disclosure)
        self.assertIn('policy: ' + original_policy, disclosure)
        self.assertNotIn('future-policy', disclosure)
        # Briefing remains available when automatic merging is disabled.
        self.am.conf['enabled'] = False
        entry = json.loads(mcp_server.Tools(self.cfg).echo_briefing())['pull_requests'][0]
        self.assertEqual(entry['review_routing'], disclosure)

    def test_legacy_disclosure_uses_pinned_diff_or_reports_unknown_tier(self):
        mid = self.start()
        tid = self.finish(mid)
        self.conn.execute("UPDATE events SET detail='{}' WHERE task_id=? AND kind='review_routing'", (tid,))
        m = self.am._get(mid)
        with patch.object(self.am, '_git', return_value='daemon/config/echo.toml\n') as git:
            self.assertIn('risk tier: boundary', self.am.fallback_disclosure(m))
        git.assert_called_once_with('diff', '--name-only', '--no-renames', 'base99...abc123')
        # A rename out of a boundary directory must still disclose boundary risk.
        with patch.object(self.am, '_git', return_value='daemon/config/old.toml\ndaemon/new.py\n') as git:
            readback = mcp_server.Tools._merge_readback(self.conn, self.am, m)
        git.assert_called_once_with('diff', '--name-only', '--no-renames', 'base99...abc123')
        self.assertIn('risk tier: boundary', readback)
        with patch.object(self.am, '_git', return_value='daemon/x.py\n'):
            self.assertIn('risk tier: standard', self.am.fallback_disclosure(m))
        with patch.object(self.am, '_git', side_effect=RuntimeError('objects unavailable')):
            disclosure = self.am.fallback_disclosure(m)
        self.assertIn('same-provider quota fallback, no provider diversity', disclosure)
        self.assertIn('risk tier: unavailable', disclosure)
        self.assertNotIn('risk tier: standard', disclosure)

    def test_cross_provider_and_exempt_reviews_are_not_labelled_as_fallback(self):
        self.enable()
        self.conn.execute('DELETE FROM reviewer_quota')
        self.pr(files=('daemon/config/echo.toml',))
        mid = self.request()
        self.finish(mid)
        for reviewed in (True, False):
            if not reviewed:
                self.am._set(self.am._get(mid), state='abandoned')
                self.pr(author=False, files=('daemon/README.md',))
                mid = self.request()
            with patch.object(self.am, '_notify') as notify:
                self.am._try_merge(self.am._get(mid))
            m = self.am._get(mid)
            self.assertEqual(self.am.fallback_disclosure(m), '')
            readback = mcp_server.Tools._merge_readback(self.conn, self.am, m)
            entry = json.loads(mcp_server.Tools(self.cfg).echo_briefing())['pull_requests'][0]
            self.assertNotIn('review_routing', entry)
            for surface in (readback, str(notify.call_args_list), entry['awaiting_owner_authorization']):
                self.assertNotIn('same-provider quota fallback', surface)
            if not reviewed:
                self.assertIn('No independent review ran', readback)

    def test_preferred_recovery_reuses_approval_across_restart_and_rerequest(self):
        mid = self.start()
        tid = self.finish(mid)
        self.conn.execute('DELETE FROM reviewer_quota')
        self.am._set(self.am._get(mid), state='needs_owner')
        self.restart()
        mid = self.request()
        self.assertEqual(self.am._get(mid)['review_task'], tid)
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'authorization')
        self.assertEqual(self.count(), 1)

    def test_preferred_available_or_probe_lease_does_not_trigger_fallback(self):
        self.enable()
        self.conn.execute('DELETE FROM reviewer_quota')
        self.assertEqual(routing.choose(self.conn, self.am.conf, 'fake', ['daemon/config/x'], False)[:2],
                         ('other', 'cross_provider'))
        probe = db.create_task(self.conn, objective='probe', agent='other', workspace='ws',
                               profile='read_only', max_attempts=1, timeout_seconds=60)
        self.conn.execute('INSERT INTO reviewer_quota(agent,blocked_until,detail,observed_at,probe_task,probe_until) '
                          'VALUES (?,?,?,?,?,?)', ('other', time.time()-1, 'old rejection', time.time()-100,
                                                 probe, time.time()+60))
        self.assertEqual(routing.choose(self.conn, self.am.conf, 'fake', ['daemon/config/x'], False)[:2],
                         (None, 'quota_wait'))

    def test_both_exhausted_wait_without_review_round(self):
        self.enable()
        self.conn.execute('INSERT INTO reviewer_quota(agent,blocked_until,detail,observed_at) VALUES (?,?,?,?)',
                          ('fake', time.time()+3600, 'native rejection', time.time()))
        self.pr(files=('daemon/config/echo.toml',))
        mid = self.request()
        self.assertEqual(self.am._get(mid)['state'], 'quota_wait')
        self.assertEqual(self.am._rounds(7), (0, 2))
        self.assertEqual(self.count(), 0)

    def test_policy_revocation_blocks_active_approval_before_merge(self):
        mid = self.start()
        self.finish(mid)
        self.am._set(self.am._get(mid), owner_approved=True)
        self.am.conf['same_provider_boundary_fallback'] = False
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'quota_wait')
        self.assertNotIn('merged', json.loads(self.state.read_text()))

    def test_old_policy_or_invalid_quota_snapshot_cannot_bootstrap_boundary(self):
        mid = self.start()
        tid = self.finish(mid)
        m, info = self.am._get(mid), self.am.pr_info(7)
        attempt = self.conn.execute('SELECT * FROM review_attempts WHERE task_id=?', (tid,)).fetchone()
        self.conn.execute('UPDATE review_attempts SET policy=? WHERE task_id=?',
                          ('infrastructure-quota-fallback-v1', tid))
        self.assertIsNone(self.am._reusable_approval(m, info, ['daemon/config/echo.toml']))
        self.conn.execute('UPDATE review_attempts SET policy=? WHERE task_id=?', (routing.POLICY, tid))
        for evidence in ('{}', '[]', 'null', 'invalid', json.dumps({'other': {'blocked_until': 0, 'detail': 'old'}})):
            with self.subTest(evidence=evidence):
                self.conn.execute('UPDATE review_attempts SET quota_evidence=? WHERE task_id=?', (evidence, tid))
                self.assertIsNone(self.am._reusable_approval(m, info, ['daemon/config/echo.toml']))
        self.conn.execute('UPDATE review_attempts SET quota_evidence=? WHERE task_id=?',
                          (attempt['quota_evidence'], tid))
        self.assertEqual(self.am._reusable_approval(m, info, ['daemon/config/echo.toml']), tid)

    def test_changed_head_base_target_require_new_review_and_drop_authorization(self):
        mid = self.start()
        self.finish(mid)
        m, info = self.am._get(mid), self.am.pr_info(7)
        for field in ('headRefOid', 'baseRefOid', 'baseRefName'):
            with self.subTest(field=field):
                self.assertIsNone(self.am._reusable_approval(m, dict(info, **{field: 'changed'}),
                                                           ['daemon/config/echo.toml']))
        self.am._try_merge(m)
        m = self.am._get(mid)
        self.am.authorize(7, m['head_sha'], m['base_ref'], 'fixture-owner', run=mid,
                          review_task=m['review_task'], base_sha=info['baseRefOid'])
        self.change(baseRefOid='changed-base')
        self.am._try_merge(self.am._get(mid))
        m = self.am._get(mid)
        self.assertEqual(m['state'], 'reviewing')
        self.assertFalse(m['owner_approved'])
        self.assertIsNone(m['authorized_head'])
        self.assertEqual(self.count(), 2)
        self.assertNotIn('merged', json.loads(self.state.read_text()))

    def test_checks_still_block_authorized_fallback(self):
        mid = self.start(checks=('FAILURE',))
        self.finish(mid)
        self.am._set(self.am._get(mid), owner_approved=True)
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'needs_owner')
        self.assertIn('GitHub checks failed', self.am._get(mid)['detail'])
        self.assertNotIn('merged', json.loads(self.state.read_text()))

    def test_author_session_and_hold_are_rejected(self):
        mid = self.start()
        m = self.am._get(mid)
        tid = m['review_task']
        db.update(self.conn, tid, status='done', session_id='fake-session-1',
                  result_json=json.dumps({'verdict': 'approve', 'commit': m['head_sha'], 'findings': []}))
        self.am._review_finished(db.get(self.conn, tid), 'done')
        self.assertIn('not independent', self.am._get(mid)['detail'])
        self.assertNotIn('merged', json.loads(self.state.read_text()))

    def test_shipped_policy_preserves_boundary_tier(self):
        from echo_daemon.config import load
        from pathlib import Path
        conf = load(Path(__file__).parents[1] / 'config/echo.toml').raw['automerge']
        self.assertTrue(conf['same_provider_boundary_fallback'])
        self.assertTrue(conf['same_provider_review_before_authorization'])
        self.am.conf = conf
        for path in ('daemon/echo_daemon/automerge.py', 'daemon/echo_daemon/reviewer_routing.py',
                     'daemon/config/echo.toml', 'CLAUDE.md', '.claude/skills/reviewer/SKILL.md'):
            self.assertEqual(self.am._tier([path]), 'boundary')
            self.assertFalse(self.am._review_exempt([('M', path)]))
            self.assertTrue(routing.fallback_allowed(conf, [path], False))
