"""Deployment scope and review retirement must preserve material merge gates."""
import json
import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import test_daemon as fixtures
from echo_daemon import check_policy, config, db, web_check
from echo_daemon.automerge import AutoMerge


class InputPolicyTests(unittest.TestCase):
    def test_bundled_inputs_and_unknown_paths_require_deployment(self):
        for path in ('web/app/page.tsx', 'web/package-lock.json', 'web/next.config.ts',
                     'wiki/log.md', 'wiki/game/changelog.md', '.claude/skills/reviewer/SKILL.md',
                     '.claude/skills',
                     'vercel.json', '.vercelignore', '.github/workflows/build.yml',
                     'package.json', '.npmrc', 'new-shared-package/index.js', 'web',
                     'daemon/../web/app/page.tsx', '/daemon/x.py', 'daemon//x.py'):
            with self.subTest(path=path):
                self.assertTrue(check_policy.web_required([path]))
        self.assertTrue(check_policy.web_required([]))
        self.assertTrue(check_policy.web_required(['daemon/x.py', 'wiki/log.md']))

    def test_only_known_unrelated_paths_are_exempt(self):
        self.assertFalse(check_policy.web_required([
            'daemon/echo_daemon/runner.py', 'daemon/config/echo.toml', 'daemon/tests/test_daemon.py',
            'raw/new.md', 'CLAUDE.md', 'AGENTS.md', '.claude/settings.json', 'qmd-bench-fixture.json']))

    def test_missing_or_malformed_input_policy_fails_closed(self):
        with patch.object(check_policy.INPUTS.__class__, 'read_text', side_effect=OSError('unavailable')):
            with self.assertRaises(OSError):
                check_policy.web_required(['daemon/x.py'])
        for content in ('{}', '{', '{"required_prefixes": "web/"}'):
            with self.subTest(content=content), patch.object(check_policy.INPUTS.__class__, 'read_text', return_value=content):
                with self.assertRaises((ValueError, KeyError)):
                    check_policy.web_required(['daemon/x.py'])

    def test_unconditional_requirements_win_and_names_are_exact(self):
        conf = {'required_checks': ['Vercel', 'claude-review'], 'web_checks': ['Vercel'],
                'retired_checks': ['claude-review']}
        selected = check_policy.select(conf, ['daemon/x.py'])
        self.assertEqual(selected['required'], ['Vercel', 'claude-review'])
        self.assertEqual(selected['ignored'], [])
        self.assertTrue(check_policy.select(conf)['web_required'])

    def test_shipped_policy_inputs_are_boundary_reviewed(self):
        conf = config.load(fixtures.DAEMON / 'config' / 'echo.toml').raw['automerge']
        for path in ('daemon/echo_daemon/check_policy.py', 'daemon/echo_daemon/web_check.py',
                     'web/deployment-inputs.json'):
            self.assertIn(path, conf['boundary_paths'])
        # These are real external inputs traced into the two server routes.
        next_config = (fixtures.DAEMON.parent / 'web/next.config.ts').read_text()
        for path in ('wiki', '.claude/skills'):
            self.assertIn(f'../{path}/**/*', next_config)
            self.assertTrue(check_policy.web_required([f'{path}/example.md']))


