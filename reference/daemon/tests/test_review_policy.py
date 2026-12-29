"""Review simplification keeps independent evidence and release gates intact."""
import json
import time
import unittest
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import config, db, reviewer_routing
from echo_daemon.automerge import AutoMerge


class ReviewPolicyTests(unittest.TestCase):
    pr = fixtures.AutoMergeTests.pr

    def tearDown(self):
        self.conn.close()
        fixtures.AutoMergeTests.tearDown(self)

    def setUp(self):
        fixtures.AutoMergeTests.setUp(self)
        self.am = self.d.automerge
        self.am.conf.update(review_before_authorization=True,
                            review_exempt_paths=['wiki/log.md', 'daemon/*.md', 'daemon/tests/*'],
                            review_exempt_new_paths=['raw/'], boundary_paths=['daemon/config/', '.github/'])

    def request(self, **kw):
        return self.am.request(7, author_agent='fake', **kw)

    def finish(self, mid, verdict='approve', **report):
        m = self.am._get(mid)
        tid = m['review_task']
        result = dict(status='done', verdict=verdict, commit=m['head_sha'],
                      findings=[] if verdict == 'approve' else ['lost work'], **report)
        db.update(self.conn, tid, status='done', session_id=f'reviewer-{tid}',
                  result_json=json.dumps(result))
        self.am._review_finished(db.get(self.conn, tid), 'done')
        return tid

    def change(self, **fields):
        state = json.loads(self.state.read_text())
        state['prs']['7'].update(fields)
        self.state.write_text(json.dumps(state))

    def restart(self):
        fresh = AutoMerge(self.d)
        fresh.fetch, fresh.changed_files = self.am.fetch, self.am.changed_files
        self.am = fresh

    def count(self):
        return self.conn.execute('SELECT COUNT(*) FROM review_attempts').fetchone()[0]

    def test_exemption_requires_only_allowlisted_adds_or_modifications(self):
        self.assertTrue(self.am._review_exempt([('M','wiki/log.md'), ('A','raw/new.md')]))
        for changes in ([], [('M','raw/old.md')], [('D','wiki/log.md')], [('T','wiki/log.md')],
                        [('R','wiki/log.md')], [('M','wiki/game/features.md')],
                        [('M','wiki/log.md'), ('M','daemon/code.py')]):
            with self.subTest(changes=changes):
                self.assertFalse(self.am._review_exempt(changes))
        self.am.conf['boundary_paths'].append('daemon/tests/')
        self.assertFalse(self.am._review_exempt([('A','daemon/tests/x.py')]))

    def test_exempt_wiki_merges_without_a_review_but_requires_checks(self):
        self.pr(author=False, files=('wiki/log.md', ('raw/new.md','A')), checks=())
        self.am.conf.update(required_checks=['review'], recover_check_waits=True)
        mid = self.request()
        self.assertEqual(self.am._get(mid)['state'], 'checks')
        self.assertEqual(self.count(), 0)
        self.am._try_merge(self.am._get(mid))
        self.assertIn('Missing required', self.am._get(mid)['detail'])
        self.change(statusCheckRollup=[{'name':'review','conclusion':'SUCCESS','status':'COMPLETED'}])
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'merged')
        self.assertTrue(any('tier A' in n['text'] for n in db.recent_notes(self.conn)))
        self.assertEqual(len(self.fetched),3)  # admission plus one fetch per merge check

    def test_exempt_infrastructure_still_waits_for_owner(self):
        self.pr(author=False, files=('daemon/README.md',))
        mid = self.request()
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'authorization')
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.request(owner_approved=True), mid)
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'merged')

    def test_exemption_rechecks_base_and_policy(self):
        self.pr(author=False, files=('wiki/log.md',))
        mid = self.request()
        self.change(baseRefOid='new-base')
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(json.loads(self.am._get(mid)['checks_json'])['base'], 'new-base')
        self.assertNotIn('merged', json.loads(self.state.read_text()))
        self.am.conf['review_exempt_paths'] = []
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'reviewing')

    def test_mixed_and_modified_raw_get_review(self):
        for files in (('wiki/log.md','wiki/a.md'), (('raw/old.md','M'),)):
            self.pr(author=False, files=files)
            mid = self.request(owner_approved=True)
            self.assertEqual(self.am._get(mid)['state'], 'reviewing')
            self.am._set(self.am._get(mid), state='abandoned')

    def test_cap_survives_rerequest_restart_and_one_extra_round(self):
        self.pr(author=False)
        for n in (1,2):
            mid = self.request()
            self.finish(mid, 'changes_requested')
            self.assertEqual(self.am._get(mid)['state'], 'needs_owner')
            self.assertEqual(self.am._get(mid)['round'], n)
        self.restart()
        mid = self.request()
        self.assertEqual(self.count(), 2)
        self.assertIn('2 review rounds', self.am._get(mid)['detail'])
        self.assertIn('lost work', self.am._get(mid)['detail'])
        mid = self.request(extra_round=True)
        self.assertEqual(self.am._get(mid)['round'], 3)
        self.assertEqual(self.request(extra_round=True), mid)  # active lease grants nothing twice
        self.finish(mid, 'changes_requested')
        mid = self.request()
        self.assertEqual(self.count(), 3)
        self.assertEqual(self.am._rounds(7), (3,3))
        self.assertEqual(self.am._get(mid)['state'], 'needs_owner')
        self.assertFalse(self.am._get(mid)['owner_approved'])

    def test_quota_deferrals_consume_no_rounds(self):
        self.pr(author=False)
        mid = self.request()
        tid = self.am._get(mid)['review_task']
        self.conn.execute("UPDATE review_attempts SET status='quota_deferred' WHERE task_id=?", (tid,))
        self.am._set(self.am._get(mid), state='needs_owner')
        mid = self.request()
        self.assertEqual(self.am._get(mid)['round'], 1)
        self.assertEqual(self.am._rounds(7), (0,2))

    def test_approval_reused_after_failed_check_and_restart(self):
        self.pr(author=False, checks=('FAILURE',))
        mid = self.request()
        tid = self.finish(mid)
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'needs_owner')
        self.restart()
        mid = self.request()
        self.assertEqual(self.am._get(mid)['review_task'], tid)
        self.assertEqual(self.am._get(mid)['state'], 'checks')
        self.assertEqual(self.count(), 1)
        self.assertTrue(any(e['kind']=='review_reused' for e in db.events_for(self.conn,tid)))
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'needs_owner')
        self.change(statusCheckRollup=[{'name':'review','conclusion':'SUCCESS'}])
        mid = self.request()
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'merged')
        self.assertEqual(self.count(), 1)

    def test_changed_head_base_or_target_cannot_reuse_approval(self):
        self.pr(author=False)
        mid = self.request()
        self.finish(mid)
        original = self.am.pr_info(7)
        for field in ('headRefOid','baseRefOid','baseRefName'):
            info = dict(original, **{field:'changed'})
            self.assertIsNone(self.am._reusable_approval(self.am._get(mid), info, ['wiki/a.md']))
        self.am._set(self.am._get(mid), state='needs_owner')
        self.change(headRefOid='def456')
        mid = self.request()
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.am._get(mid)['state'], 'reviewing')

    def test_author_or_provenance_changes_cannot_reuse_approval(self):
        self.pr(author=False)
        mid = self.request()
        tid = self.finish(mid)
        m, info = self.am._get(mid), self.am.pr_info(7)
        for field, value in (('hold','safety stop'), ('session_id','different'), ('parent_id',tid),
                             ('agent','other'), ('status','cancelled')):
            old = db.get(self.conn,tid)[field]
            db.update(self.conn,tid,**{field:value})
            self.assertIsNone(self.am._reusable_approval(m,info,['wiki/a.md']))
            db.update(self.conn,tid,**{field:old})
        self.am._set(m, author_agent='unknown')
        self.assertIsNone(self.am._reusable_approval(self.am._get(mid),info,['wiki/a.md']))

    def test_later_rejection_does_not_resurrect_older_approval(self):
        self.pr(author=False)
        mid = self.request()
        self.finish(mid)
        self.am._set(self.am._get(mid), state='needs_owner')
        # Seed another independently completed verdict of these inputs.
        with patch.object(self.am, '_reusable_approval', return_value=None):
            mid = self.request()
        self.finish(mid, 'changes_requested')
        mid = self.request()
        self.assertEqual(self.am._get(mid)['state'], 'needs_owner')
        self.assertEqual(self.count(), 2)

    def test_retargeted_lifecycle_cannot_relabel_an_older_approval(self):
        self.pr(author=False)
        mid = self.request()
        tid = self.finish(mid)
        # The same lifecycle later starts a review of a different target branch.
        self.change(baseRefName='release')
        self.am._try_merge(self.am._get(mid))
        self.assertNotEqual(self.am._get(mid)['review_task'], tid)
        self.am._set(self.am._get(mid), state='needs_owner')
        mid = self.request()
        self.assertEqual(self.am._get(mid)['state'],'reviewing')
        self.assertNotEqual(self.am._get(mid)['review_task'],tid)

    def test_fallback_reuse_respects_current_boundary_and_authorization(self):
        self.cfg.raw['agents']['fake']['quota_scope'] = 'author'
        self.cfg.raw['agents']['other'] = dict(self.cfg.raw['agents']['fake'],quota_scope='reviewer')
        self.am.conf.update(quota_aware_reviews=True,same_provider_infrastructure_fallback=True,
                            reviewer_for={'fake':'other'})
        self.conn.execute('INSERT INTO reviewer_quota(agent,blocked_until,detail,observed_at) VALUES (?,?,?,?)',
                          ('other',time.time()+3600,'verified rejection',time.time()))
        self.pr(author=False,files=('daemon/budget.py',))
        mid = self.request(owner_approved=True)
        tid = self.finish(mid)
        m, info = self.am._get(mid), self.am.pr_info(7)
        self.conn.execute('DELETE FROM reviewer_quota')  # recovery should not cause a duplicate review
        self.assertEqual(self.am._reusable_approval(m,info,['daemon/budget.py']),tid)
        self.assertIsNone(self.am._reusable_approval(m,info,['daemon/config/echo.toml']))
        self.assertIsNone(self.am._reusable_approval(m,info,['wiki/a.md']))
        self.am.conf['quota_aware_reviews'] = False
        self.assertIsNone(self.am._reusable_approval(m,info,['daemon/budget.py']))
        self.am.conf['quota_aware_reviews'] = True
        self.am._set(m,owner_approved=False)
        self.assertIsNone(self.am._reusable_approval(self.am._get(mid),info,['daemon/budget.py']))

    def test_legacy_approval_reused_only_while_its_target_is_unambiguous(self):
        self.pr(author=False)
        mid = self.request()
        tid = self.finish(mid)
        self.conn.execute("UPDATE events SET detail='{}' WHERE task_id=? AND kind='review_routing'",(tid,))
        m,info = self.am._get(mid),self.am.pr_info(7)
        self.assertEqual(self.am._reusable_approval(m,info,['wiki/a.md']),tid)
        self.am._set(m,review_task=None)
        self.assertIsNone(self.am._reusable_approval(self.am._get(mid),info,['wiki/a.md']))

    def test_cli_extra_round_is_explicit_and_does_not_approve_merge(self):
        import contextlib
        import io
        from echo_daemon import cli
        # Exercise parsing/forwarding with the fixture config and database only.
        self.pr(author=False)
        with patch.object(cli,'cmd_automerge') as command:
            cli.main(['--config',str(self.cfg.path),'automerge','7','--extra-round','--author','fake'])
            command.call_args.args[1].close()
            args=command.call_args.args[2]
            self.assertTrue(args.extra_round)
            self.assertFalse(args.owner_approved)
        mid=self.request()
        with patch.object(AutoMerge,'request',return_value=mid) as request, contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_automerge(self.cfg,self.conn,args)
        request.assert_called_once_with(7,owner_approved=False,source='cli',author_agent='fake',extra_round=True)

    def test_nonblocking_notes_are_idempotent_and_do_not_block(self):
        self.pr(author=False)
        mid = self.request()
        tid = self.finish(mid, non_blocking=['style nit'])
        self.am._record_findings(self.am._get(mid),db.get(self.conn,tid),
                                {'verdict':'approve','findings':[], 'non_blocking':['style nit']})
        self.assertEqual(sum('style nit' in n['text'] for n in db.recent_notes(self.conn)),1)
        self.am._try_merge(self.am._get(mid))
        self.assertEqual(self.am._get(mid)['state'], 'merged')

    def test_rejected_review_keeps_nonblocking_notes_out_of_fix(self):
        author = self.pr()
        mid = self.request()
        self.finish(mid, 'changes_requested', non_blocking=['style nit'])
        m = self.am._get(mid)
        self.assertEqual(m['state'],'fixing')
        fix = db.get(self.conn,m['fix_task'])
        self.assertEqual(fix['parent_id'],author)
        self.assertIn('lost work',fix['objective'])
        self.assertNotIn('style nit',fix['objective'])
        self.assertTrue(any('style nit' in n['text'] for n in db.recent_notes(self.conn)))

    def test_prompts_full_then_verify_and_boundary_tier(self):
        self.pr(author=False, files=('daemon/config/echo.toml',))
        mid = self.request()
        first = db.get(self.conn,self.am._get(mid)['review_task'])['objective']
        self.assertIn('full review pass', first)
        self.assertIn('Review tier: boundary', first)
        self.finish(mid,'changes_requested')
        mid = self.request()
        second = db.get(self.conn,self.am._get(mid)['review_task'])['objective']
        self.assertIn('verification pass',second)
        self.assertIn('fix introduced it or it is a data-loss or security defect',second)
        self.assertNotIn('new defects always remain admissible',second)
        self.assertIn('lost work',second)

    def test_invalid_first_verdict_does_not_narrow_the_next_review(self):
        self.pr(author=False)
        mid = self.request()
        tid = self.am._get(mid)['review_task']
        db.update(self.conn,tid,status='done',session_id='fresh-review',result_json=json.dumps(
            {'status':'done','verdict':'approve','commit':'abc123','findings':'none'}))
        self.am._review_finished(db.get(self.conn,tid),'done')
        self.assertEqual(self.am._get(mid)['state'],'needs_owner')
        mid = self.request()
        second=db.get(self.conn,self.am._get(mid)['review_task'])['objective']
        self.assertIn('full review pass',second)
        self.assertNotIn('verification pass',second)

    def test_shipped_policy_retains_required_checks_and_interpretive_review(self):
        conf = config.load(fixtures.DAEMON/'config'/'echo.toml').raw['automerge']
        self.assertEqual(conf['required_checks'], ['web-check'])
        self.assertEqual(conf['web_checks'], ['Vercel'])
        self.assertEqual(conf['retired_checks'], ['claude-review'])
        self.am.conf = conf
        for path in ('wiki/game/overview.md','wiki/game/current-state.md','wiki/game/features.md',
                     'wiki/game/visual-identity.md'):
            self.assertFalse(self.am._review_exempt([('M',path)]))
        for path in ('daemon/echo_daemon/automerge.py','daemon/config/echo.toml','CLAUDE.md'):
            self.assertEqual(self.am._tier([path]),'boundary')

    def test_boundary_waits_for_cross_provider_quota_standard_can_fallback(self):
        self.am.conf.update(quota_aware_reviews=True,same_provider_infrastructure_fallback=True,
                            reviewer_for={'fake':'other'})
        self.conn.execute('INSERT INTO reviewer_quota(agent,blocked_until,detail,observed_at) VALUES (?,?,?,?)',
                          ('other',time.time()+3600,'verified rejection',time.time()))
        for files, expected in ((['daemon/config/echo.toml'], (None,'quota_wait')),
                                (['daemon/budget.py'],('fake','same_provider_fallback'))):
            reviewer, reason, _ = reviewer_routing.choose(self.conn,self.am.conf,'fake',files,True)
            self.assertEqual((reviewer,reason),expected)
