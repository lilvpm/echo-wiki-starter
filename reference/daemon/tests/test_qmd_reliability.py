import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from echo_daemon import context, qmd_health as q, qmd_recovery, wiki_mirror


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        context._HIT_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wiki = self.root / 'wiki'
        self.wiki.mkdir()
        (self.wiki / 'a.md').write_text('hello')
        self.cfg = types.SimpleNamespace(state_dir=self.root / 'state',
            raw={'context': {'qmd': '/fake/qmd', 'collection': 'echo-wiki', 'wiki_dir': str(self.wiki)}},
            child_env=lambda: {})

    def helper(self, cfg, action, *args):
        if action == 'identity':
            return {'model': 'one'}
        if action == 'verify':
            return {'ok': True, 'chunks': 1, 'missing': 0}
        return {'ok': True}

    def test_failed_exit_zero_coverage_retries_without_revision_change(self):
        def helper(cfg, action, *args):
            if action == 'verify':
                return {'ok': False, 'missing': 1}
            return self.helper(cfg, action, *args)
        ok = subprocess.CompletedProcess([], 0, '', '')
        with patch.object(q, 'helper', side_effect=helper), patch.object(q, 'run', return_value=ok):
            with self.assertRaises(RuntimeError):
                q.reindex(self.cfg, 'sha')
        failed = q.health(self.cfg)
        self.assertEqual(failed['status'], 'degraded')
        self.assertNotIn('generation', failed)
        failed['next_retry'] = 0
        q.save(self.cfg, failed)
        with patch.object(q, 'helper', side_effect=self.helper), patch.object(q, 'run', return_value=ok):
            q.reindex(self.cfg, 'sha')
        self.assertEqual(q.health(self.cfg)['status'], 'healthy')
        self.assertEqual(q.health(self.cfg)['attempts'], 2)

    def test_failed_candidate_preserves_complete_and_backoff(self):
        q.save(self.cfg, {'status': 'healthy', 'generation': 'old', 'completed_revision': 'old'})
        with patch.object(q, 'helper', side_effect=self.helper), patch.object(q, 'run', side_effect=subprocess.TimeoutExpired('qmd', 900)):
            with self.assertRaises(subprocess.TimeoutExpired):
                q.reindex(self.cfg, 'new')
        state = q.health(self.cfg)
        self.assertEqual(state['generation'], 'old')
        with patch.object(q, 'helper') as helper:
            q.reindex(self.cfg, 'new')
            helper.assert_not_called()
        self.assertIn('/old/index.sqlite', q.search_env(self.cfg)['INDEX_PATH'])

    def test_identity_failure_visible_and_retryable(self):
        with patch.object(q, 'helper', side_effect=RuntimeError('missing model')):
            with self.assertRaises(RuntimeError):
                q.reindex(self.cfg, 'sha')
        self.assertIn('missing model', q.health(self.cfg)['error'])
        self.assertGreater(q.health(self.cfg)['next_retry'], 0)

    def test_source_changes_during_build_are_not_promoted(self):
        def run(*args, **kw):
            if 'INDEX_PATH' in kw['env']:
                (self.wiki / 'a.md').write_text('changed')
            return subprocess.CompletedProcess([], 0, '', '')
        with patch.object(q, 'helper', side_effect=self.helper), patch.object(q, 'run', side_effect=run):
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                q.reindex(self.cfg, 'sha')
        self.assertNotIn('generation', q.health(self.cfg))

    def test_search_fallback_and_unavailable_differ_from_empty(self):
        outputs = [subprocess.CompletedProcess([], 0, '[]', 'Embedding error: failed to create context'),
                   subprocess.CompletedProcess([], 0, '[]', '')]
        with patch.object(q, 'run', side_effect=outputs):
            hits = context.wiki_hits(self.cfg, 'query')
        self.assertEqual(hits, [])
        self.assertTrue(hits.health['available'])
        self.assertEqual(hits.health['mode'], 'bm25')
        self.assertTrue(hits.health['errors'])
        with patch.object(q, 'run', side_effect=OSError('unavailable')):
            hits = context.wiki_hits(self.cfg, 'query')
        self.assertFalse(hits.health['available'])

    def test_slow_hybrid_falls_back_to_the_requests_keywords_and_is_bounded(self):
        """Audit #484: retrieval is bounded and optional; a long request still finds pages."""
        self.cfg.raw['context'].update(hybrid_timeout_seconds=30, keyword_timeout_seconds=15)
        page = lambda slug, score: {'file': f'qmd://echo-wiki/{slug}.md', 'title': slug, 'score': score, 'snippet': ''}
        calls = []
        def run(cmd, **kw):
            calls.append((cmd[1], cmd[2], kw['timeout']))
            if cmd[1] == 'query':
                raise subprocess.TimeoutExpired(cmd, kw['timeout'])
            found = {'matchmaking': [page('game/social', 0.9)], 'battle': [page('game/social', 0.5), page('game/pvp', 0.7)]}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(found.get(cmd[2], [])), '')
        with patch.object(q, 'run', side_effect=run):
            hits = context.wiki_hits(self.cfg, 'Investigate the remaining Open Battle matchmaking reliability problem')
        self.assertEqual(calls[0][::2], ('query', 30.0))
        self.assertEqual([h['slug'] for h in hits], ['game/social', 'game/pvp'])
        self.assertEqual(hits.health['mode'], 'bm25')
        self.assertIn('query exceeded 30 s', hits.health['errors'][0])
        self.assertEqual([t['outcome'] for t in hits.health['timings']], ['timeout', 'ok'])
        self.assertIn('matchmaking', hits.health['timings'][1]['keywords'])
        # A healthy result is reused for the same query and index; a degraded one is not.
        ok = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, json.dumps([page('game/a', 1.0)]), '')
        healthy = {'status': 'healthy', 'completed_revision': 'r1', 'default_text_revision': 'r1'}
        with patch.object(q, 'health', return_value=healthy):
            with patch.object(q, 'run', side_effect=ok):
                first = context.wiki_hits(self.cfg, 'fresh question', fast=True)
            with patch.object(q, 'run', side_effect=AssertionError('cached')):
                again = context.wiki_hits(self.cfg, 'fresh question', fast=True)
        with patch.object(q, 'health', return_value=dict(healthy, completed_revision='r2', default_text_revision='r2')):
            with patch.object(q, 'run', side_effect=ok) as rerun:
                context.wiki_hits(self.cfg, 'fresh question', fast=True)
        self.assertEqual(rerun.call_count, 1)                        # a new index revision searches again
        self.assertEqual([h['slug'] for h in again], [h['slug'] for h in first])
        self.assertTrue(again.health['cached'])

    def test_search_query_drops_echo_wrappers(self):
        wrapped = ("Follow-up on your earlier task #479:\n\n" + context.VOICE_NOTE +
                   "Resume the PR #112 reviewer fixes.\n\nContinue from where you left off, within the same limits.")
        self.assertEqual(context.search_query(wrapped), 'Resume the PR #112 reviewer fixes.')
        steer = ("Clarification from the owner for the work in your previous step, sent while that step was "
                 "running (it could not reach the running session). Apply it to that work:\n\nUse the cove menu")
        self.assertEqual(context.search_query(context.VOICE_NOTE + steer), 'Use the cove menu')
        self.assertEqual(context.composition('intro\n## Objective\nx\n## References (look up)\ny\n'),
                         {'total': 47, 'sections': {'objective': 6, 'Objective': 15, 'References': 26}})

    def test_malformed_or_unsafe_search_results_fail(self):
        for output in ('{}', '[1]', '[{"file":"qmd://echo-wiki/../secret"}]'):
            with patch.object(q, 'run', return_value=subprocess.CompletedProcess([], 0, output, '')):
                self.assertFalse(context.wiki_hits(self.cfg, 'query').health['available'])

    def test_preservation_does_not_overwrite_original_or_bundle(self):
        index = self.root / 'draft.sqlite'
        with sqlite3.connect(index) as conn:
            conn.execute('create table evidence(value text)')
            conn.execute("insert into evidence values ('saved')")
        bundle = self.root / 'recovery'
        receipt = qmd_recovery.preserve(self.wiki, index, bundle)
        self.assertEqual(receipt['semantic_validation'], 'pending')
        self.assertFalse((bundle / 'index.sqlite').exists())
        self.assertEqual(json.loads((bundle / 'manifest.json').read_text()), q.manifest(self.wiki))
        self.assertEqual((bundle / 'wiki/a.md').read_text(), 'hello')
        with self.assertRaises(FileExistsError):
            qmd_recovery.preserve(self.wiki, index, bundle)
        self.assertEqual((self.wiki / 'a.md').read_text(), 'hello')
        with sqlite3.connect(bundle / 'original-index.sqlite') as conn:
            self.assertEqual(conn.execute('select value from evidence').fetchone()[0], 'saved')

    def test_refresh_invokes_retry_when_mirror_did_not_move(self):
        (self.wiki / '.git').write_text('fixture')
        self.cfg.wiki_mirror = self.wiki
        self.cfg.raw['wiki'] = {'repo': str(self.root)}
        with patch.object(wiki_mirror, '_git', return_value='sha'), patch.object(wiki_mirror, 'reindex') as index:
            self.assertIsNone(wiki_mirror.refresh(self.cfg))
        index.assert_called_once_with(self.cfg, 'sha', False)

    def test_hourly_audit_reuses_complete_generation(self):
        ok = subprocess.CompletedProcess([], 0, '', '')
        with patch.object(q, 'helper', side_effect=self.helper), patch.object(q, 'run', return_value=ok):
            q.reindex(self.cfg, 'sha')
        state = q.health(self.cfg)
        state['next_audit'] = 0
        q.save(self.cfg, state)
        with patch.object(q, 'helper', side_effect=self.helper), patch.object(q, 'run') as run:
            q.reindex(self.cfg, 'sha')
            run.assert_not_called()
        self.assertEqual(q.health(self.cfg)['generation'], state['generation'])

    def test_interrupted_intent_recovers_after_restart(self):
        q.save(self.cfg, {'status': 'indexing', 'desired_revision': 'sha', 'next_retry': 0,
                         'generation': 'previous', 'completed_revision': 'previous'})
        with patch.object(q, 'helper', side_effect=self.helper), patch.object(q, 'run',
                return_value=subprocess.CompletedProcess([], 0, '', '')):
            q.reindex(self.cfg, 'sha')
        self.assertEqual(q.health(self.cfg)['completed_revision'], 'sha')
        self.assertEqual(q.health(self.cfg)['status'], 'healthy')

    def test_mirror_fetch_failure_does_not_starve_index_retry(self):
        (self.wiki / '.git').write_text('fixture')
        self.cfg.wiki_mirror = self.wiki
        self.cfg.raw['wiki'] = {'repo': str(self.root)}
        def git(repo, *args, **kw):
            if args[0] == 'fetch':
                raise subprocess.CalledProcessError(1, 'git', stderr='offline')
            return 'last-approved'
        with patch.object(wiki_mirror, '_git', side_effect=git), patch.object(wiki_mirror, 'reindex') as index:
            wiki_mirror.refresh(self.cfg)
        index.assert_called_once_with(self.cfg, 'last-approved', False)

    def test_meta_pages_are_preserved_and_corrupt_health_is_unknown(self):
        (self.wiki / 'index.md').write_text('catalog')
        self.assertIn('index.md', qmd_recovery.manifest(self.wiki))
        q.root(self.cfg).mkdir(parents=True)
        (q.root(self.cfg) / 'health.json').write_text('[]')
        self.assertEqual(q.health(self.cfg)['status'], 'unknown')

    def test_bounded_qmd_process_timeout(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            q.run([sys.executable, '-c', 'import time; time.sleep(10)'], text=True, timeout=0.1)

    def test_voice_search_exposes_empty_but_degraded_results(self):
        from echo_daemon import mcp_server
        hits = context.WikiHits(health={'available': True, 'degraded': True, 'mode': 'bm25'})
        self.cfg.db_path = self.cfg.state_dir / 'echo.sqlite3'
        with patch.object(mcp_server, 'wiki_hits', return_value=hits), \
             patch.object(mcp_server, '_search_force_docs', return_value=[]), \
             patch.object(mcp_server, '_search_memory', return_value=[]):
            value = json.loads(mcp_server.Tools(self.cfg).search_echo('query'))
        self.assertEqual(value['wiki'], [])
        self.assertEqual(value['wiki_health'], hits.health)

    def test_default_text_advances_while_embedding_and_verification_fail(self):
        calls = []
        def run(command, **kw):
            calls.append((command[-1], kw['env']))
            return subprocess.CompletedProcess(command, int(command[-1] == 'embed'), '', 'embedding failed')
        self.cfg.child_env = lambda: {'INDEX_PATH': '/private/stale', 'QMD_CONFIG_DIR': '/private/config'}
        with patch.object(q, 'run', side_effect=run), patch.object(q, 'helper', side_effect=RuntimeError('no tokenizer')):
            for revision in ('one', 'two'):
                with self.assertRaises(RuntimeError):
                    q.reindex(self.cfg, revision)
                self.assertEqual(q.health(self.cfg)['default_text_revision'], revision)
        self.assertEqual([c[0] for c in calls], ['update', 'embed'] * 2)
        self.assertTrue(all('INDEX_PATH' not in env and 'QMD_CONFIG_DIR' not in env for _, env in calls))
        self.assertIsNotNone(q.health(self.cfg)['default_error'])

    def test_keyword_search_uses_default_even_with_old_promoted_generation(self):
        q.save(self.cfg, {'status': 'degraded', 'generation': 'old', 'completed_revision': 'one',
                         'default_text_revision': 'two'})
        with patch.object(q, 'run', return_value=subprocess.CompletedProcess([], 0, '[]', '')) as run:
            hits = context.wiki_hits(self.cfg, 'fresh', fast=True)
        self.assertNotIn('INDEX_PATH', run.call_args.kwargs['env'])
        self.assertEqual(hits.health['indexed_revision'], 'two')

    def test_echoed_failure_words_and_cpu_warning_preserve_hybrid_hits(self):
        payload = json.dumps([{'file': 'qmd://echo-wiki/a.md', 'title': 'A', 'snippet': 'answer'}])
        q.save(self.cfg, {'status': 'healthy', 'completed_revision': 'one'})
        for query in ('Find why the weekly report failed', 'Improve error handling copy',
                      'Is the dashboard unavailable'):
            stderr = f'├─ {query}\n├─ expansion: {query}\nGPU init failed, using CPU\n'
            with patch.object(q, 'run', return_value=subprocess.CompletedProcess([], 0, payload, stderr)) as run:
                hits = context.wiki_hits(self.cfg, query)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits.health['mode'], 'hybrid')
            self.assertFalse(hits.health['degraded'])
            self.assertEqual(run.call_count, 1)

    def test_real_failure_warning_keeps_usable_hybrid_hits(self):
        payload = '[{"file":"qmd://echo-wiki/a.md","snippet":"useful"}]'
        with patch.object(q, 'run', return_value=subprocess.CompletedProcess([], 0, payload, 'Reranker unavailable — skipping reranking')) as run:
            hits = context.wiki_hits(self.cfg, 'error')
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits.health['warnings'])
        self.assertEqual(run.call_count, 1)

    def test_default_embedding_retries_unchanged_revision_without_repeating_update(self):
        with patch.object(q, 'run', side_effect=[subprocess.CompletedProcess([], 0, '', ''),
                                               subprocess.CompletedProcess([], 1, '', 'busy')]):
            q.refresh_default(self.cfg, 'same')
        state = q.health(self.cfg)
        self.assertEqual(state['default_text_revision'], 'same')
        state['default_retry'] = 0
        q.save(self.cfg, state)
        with patch.object(q, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            q.refresh_default(self.cfg, 'same')
        self.assertEqual([c.args[0][-1] for c in run.call_args_list], ['embed'])
        self.assertIsNone(q.health(self.cfg)['default_error'])


class SearchProcessGroupTests(unittest.TestCase):
    """Review #495 (Dec 10, 2026) of PR #113, R6: the installed QMD launcher starts a separate
    Node child and does not forward termination. A search timeout must stop both."""

    def setUp(self):
        context._HIT_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wiki = self.root / 'wiki'
        (self.wiki / 'game').mkdir(parents=True)
        (self.wiki / 'game' / 'pvp.md').write_text('pvp')
        self.child_pid = self.root / 'child.pid'
        launcher = self.root / 'qmd'
        launcher.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = query ]; then\n'
            '  /bin/sleep 120 &\n'
            f'  echo $! > {self.child_pid}\n'
            '  trap "" TERM\n'
            '  wait\n'
            'fi\n'
            'echo \'[{"file":"qmd://echo-wiki/game/pvp.md","title":"pvp","score":0.7,"snippet":""}]\'\n')
        launcher.chmod(0o755)
        self.cfg = types.SimpleNamespace(state_dir=self.root / 'state',
            raw={'context': {'qmd': str(launcher), 'collection': 'echo-wiki', 'wiki_dir': str(self.wiki),
                             'hybrid_timeout_seconds': 1, 'keyword_timeout_seconds': 5}},
            child_env=lambda: {})

    def alive(self, pid):
        import os, time
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            time.sleep(0.05)
        return True

    def test_timeout_stops_the_launcher_and_its_child_before_fallback(self):
        import os, signal
        hits = context.wiki_hits(self.cfg, 'Investigate the Open Battle matchmaking problem')
        pid = int(self.child_pid.read_text())
        self.addCleanup(lambda: _kill(pid))
        self.assertFalse(self.alive(pid), 'QMD child survived the search timeout')
        self.assertEqual([h['slug'] for h in hits], ['game/pvp'])          # fallback still useful
        self.assertEqual([t['outcome'] for t in hits.health['timings']][0], 'timeout')


def _kill(pid):
    import os, signal
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