class GitHubWebGateTests(unittest.TestCase):
    def test_real_git_diff_covers_all_pr_commits_and_both_rename_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.run(['git', '-C', tmp, '-c', 'user.name=test', '-c',
                                       'user.email=test@example.invalid', *args],
                                      check=True, capture_output=True, text=True).stdout.strip()
            git('init', '-q', '-b', 'main')
            (root / 'web').mkdir()
            (root / 'web/source.ts').write_text('same source\n' * 100)
            git('add', '.'); git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            (root / 'daemon').mkdir()
            git('mv', 'web/source.ts', 'daemon/source.ts')
            git('commit', '-qam', 'move from web')
            # A last-commit-only check would incorrectly skip this PR.
            (root / 'daemon/new\nfile.py').write_text('unrelated')
            git('add', '.'); git('commit', '-qm', 'daemon only')
            head = git('rev-parse', 'HEAD')
            original = subprocess.run
            def in_fixture(args, **kw):
                return original(args, cwd=tmp, **kw)
            with patch.object(web_check.subprocess, 'run', side_effect=in_fixture):
                paths = web_check.changed_paths(base, head)
            self.assertEqual(set(paths), {'web/source.ts', 'daemon/source.ts', 'daemon/new\nfile.py'})
            self.assertTrue(check_policy.web_required(paths))

    def test_invalid_or_missing_git_objects_cannot_exempt_a_pr(self):
        with self.assertRaises(ValueError):
            web_check.changed_paths('main', 'HEAD')
        with patch.object(web_check.subprocess, 'run', side_effect=subprocess.CalledProcessError(128, ['git'])):
            with self.assertRaises(subprocess.CalledProcessError):
                web_check.changed_paths('a'*40, 'b'*40)

    def response(self, statuses):
        return io.StringIO(json.dumps(statuses))

    def test_status_api_uses_latest_exact_context_on_pinned_head(self):
        statuses = [{'context': 'Vercel Preview Comments', 'state': 'success'},
                    {'context': 'Vercel', 'state': 'pending'},
                    {'context': 'Vercel', 'state': 'success'}]
        with patch.object(web_check, 'urlopen', return_value=self.response(statuses)) as get:
            self.assertEqual(web_check.vercel_state('owner/repo', 'b'*40, 'fixture-token'), 'pending')
        request = get.call_args.args[0]
        self.assertIn('/commits/' + 'b'*40 + '/statuses?', request.full_url)
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(request.get_header('Authorization'), 'Bearer fixture-token')

    def test_paginated_status_and_unknown_context_do_not_reuse_another_success(self):
        unrelated = [{'context': 'other', 'state': 'success'}] * 100
        with patch.object(web_check, 'urlopen', side_effect=[self.response(unrelated),
                          self.response([{'context': 'Vercel', 'state': 'failure'}])]) as get:
            self.assertEqual(web_check.vercel_state('owner/repo', 'b'*40, 'token'), 'failure')
            self.assertIn('page=2', get.call_args.args[0].full_url)
        with patch.object(web_check, 'urlopen', return_value=self.response(unrelated[:1])):
            self.assertIsNone(web_check.vercel_state('owner/repo', 'b'*40, 'token'))
        with patch.object(web_check, 'urlopen', return_value=self.response({'error': 'bad response'})):
            with self.assertRaises(ValueError):
                web_check.vercel_state('owner/repo', 'b'*40, 'token')

    def test_non_web_gate_succeeds_without_api_or_wait(self):
        with patch.object(web_check, 'changed_paths', return_value=['daemon/x.py']), \
                patch.object(web_check, 'vercel_state') as status, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(web_check.run('base', 'head', 'repo', ''), 0)
            status.assert_not_called()

    def test_relevant_gate_waits_for_success_and_times_out_closed(self):
        with patch.object(web_check, 'changed_paths', return_value=['wiki/log.md']), \
                patch.object(web_check.time, 'sleep') as sleep, contextlib.redirect_stdout(io.StringIO()):
            for result in ('failure', 'error', 'skipped', 'neutral', None, 'pending'):
                with self.subTest(result=result), patch.object(web_check, 'vercel_state', return_value=result):
                    self.assertEqual(web_check.run('base', 'head', 'repo', 'token', timeout=0), 1)
            sleep.assert_not_called()
            with patch.object(web_check, 'vercel_state', side_effect=[None, 'pending', 'success']):
                self.assertEqual(web_check.run('base', 'head', 'repo', 'token'), 0)
                self.assertEqual(sleep.call_count, 2)

    def test_transient_read_errors_retry_within_budget_auth_errors_fail(self):
        with patch.object(web_check, 'changed_paths', return_value=['web/app/page.tsx']), \
                patch.object(web_check.time, 'sleep'), contextlib.redirect_stdout(io.StringIO()):
            for error in (URLError('offline'), TimeoutError(), HTTPError('url', 503, '', {}, None)):
                with self.subTest(error=type(error).__name__), patch.object(web_check, 'vercel_state',
                                                                          side_effect=[error, 'success']):
                    self.assertEqual(web_check.run('base', 'head', 'repo', 'token'), 0)
            with patch.object(web_check, 'vercel_state', side_effect=HTTPError('url', 401, '', {}, None)):
                with self.assertRaises(HTTPError):
                    web_check.run('base', 'head', 'repo', 'token')

    def test_shipped_gate_has_no_path_filter_or_model_and_keeps_migration_order(self):
        root = fixtures.DAEMON.parent
        workflow = (root / '.github/workflows/web-check.yml').read_text()
        self.assertNotIn('paths:', workflow)
        self.assertNotIn('paths-ignore:', workflow)
        # A group can cancel pending runs even with cancel-in-progress: false.
        # Push then body edit must let both required check runs finish.
        self.assertNotRegex(workflow, r'(?m)^concurrency:')
        self.assertIn('reopened, edited]', workflow)  # retargets still get checked
        self.assertIn('  web-check:', workflow)
        self.assertIn('statuses: read', workflow)
        self.assertIn('persist-credentials: false', workflow)
        self.assertIn('fetch-depth: 0', workflow)
        conf = config.load(fixtures.DAEMON / 'config/echo.toml').raw['automerge']
        self.assertIn('web-check', conf['required_checks'])
        legacy = (root / '.github/workflows/claude-code-review.yml').read_text()
        self.assertIn("if: vars.ECHO_DAEMON_REVIEW_ONLY != 'true'", legacy)
        self.assertTrue((root / '.github/workflows/claude.yml').exists())


class ScopedMergeTests(unittest.TestCase):
    pr = fixtures.AutoMergeTests.pr

    def setUp(self):
        fixtures.AutoMergeTests.setUp(self)
        self.am = self.d.automerge
        self.am.conf.update(required_checks=[], retired_checks=['claude-review'],
                            web_checks=['Vercel'], web_optional_checks=['Vercel Preview Comments'],
                            review_before_authorization=True, recover_check_waits=True)

    def tearDown(self):
        self.conn.close()
        fixtures.AutoMergeTests.tearDown(self)

    def prepare(self, files=('daemon/code.py',), owner=True):
        self.pr(author=False, files=files, checks=())
        return self.am.request(7, author_agent='fake', owner_approved=owner)

    def approve(self, mid):
        m = self.am._get(mid)
        tid = m['review_task']
        db.update(self.conn, tid, status='done', session_id=f'independent-{tid}', result_json=json.dumps({
            'status': 'done', 'verdict': 'approve', 'findings': [], 'commit': m['head_sha']}))
        self.am._review_finished(db.get(self.conn, tid), 'done')
        self.assertEqual(self.am._get(mid)['state'], 'checks')
        return tid

    def change(self, **fields):
        state = json.loads(self.state.read_text())
        state['prs']['7'].update(fields)
        self.state.write_text(json.dumps(state))

    def checks(self, *items):
        self.change(statusCheckRollup=list(items))

    def poll(self, mid):
        self.am._try_merge(self.am._get(mid))
        return self.am._get(mid)

    def assert_unmerged(self):
        self.assertNotIn('merged', json.loads(self.state.read_text()))

    def test_no_check_rollup_does_not_replace_independent_review_or_owner(self):
        mid = self.prepare(owner=False)
        self.assertEqual(self.am._get(mid)['state'], 'reviewing')
        self.am.poll()  # only reviewing: no approved verdict, no merge attempt
        self.assert_unmerged()
        self.approve(mid)
        self.assertEqual(self.poll(mid)['state'], 'authorization')
        self.assert_unmerged()
        self.assertEqual(self.am.request(7, author_agent='fake', owner_approved=True), mid)
        self.assertEqual(self.poll(mid)['state'], 'merged')

    def test_non_web_pr_ignores_only_retired_and_scoped_contexts(self):
        mid = self.prepare()
        tid = self.approve(mid)
        self.checks({'name': 'claude-review', 'conclusion': 'FAILURE'},
                    {'context': 'Vercel', 'state': 'PENDING'},
                    {'name': 'Vercel Preview Comments', 'status': 'IN_PROGRESS'})
        m = self.poll(mid)
        self.assertEqual(m['state'], 'merged')
        self.assertEqual(m['review_task'], tid)
        snapshot = json.loads(m['checks_json'])
        self.assertEqual(len(snapshot['checks']), 3)  # retain raw evidence, even ignored
        self.assertEqual(snapshot['missing_required'], [])
        self.assertEqual(snapshot['check_policy']['required'], [])
        self.assertFalse(snapshot['check_policy']['web_required'])

    def test_shipped_stable_gate_is_required_even_when_vercel_is_irrelevant(self):
        self.am.conf['required_checks'] = ['web-check']
        mid = self.prepare()
        self.approve(mid)
        for conclusion in (None, 'FAILURE', 'NEUTRAL', 'SKIPPED', ''):
            with self.subTest(conclusion=conclusion):
                self.checks(*([] if conclusion is None else [{'name': 'web-check', 'conclusion': conclusion}]))
                self.assertEqual(self.poll(mid)['state'], 'checks')
                self.assert_unmerged()
        self.checks({'name': 'web-check', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'},
                    {'context': 'Vercel', 'state': 'failure'})
        self.assertEqual(self.poll(mid)['state'], 'merged')

    def test_successful_stable_gate_cannot_waive_direct_vercel_for_relevant_diff(self):
        self.am.conf['required_checks'] = ['web-check']
        mid = self.prepare(files=('web/package-lock.json',))
        self.approve(mid)
        self.checks({'name': 'web-check', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'})
        self.assertIn('Missing required GitHub checks: Vercel', self.poll(mid)['detail'])
        self.assert_unmerged()

    def test_push_then_body_edit_checks_both_finish_without_cancellation(self):
        self.am.conf['required_checks'] = ['web-check']
        mid = self.prepare(files=('web/package-lock.json',))
        tid = self.approve(mid)
        push = {'name': 'web-check', 'status': 'IN_PROGRESS', 'conclusion': '',
                'startedAt': '2026-12-04T17:00:00Z'}
        edit = {'name': 'web-check', 'status': 'IN_PROGRESS', 'conclusion': '',
                'startedAt': '2026-12-04T17:00:01Z'}
        vercel = {'context': 'Vercel', 'state': 'SUCCESS'}
        self.checks(push, edit, vercel)
        self.assertEqual(self.poll(mid)['state'], 'checks')
        edit.update(status='COMPLETED', conclusion='SUCCESS')
        self.checks(push, edit, vercel)
        self.assertEqual(self.poll(mid)['state'], 'checks')
        self.assert_unmerged()  # the later run cannot stand in for the running one
        push.update(status='COMPLETED', conclusion='SUCCESS')
        self.checks(push, edit, vercel)
        self.assertEqual(self.poll(mid)['state'], 'merged')
        self.assertEqual(self.am._get(mid)['review_task'], tid)

    def test_superseded_cancelled_check_requires_recovery_despite_newer_success(self):
        self.am.conf['required_checks'] = ['web-check']
        mid = self.prepare()
        tid = self.approve(mid)
        cancelled = {'name': 'web-check', 'status': 'COMPLETED', 'conclusion': 'CANCELLED',
                     'startedAt': '2026-12-04T17:00:00Z'}
        newer = {'name': 'web-check', 'status': 'COMPLETED', 'conclusion': 'SUCCESS',
                 'startedAt': '2026-12-04T17:00:01Z'}
        # Historical cancellations from the old workflow, or explicit manual
        # cancellations, remain blockers. Do not silently discard check evidence.
        for checks in ((cancelled, newer), (newer, cancelled)):
            self.checks(*checks)
            m = self.poll(mid)
            self.assertEqual(m['state'], 'checks')
            self.assertIn('Required checks have not succeeded: web-check', m['detail'])
            self.assertEqual(len(json.loads(m['checks_json'])['checks']), 2)
            self.assert_unmerged()
        cancelled.update(conclusion='SUCCESS')  # owner reran the cancelled run
        self.checks(cancelled, newer)
        self.assertEqual(self.poll(mid)['state'], 'merged')
        self.assertEqual(self.am._get(mid)['review_task'], tid)

    def test_other_checks_still_block_non_web_and_recover_without_review(self):
        mid = self.prepare()
        tid = self.approve(mid)
        for check in ({'name': 'security', 'conclusion': 'FAILURE'},
                      {'name': 'Vercel Security', 'conclusion': 'FAILURE'},
                      {'name': 'unit-tests', 'status': 'IN_PROGRESS'},
                      {'context': 'other-deploy', 'state': 'PENDING'}):
            with self.subTest(check=check):
                self.checks(check)
                self.assertEqual(self.poll(mid)['state'], 'checks')
                self.assert_unmerged()
        self.checks({'name': 'unit-tests', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'})
        self.assertEqual(self.poll(mid)['state'], 'merged')
        self.assertEqual(self.am._get(mid)['review_task'], tid)

    def test_web_missing_pending_failed_skipped_neutral_require_explicit_success(self):
        mid = self.prepare(files=('web/package.json', 'daemon/code.py'))
        tid = self.approve(mid)
        for conclusion in (None, 'PENDING', 'FAILURE', 'ERROR', 'CANCELLED', 'TIMED_OUT',
                           'NEUTRAL', 'SKIPPED', ''):
            with self.subTest(conclusion=conclusion):
                self.checks(*([] if conclusion is None else [{'context': 'Vercel', 'state': conclusion}]))
                m = self.poll(mid)
                self.assertEqual(m['state'], 'checks')
                self.assert_unmerged()
                self.assertEqual(json.loads(m['checks_json'])['check_policy']['required'], ['Vercel'])
        # A daemon restart retains both review and scope behavior.
        fresh = AutoMerge(self.d)
        fresh.fetch, fresh.changed_files = self.am.fetch, self.am.changed_files
        self.am = fresh
        self.checks({'context': 'Vercel', 'state': 'SUCCESS'},
                    {'name': 'claude-review', 'conclusion': 'FAILURE'})
        self.assertEqual(self.poll(mid)['state'], 'merged')
        self.assertEqual(self.am._get(mid)['review_task'], tid)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM review_attempts').fetchone()[0], 1)

    def test_optional_vercel_failure_still_blocks_relevant_changes(self):
        mid = self.prepare(files=('wiki/reference/echo-daemon.md',), owner=False)
        self.approve(mid)
        self.checks({'context': 'Vercel', 'state': 'SUCCESS'},
                    {'name': 'Vercel Preview Comments', 'conclusion': 'FAILURE'})
        self.assertEqual(self.poll(mid)['state'], 'checks')
        self.assert_unmerged()

    def test_exempt_wiki_still_requires_vercel_and_raw_only_does_not(self):
        self.am.conf.update(review_exempt_paths=['wiki/log.md'], review_exempt_new_paths=['raw/'])
        mid = self.prepare(files=('wiki/log.md',), owner=False)
        self.assertIsNone(self.am._get(mid)['review_task'])
        self.assertIn('Missing required', self.poll(mid)['detail'])
        self.checks({'context': 'Vercel', 'state': 'SUCCESS'})
        self.assertEqual(self.poll(mid)['state'], 'merged')
        mid = self.prepare(files=(('raw/source.md', 'A'),), owner=False)
        self.assertIsNone(self.am._get(mid)['review_task'])
        self.assertEqual(self.poll(mid)['state'], 'merged')

    def test_pinned_diff_includes_deletions_rename_source_and_not_pr_files(self):
        for files in ((('web/old.ts', 'D'), ('daemon/old.ts', 'A')),
                      (('.claude/skills/old/SKILL.md', 'D'),), ('wiki/old.md',)):
            with self.subTest(files=files):
                mid = self.prepare(files=files)
                self.change(files=[{'path': 'daemon/unrelated.py'}])
                self.approve(mid)
                self.assertIn('Missing required', self.poll(mid)['detail'])
                self.assert_unmerged()
                self.am._set(self.am._get(mid), state='abandoned')
                # Each independent scenario gets its own review allowance.
                self.conn.execute('DELETE FROM review_attempts')

    def test_new_head_base_or_target_cannot_keep_old_review_or_scope(self):
        for field in ('headRefOid', 'baseRefOid', 'baseRefName'):
            with self.subTest(field=field):
                mid = self.prepare()
                tid = self.approve(mid)
                state = json.loads(self.state.read_text())
                state['changes'] = [['web/app/page.tsx', 'M']]
                state['prs']['7'][field] = 'changed'
                self.state.write_text(json.dumps(state))
                m = self.poll(mid)
                self.assertEqual(m['state'], 'reviewing')
                self.assertNotEqual(m['review_task'], tid)
                self.assertEqual(json.loads(m['checks_json'])['missing_required'], ['Vercel'])
                self.assert_unmerged()
                self.am._set(m, state='abandoned')
                self.conn.execute('DELETE FROM review_attempts')

    def test_scope_read_failure_and_unknown_mergeability_cannot_merge(self):
        mid = self.prepare()
        self.approve(mid)
        with patch.object(self.am, 'changed_files', side_effect=RuntimeError('cannot read pinned diff')):
            with self.assertRaisesRegex(RuntimeError, 'cannot read pinned diff'):
                self.poll(mid)
            self.assert_unmerged()
        with patch.object(self.am, 'changed_files', side_effect=subprocess.CalledProcessError(128, ['git'])), \
                patch.object(self.am, 'fetch', side_effect=RuntimeError('missing pinned object')):
            with self.assertRaisesRegex(RuntimeError, 'missing pinned object'):
                self.poll(mid)
            self.assert_unmerged()
        self.change(mergeable='UNKNOWN')
        self.assertIn('mergeability', self.poll(mid)['detail'])
        self.assert_unmerged()
        self.change(mergeable='CONFLICTING')
        self.assertEqual(self.poll(mid)['state'], 'needs_owner')

    def test_unchanged_poll_uses_local_diff_and_fetches_only_missing_objects(self):
        self.am.conf['required_checks'] = ['web-check']
        mid = self.prepare(owner=False)
        self.approve(mid)
        with patch.object(self.am, 'fetch') as fetch:
            self.poll(mid)
            fetch.assert_not_called()
        with patch.object(self.am, 'changed_files', side_effect=[
                subprocess.CalledProcessError(128, ['git']), [('M', 'daemon/code.py')]]), \
                patch.object(self.am, 'fetch') as fetch:
            self.poll(mid)
            fetch.assert_called_once()
        self.assert_unmerged()

    def test_github_rules_rejection_is_never_bypassed(self):
        mid = self.prepare()
        self.approve(mid)
        original = self.am.gh
        calls = []
        def protected(*args):
            if args[:2] == ('pr', 'merge'):
                calls.append(args)
                raise RuntimeError('GitHub: required status check Vercel is expected')
            return original(*args)
        with patch.object(self.am, 'gh', side_effect=protected):
            self.am.poll()
        self.assertEqual(self.am._get(mid)['state'], 'checks')
        self.assert_unmerged()
        self.assertEqual(len(calls), 1)
        self.assertIn('--match-head-commit', calls[0])
        self.assertNotIn('--admin', calls[0])


if __name__ == '__main__':
    unittest.main()
