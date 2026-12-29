"""Parallel Force regressions use disposable projects/DBs and fake providers."""
import argparse
import contextlib
import io
import json
import subprocess
import shutil
import os
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_coordination as fixtures
import test_approval_scheduling as approval_fixtures
from echo_daemon import approvals, asset_integration as assets, capacity, cli, coordination, db, force_resources as res, scheduling
from echo_daemon.runner import Daemon
from echo_daemon.workers import Workers

HEALTHY = {'available_memory_mb': 32000, 'load_5m': 1, 'cpus': 8, 'state_disk_free_mb': 50000,
           'memory_pressure': 'normal'}


class ForceResourcesTests(unittest.TestCase):
    submit = fixtures.CoordinationTests.submit
    row = fixtures.CoordinationTests.row
    tearDown = approval_fixtures.ApprovalSchedulingTests.tearDown
    approve = approval_fixtures.ApprovalSchedulingTests.approve

    def setUp(self):
        fixtures.CoordinationTests.setUp(self)
        self.cfg.raw['workspaces']['dev'].update(
            coordinated_writers=True, staging_root='EchoWorkstreams.private',
            resources={'main_project': 1, 'publish': 1, 'unity_batch': 1},
            writer_capacity={'min_free_disk_mb': 1024, 'max_load_per_cpu': 2})
        self.cfg.raw['daemon'].update(max_concurrent=1, max_concurrent_writers=1)
        self.real_sample = capacity.sample
        self.sample = patch.object(capacity, 'sample', return_value=HEALTHY.copy())
        self.sample.start()
        self.addCleanup(self.sample.stop)
        self.actor = patch.dict(os.environ, {'ECHO_TASK_ID': ''})
        self.actor.start()
        self.addCleanup(self.actor.stop)

    def queued(self, label='SLEEP 10', **kw):
        return self.submit(label, source=kw.pop('source', 'voice'), **kw)

    def running(self, **kw):
        tid = self.queued(**kw)
        res.reserve_contract(self.cfg, self.conn, self.row(tid))
        db.update(self.conn, tid, status='running', started_at=time.time())
        return self.row(tid)

    def stop(self, tid):
        run = self.d.running.pop(tid)
        run.proc.terminate()
        run.proc.wait(timeout=5)
        self.d.close(tid, 'done')

    def prepare_asset(self, task, name='Assets/Bosses/Gardong.prefab'):
        path = self.ws / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'old model')
        Path(str(path) + '.meta').write_bytes(b'guid: original')
        ident = assets.begin(self.cfg, self.conn, task, [name])
        stage = self.ws / res.contract(self.cfg, self.conn, task)['staging']
        candidate = stage / name
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_bytes(b'new model')
        Path(str(candidate) + '.meta').write_bytes(b'guid: original')
        return ident, stage, path

    def test_three_fable_bosses_and_codex_art_admit_together(self):
        bosses = [self.queued() for _ in ('Gardong', 'WaterDragon', 'FireDragon')]
        art = self.queued(agent='fake2')
        for tid, name in zip(bosses + [art], ('Gardong', 'WaterDragon', 'FireDragon', 'CharmIcons')):
            approvals.claim(self.cfg, self.conn, self.row(tid), [f'Assets/{name}'])
        self.d.start_ready()
        self.assertEqual(set(self.d.running), set(bosses + [art]))
        locks = [r.lock for r in self.d.running.values()]
        self.assertEqual(len(set(locks)), 4)
        stages = [res.contract(self.cfg, self.conn, self.row(t))['staging'] for t in bosses + [art]]
        self.assertEqual(len(set(stages)), 4)
        for tid, stage in zip(bosses + [art], stages):
            prompt = (self.cfg.logs_dir / f'task-{tid}-attempt-1.prompt.md').read_text()
            self.assertIn(stage, prompt)
            self.assertIn('main_project', prompt)
            self.assertIn('C# isolation guards', prompt)
        self.assertTrue(all(r.kill_sent_at is None for r in self.d.running.values()))

    def test_workers_prepare_same_provider_roots_concurrently(self):
        self.d.workers = Workers(self.d)
        first, second = self.queued(), self.queued()
        entered, release = threading.Event(), threading.Event()
        original = Daemon.prompt_for
        def prompt(worker, task, *args):
            if task['id'] == first:
                entered.set()
                self.assertTrue(release.wait(10))
            return original(worker, task, *args)
        with patch.object(Daemon, 'prompt_for', prompt):
            try:
                self.d.start_ready()
                self.assertTrue(entered.wait(5))
                deadline = time.monotonic() + 5
                while second not in self.d.running and time.monotonic() < deadline:
                    self.d.workers.collect()
                    time.sleep(.02)
                self.assertIn(second, self.d.running)
                self.assertNotIn(first, self.d.running)
            finally:
                release.set()
            deadline = time.monotonic() + 5
            while self.d.workers.active_tasks() and time.monotonic() < deadline:
                self.d.workers.collect()
                time.sleep(.02)
            self.assertEqual(set(self.d.running), {first, second})

    def test_same_root_stays_serial_and_contract_survives_restart(self):
        a = self.queued()
        self.d.start_ready()
        saved = res.contract(self.cfg, self.conn, self.row(a))
        b = db.create_followup(self.conn, self.row(a), 'SLEEP 10', source='voice-reply')
        db.update(self.conn, b, depends_on=None)
        self.d.start_ready()
        self.assertNotIn(b, self.d.running)
        other = db.connect(self.cfg.db_path)
        try:
            self.assertEqual(res.contract(self.cfg, other, db.get(other, b)), saved)
        finally:
            other.close()

    def test_main_temp_cleanup_preserves_candidate_outputs_and_integration_backup(self):
        task = self.running()
        ident, stage, canonical = self.prepare_asset(task)
        output = stage.parent / 'Builds' / 'candidate.bin'
        output.parent.mkdir()
        output.write_bytes(b'validated build')
        for name in ('Packages/manifest.json', 'ProjectSettings/ProjectVersion.txt', 'Library/cache'):
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('private project input/cache')
        res.acquire(self.cfg, self.conn, task, 'main_project')
        assets.apply(self.cfg, self.conn, task, ident, stage)
        row = self.conn.execute('SELECT detail FROM asset_integrations WHERE id=?', (ident,)).fetchone()
        recovery = Path(row['detail'])
        self.assertFalse(stage.resolve().is_relative_to(self.ws.resolve() / 'Temp'))
        self.assertFalse(recovery.is_relative_to(self.ws.resolve() / 'Temp'))
        expected = {p: p.read_bytes() for p in stage.parent.rglob('*') if p.is_file()}
        # Model the destructive effect observed on main-editor open AND close.
        # No real Unity project/editor is touched by this fixture.
        for event in ('open', 'close'):
            temp = self.ws / 'Temp'
            temp.mkdir(exist_ok=True)
            (temp / 'UnityLockfile').write_text(event)
            shutil.rmtree(temp)
            self.assertEqual({p: p.read_bytes() for p in expected}, expected)
        self.assertEqual(canonical.read_bytes(), b'new model')
        self.assertEqual((recovery / 'Assets/Bosses/Gardong.prefab').read_bytes(), b'old model')
        self.assertEqual(output.read_bytes(), b'validated build')

    def test_retained_temp_contract_is_not_migrated_and_new_backups_are_durable(self):
        ws = self.cfg.raw['workspaces']['dev']
        ws['staging_root'] = 'Temp/EchoWorkstreams'
        task = self.running()
        saved = res.contract(self.cfg, self.conn, task)
        ident, stage, canonical = self.prepare_asset(task)
        old_backup = stage.parent / 'integration-previous' / 'candidate.cs'
        old_backup.parent.mkdir()
        old_backup.write_bytes(b'unintegrated recovery')
        expected = {p: p.read_bytes() for p in stage.parent.rglob('*') if p.is_file()}
        ws['staging_root'] = 'EchoWorkstreams.private'
        res.reserve_contract(self.cfg, self.conn, task)
        followup = db.create_followup(self.conn, task, 'continue', source='voice-reply')
        other = db.connect(self.cfg.db_path)
        try:
            self.assertEqual(res.contract(self.cfg, other, db.get(other, followup)), saved)
        finally:
            other.close()
        prompt_ws = res.workspace(self.cfg, self.conn, self.row(followup), self.cfg.workspace('dev'))
        self.assertEqual(prompt_ws['staging']['fake'], saved['staging'])
        self.assertIn('WARNING: Unity can delete', res.note(self.cfg, self.conn, self.row(followup)))
        fresh = self.row(self.queued())
        self.assertTrue(res.contract(self.cfg, self.conn, fresh)['staging'].startswith('EchoWorkstreams.private/'))
        self.assertEqual({p: p.read_bytes() for p in expected}, expected)
        self.assertFalse((self.ws / 'EchoWorkstreams.private').exists())
        res.acquire(self.cfg, self.conn, task, 'main_project')
        assets.apply(self.cfg, self.conn, task, ident, stage)
        row = self.conn.execute('SELECT detail FROM asset_integrations WHERE id=?', (ident,)).fetchone()
        recovery = Path(row['detail'])
        self.assertTrue(recovery.is_relative_to(self.ws.resolve() / 'EchoWorkstreams.private'))
        self.assertEqual((recovery / 'Assets/Bosses/Gardong.prefab').read_bytes(), b'old model')
        self.assertEqual({p: p.read_bytes() for p in expected}, expected)

    def test_old_and_new_pools_remain_protected_across_config_change_and_alias(self):
        ws = self.cfg.raw['workspaces']['dev']
        ws['staging_root'] = 'Temp/EchoWorkstreams'
        old = self.running()
        old_stage = res.contract(self.cfg, self.conn, old)['staging']
        db.update(self.conn, old['id'], status='done')  # no claims: still retained work
        ws['staging_root'] = 'EchoWorkstreams.private'
        self.cfg.raw['workspaces']['alias'] = dict(ws, staging_root='Alias.private')
        new = self.running(workspace='alias')
        new_stage = res.contract(self.cfg, self.conn, new)['staging']
        for actor, forbidden in ((new, old_stage), (old, new_stage),
                                 (new, 'Temp/EchoWorkstreams'), (old, 'Alias.private')):
            with self.subTest(forbidden=forbidden):
                with self.assertRaisesRegex(ValueError, 'another workstream'):
                    approvals.claim(self.cfg, self.conn, actor, [forbidden])
        approvals.claim(self.cfg, self.conn, old, [old_stage])
        approvals.claim(self.cfg, self.conn, new, [new_stage])
        for path in (old_stage, new_stage, 'EchoWorkstreams.private/review'):
            approved = self.row(self.approve(parallel=True, paths=[path]))
            self.assertEqual(scheduling.resources(self.cfg, self.conn, approved), [])

    def test_retained_legacy_prompt_warns_without_changing_stage(self):
        task = self.row(self.queued())
        db.update(self.conn, task['id'], session_id='legacy')
        task = self.row(task['id'])
        res.reserve_contract(self.cfg, self.conn, task)
        self.assertEqual(res.contract(self.cfg, self.conn, task)['staging'], 'Temp/Stage-A')
        note = res.note(self.cfg, self.conn, task)
        self.assertIn('WARNING: Unity can delete', note)
        self.assertIn('Never silently rebuild a missing copy', note)

    def test_absolute_external_legacy_contract_remains_supported(self):
        external = str(self.tmp / 'External.private' / 'Unity')
        self.cfg.raw['workspaces']['dev']['staging']['fake'] = external
        task = self.row(self.queued())
        db.update(self.conn, task['id'], session_id='legacy')
        task = self.row(task['id'])
        res.reserve_contract(self.cfg, self.conn, task)
        self.assertEqual(res.contract(self.cfg, self.conn, task)['staging'], external)
        self.assertNotIn('WARNING: Unity can delete', res.note(self.cfg, self.conn, task))

    def test_retargeted_recovery_pool_cannot_write_or_integrate(self):
        self.cfg.raw['workspaces']['dev']['staging_root'] = 'Temp/EchoWorkstreams'
        task = self.running()
        ident, stage, canonical = self.prepare_asset(task)
        self.cfg.raw['workspaces']['dev']['staging_root'] = 'EchoWorkstreams.private'
        (self.ws / 'EchoWorkstreams.private').symlink_to(self.ws / 'Temp', target_is_directory=True)
        res.acquire(self.cfg, self.conn, task, 'main_project')
        with self.assertRaisesRegex(ValueError, 'recovery path was retargeted'):
            assets.apply(self.cfg, self.conn, task, ident, stage)
        self.assertEqual(canonical.read_bytes(), b'old model')
        self.assertEqual(self.conn.execute('SELECT state FROM asset_integrations WHERE id=?',
                                          (ident,)).fetchone()['state'], 'prepared')

    def test_legacy_started_session_keeps_stage_and_blocks_new_writer(self):
        old = self.queued()
        db.update(self.conn, old, started_at=time.time(), resume_session='old-session')
        new = self.queued()
        self.d.start_ready()
        self.assertIn(old, self.d.running)
        self.assertNotIn(new, self.d.running)
        self.assertEqual(res.contract(self.cfg, self.conn, self.row(old))['staging'], 'Temp/Stage-A')
        self.stop(old)
        self.d.start_ready()
        self.assertIn(new, self.d.running)

    def test_legacy_continuation_is_not_starved_by_new_coordinated_roots(self):
        active = self.queued()
        self.d.start_ready()
        legacy = self.queued()
        db.update(self.conn, legacy, started_at=time.time(), resume_session='old-session')
        later = [self.queued() for _ in range(5)]
        self.d.start_ready()
        self.assertEqual(set(self.d.running), {active})
        self.stop(active)
        self.d.start_ready()
        self.assertEqual(set(self.d.running), {legacy})
        self.assertTrue(all(self.row(t)['started_at'] is None for t in later))

    def test_approved_watch_drains_without_preempting_and_no_starvation(self):
        self.cfg.raw['approvals']['categories']['publish'] = {'watch': [str(self.ws / 'Builds/**')]}
        active = self.queued()
        self.d.start_ready()
        approved = self.approve(action='SLEEP 10')
        self.conn.execute("UPDATE approvals SET category='publish' WHERE step_task=?", (approved,))
        later = [self.queued() for _ in range(8)]
        self.d.start_ready()
        self.assertEqual(set(self.d.running), {active})
        self.assertIsNone(self.d.running[active].kill_sent_at)
        self.stop(active)
        self.d.start_ready()
        self.assertEqual(set(self.d.running), {approved})
        self.assertTrue(all(self.row(t)['started_at'] is None for t in later))

    def test_path_only_approval_runs_with_coordinated_writer(self):
        writer = self.queued()
        self.d.start_ready()
        approved = self.approve(parallel=True, action='SLEEP 10')
        self.d.start_ready()
        self.assertEqual(set(self.d.running), {writer, approved})
        self.assertEqual(approvals.unlocked_for(self.conn, self.row(approved)), ['vcs'])

    def test_path_only_approval_can_share_with_legacy_writer(self):
        writer = self.queued()
        db.update(self.conn, writer, started_at=time.time(), resume_session='legacy-session')
        self.d.start_ready()
        approved = self.approve(parallel=True, action='SLEEP 10')
        self.d.start_ready()
        self.assertEqual(set(self.d.running), {writer, approved})
        self.assertEqual(res.contract(self.cfg, self.conn, self.row(writer))['mode'], 'legacy')
        self.assertEqual(res.contract(self.cfg, self.conn, self.row(approved))['mode'], 'coordinated')
        self.assertIsNone(self.d.running[writer].kill_sent_at)

    def test_unknown_approval_scope_stays_exclusive(self):
        writer = self.queued()
        self.d.start_ready()
        approved = self.approve(action='SLEEP 10')
        later = self.queued()
        self.d.start_ready()
        self.assertEqual(set(self.d.running), {writer})
        self.stop(writer)
        self.d.start_ready()
        self.assertEqual(set(self.d.running), {approved})
        self.assertIsNone(self.row(later)['started_at'])

    def test_quota_blocked_approval_does_not_drain_independent_work(self):
        from echo_daemon import execution
        approved = self.approve()
        other = self.queued()
        with patch.object(execution, 'admission', side_effect=lambda cfg, conn, t, **kw: t['id'] != approved):
            self.d.start_ready()
        self.assertIn(other, self.d.running)
        self.assertNotIn(approved, self.d.running)

    def test_host_pressure_never_refuses_agent_admission(self):
        """CPU, disk and unknown telemetry gate the Unity operation, not the agent (audit #481)."""
        task = self.row(self.queued())
        for change in ({'load_5m': 17}, {'state_disk_free_mb': 1}, {'error': 'unknown'}):
            with self.subTest(change=change):
                self.assertIsNone(res.resource_wait(self.cfg, self.conn, task, {**HEALTHY, **change}))
        with patch.object(capacity, 'sample', return_value={**HEALTHY, 'load_5m': 99, 'state_disk_free_mb': 1}):
            self.d.start_ready()
        self.assertIn(task['id'], self.d.running)
        db.update(self.conn, task['id'], status='running')
        for change, kind in (({'load_5m': 17}, 'cpu'), ({'state_disk_free_mb': 1}, 'disk')):
            with self.subTest(kind=kind), patch.object(capacity, 'sample', return_value={**HEALTHY, **change}):
                with self.assertRaises(res.ResourceWait) as caught:
                    res.acquire(self.cfg, self.conn, self.row(task['id']), 'unity_batch')
                self.assertEqual(caught.exception.reason['kind'], kind)

    def test_automatic_tasks_keep_count_bound_and_cannot_submit_owner_task(self):
        a = self.row(self.queued(source='voice-auto-continue'))
        b = self.row(self.queued(source='voice-auto-continue'))
        self.assertIsNotNone(res.count_wait(self.cfg, self.conn, b, {a['id']: (a, 'root-a')}))
        with patch.dict(os.environ, {'ECHO_TASK_ID': str(a['id'])}):
            with self.assertRaisesRegex(ValueError, 'inside an Echo task'):
                cli.cmd_submit(self.cfg, self.conn, None)
            with self.assertRaisesRegex(ValueError, 'inside an Echo task'):
                cli.cmd_answer(self.cfg, self.conn, None)

    def test_asset_meta_claims_conflict_and_release_as_pair(self):
        a, b = self.row(self.queued()), self.row(self.queued())
        approvals.claim(self.cfg, self.conn, a, ['Assets/Gardong.prefab'])
        with self.assertRaisesRegex(ValueError, 'already claimed'):
            approvals.claim(self.cfg, self.conn, b, ['Assets/Gardong.prefab.meta'])
        approvals.claim(self.cfg, self.conn, b, ['Assets/WaterDragon.prefab'])
        released = coordination.unclaim(self.cfg, self.conn, a, ['Assets/Gardong.prefab'])
        self.assertEqual(len(released), 2)
        approvals.claim(self.cfg, self.conn, b, ['Assets/Gardong.prefab.meta'])

    def test_staging_claim_cannot_cover_other_root_or_retarget(self):
        a, b = self.row(self.queued()), self.row(self.queued())
        other = res.contract(self.cfg, self.conn, b)['staging']
        with self.assertRaisesRegex(ValueError, 'another workstream'):
            approvals.claim(self.cfg, self.conn, a, [other])
        with self.assertRaisesRegex(ValueError, 'whole staging pool'):
            approvals.claim(self.cfg, self.conn, a, ['EchoWorkstreams.private'])
        with self.assertRaisesRegex(ValueError, 'legacy shared staging'):
            approvals.claim(self.cfg, self.conn, a, ['Temp/Stage-A/Assets'])
        approved = self.row(self.approve(parallel=True, paths=['EchoWorkstreams.private/review']))
        self.assertEqual(scheduling.resources(self.cfg, self.conn, approved), [])
        folder = self.ws / res.contract(self.cfg, self.conn, a)['staging']
        folder.parent.mkdir(parents=True)
        folder.symlink_to(self.ws, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'retargeted'):
            res.reserve_contract(self.cfg, self.conn, a)

    def test_resource_leases_are_atomic_and_shared_by_provider(self):
        a, b = self.running(), self.running(agent='fake2')
        barrier = threading.Barrier(2)
        results = []
        def take(task):
            conn = db.connect(self.cfg.db_path)
            try:
                barrier.wait(timeout=5)
                results.append(('ok', res.acquire(self.cfg, conn, task, 'main_project')))
            except ValueError as error:
                results.append(('busy', str(error)))
            finally:
                conn.close()
        threads = [threading.Thread(target=take, args=(t,)) for t in (a, b)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=10)
        self.assertEqual(sorted(r[0] for r in results), ['busy', 'ok'])
        self.assertEqual(len(res.leases(self.conn)), 1)
        self.assertEqual(approvals.unlocked_for(self.conn, a), [])
        res.acquire(self.cfg, self.conn, a, 'publish')
        with self.assertRaisesRegex(ValueError, 'publish busy'):
            res.acquire(self.cfg, self.conn, b, 'publish')

    def test_crash_leases_do_not_expire(self):
        a, b = self.running(), self.running()
        res.acquire(self.cfg, self.conn, a, 'unity_batch')
        db.update(self.conn, a['id'], status='cancelled')
        with self.assertRaisesRegex(ValueError, 'busy'):
            res.acquire(self.cfg, self.conn, b, 'unity_batch')
        with self.assertRaisesRegex(ValueError, 'owner must verify'):
            res.release(self.cfg, self.conn, self.row(a['id']), 'unity_batch')
        with patch.dict(os.environ, {'ECHO_TASK_ID': str(a['id'])}):
            with self.assertRaisesRegex(ValueError, 'owner must verify'):
                res.release(self.cfg, self.conn, self.row(a['id']), 'unity_batch', reconciled=True)
        res.release(self.cfg, self.conn, self.row(a['id']), 'unity_batch', reconciled=True)
        res.acquire(self.cfg, self.conn, b, 'unity_batch')

    def test_all_unity_workloads_admit_without_memory_waits(self):
        task = self.running()
        # Graphics tests/player builds use the same default batch entry point.
        for operation, workload in (('cold import', 'cold-import'), ('warm import', 'warm-validation'),
                                    ('graphics test', 'unclassified'), ('player build', 'unclassified')):
            for reading in (0, 2000, 4351, 5314, 6224.7, 7679):
                for pressure in ('normal', 'warning', 'critical', None):
                    snapshot = {**HEALTHY, 'available_memory_mb': reading, 'memory_pressure': pressure}
                    with self.subTest(operation=operation, memory=reading, pressure=pressure), \
                            patch.object(capacity, 'sample', return_value=snapshot) as sample, \
                            patch.object(res.time, 'sleep') as sleep:
                        ident = res.acquire_wait(self.cfg, self.conn, task, 'unity_batch', 300,
                                                 unity_workload=workload)
                        sleep.assert_not_called()
                        sample.assert_called_once_with(self.cfg, pressure=True)
                        self.assertEqual(res.acquire(self.cfg, self.conn, task, 'unity_batch'), ident)
                        res.release(self.cfg, self.conn, task, 'unity_batch')
        self.assertFalse(any(e['kind'] == 'resource_wait' for e in db.events_for(self.conn, task['id'])))

    def test_memory_probe_failures_are_diagnostic_through_real_sampler_and_cli(self):
        task = self.running()
        parser = argparse.ArgumentParser()
        res.add_cli(parser.add_subparsers())
        # Includes old command syntax and the ordinary default used by #402.
        for workload in ([], ['--unity-workload', 'warm-validation'], ['--unity-workload', 'cold-import']):
            args = parser.parse_args(['resources', 'acquire', 'unity_batch', '--task', str(task['id']),
                                      '--wait-seconds', '300', *workload])
            for error in (PermissionError('denied'), FileNotFoundError('missing'),
                          subprocess.TimeoutExpired('vm_stat', 2), ValueError('malformed counters')):
                with self.subTest(workload=workload, error=type(error).__name__), \
                        patch.object(capacity, 'sample', wraps=self.real_sample), \
                        patch.object(capacity.sys, 'platform', 'darwin'), \
                        patch.object(capacity.subprocess, 'run', side_effect=error), \
                        patch.object(capacity.os, 'getloadavg', return_value=(0, 0, 0)), \
                        patch.object(res.time, 'sleep') as sleep, \
                        contextlib.redirect_stdout(io.StringIO()) as stdout, \
                        contextlib.redirect_stderr(io.StringIO()) as stderr:
                    res.command(self.cfg, self.conn, args)
                    self.assertGreater(int(stdout.getvalue()), 0)
                    self.assertEqual(stderr.getvalue(), '')
                    sleep.assert_not_called()
                event = json.loads([e for e in db.events_for(self.conn, task['id'])
                                    if e['kind'] == 'resource_acquired'][-1]['detail'])
                self.assertIn(type(error).__name__, event['resources']['memory_error'])
                self.assertIn(type(error).__name__, event['resources']['pressure_error'])
                self.assertNotIn('admission', event)
                self.assertEqual(event['unity_workload'], args.unity_workload)
                res.release(self.cfg, self.conn, task, 'unity_batch')

    def test_old_memory_configuration_cannot_restore_gates(self):
        ws = self.cfg.raw['workspaces']['dev']
        task = self.running()
        for mode in ('workload', 'reservation', 'pressure', 'obsolete'):
            ws.update(unity_memory_policy=mode, unity_memory_mb=999999,
                      unity_cold_memory_mb=999999, unity_warm_memory_mb=999999)
            ws['writer_capacity'].update(min_available_memory_mb=999999, launch_memory_mb=999999)
            self.assertEqual(self.cfg._coordinated_problems(ws, self.cfg.profile('dev')), [])
            with patch.object(capacity, 'sample', return_value={**HEALTHY, 'available_memory_mb': 0}):
                res.acquire(self.cfg, self.conn, task, 'unity_batch')
                res.release(self.cfg, self.conn, task, 'unity_batch')
            self.assertIsNone(res.resource_wait(self.cfg, self.conn, task,
                                               {**HEALTHY, 'available_memory_mb': 0}, 100))

        # A persisted coordinated contract survives configuration changes.
        ws['coordinated_writers'] = False
        self.assertTrue(res.coordinated(self.cfg, self.conn, task))
        self.assertIsNone(res.resource_wait(self.cfg, self.conn, task, {**HEALTHY, 'available_memory_mb': 0}))

    def test_force_scheduler_launches_fresh_and_continuation_at_low_or_unknown_memory(self):
        self.cfg.raw['execution'] = {'owner_task_admission': True, 'min_available_memory_mb': 999999}
        parent = self.queued()
        res.reserve_contract(self.cfg, self.conn, self.row(parent))
        db.update(self.conn, parent, status='done', session_id='prior-session')
        continuation = self.queued(parent_id=parent, depends_on=parent, source='voice-auto-continue')
        fresh = self.queued()
        unknown = {k: v for k, v in HEALTHY.items() if k != 'available_memory_mb'}
        unknown.update(memory_error='unavailable', memory_retryable=False, memory_pressure='critical')
        with patch.object(capacity, 'sample', side_effect=[{**HEALTHY, 'available_memory_mb': 0}, unknown, unknown]):
            self.d.start_ready()
        self.assertEqual(set(self.d.running), {fresh, continuation})
        for tid in (fresh, continuation):
            prompt = (self.cfg.logs_dir / f'task-{tid}-attempt-1.prompt.md').read_text()
            self.assertIn('Memory observations are diagnostic only', prompt)
            self.assertNotIn('conservative cold-import budget', prompt)

    def test_legacy_force_session_has_no_memory_gate_but_unrelated_workspace_does(self):
        self.cfg.raw['execution'] = {'owner_task_admission': True}
        task = self.row(self.queued())
        db.update(self.conn, task['id'], session_id='legacy-session')
        task = self.row(task['id'])
        self.assertFalse(res.coordinated(self.cfg, self.conn, task))
        note = res.note(self.cfg, self.conn, task)
        self.assertIn('Memory observations are diagnostic only', note)
        self.assertNotIn('Your private Unity staging', note)
        low = {**HEALTHY, 'available_memory_mb': 0}
        self.assertIsNone(res.resource_wait(self.cfg, self.conn, task, low))
        self.cfg.raw['workspaces']['dev']['coordinated_writers'] = False
        self.assertEqual(res.resource_wait(self.cfg, self.conn, task, low)['kind'], 'memory')
        unknown = {k: v for k, v in HEALTHY.items() if k != 'available_memory_mb'}
        unknown['memory_error'] = 'probe denied'
        self.assertEqual(res.resource_wait(self.cfg, self.conn, task, unknown)['kind'], 'resource_unknown')

    def test_unity_retains_cpu_disk_checks_and_rejects_invalid_workloads(self):
        task = self.running()
        for change, kind in (({'state_disk_free_mb': 1}, 'disk'), ({'load_5m': 17}, 'cpu')):
            with patch.object(capacity, 'sample', return_value={**HEALTHY, 'available_memory_mb': 0, **change}):
                with self.assertRaises(res.ResourceWait) as error:
                    res.acquire(self.cfg, self.conn, task, 'unity_batch')
                self.assertEqual(error.exception.reason['kind'], kind)
                self.assertEqual(res.leases(self.conn), [])
        with patch.object(capacity, 'sample') as sample:
            for resource, workload in (('unity_batch', 'unknown'), ('main_project', 'warm-validation')):
                with self.assertRaisesRegex(ValueError, 'invalid Unity workload'):
                    res.acquire(self.cfg, self.conn, task, resource, unity_workload=workload)
            sample.assert_not_called()

    def test_unity_slot_is_atomic_across_workspaces(self):
        a = self.running()
        self.cfg.raw['workspaces']['other'] = {**self.cfg.raw['workspaces']['dev'], 'path': str(self.ws / 'other')}
        (self.ws / 'other').mkdir()
        b = self.running()
        db.update(self.conn, b['id'], workspace='other')
        res.acquire(self.cfg, self.conn, a, 'unity_batch')
        with self.assertRaisesRegex(res.ResourceWait, 'busy'):
            res.acquire(self.cfg, self.conn, self.row(b['id']), 'unity_batch')

    def test_retry_resamples_without_lease_or_transaction_then_admits(self):
        task = self.running()
        notifications = []
        def sleep(_):
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual(res.leases(self.conn), [])
        with patch.object(capacity, 'sample', side_effect=[
                {**HEALTHY, 'load_5m': 17}, {**HEALTHY, 'available_memory_mb': 0}]) as sample, \
                patch.object(res.time, 'sleep', side_effect=sleep):
            ident = res.acquire_wait(self.cfg, self.conn, task, 'unity_batch', 60, notify=notifications.append)
        self.assertEqual(sample.call_count, 2)
        self.assertEqual(len(res.leases(self.conn)), 1)
        self.assertEqual(res.leases(self.conn)[0]['id'], ident)
        self.assertTrue(notifications[0]['retryable'])
        self.assertEqual(notifications[0]['kind'], 'cpu')

    def test_retry_cancellation_hold_and_invalid_request_are_not_retried(self):
        for change in ({'status': 'cancelled'}, {'hold': 'owner hold'}):
            task = self.running()
            with patch.object(capacity, 'sample', return_value={**HEALTHY, 'load_5m': 17}), \
                    patch.object(res.time, 'sleep', side_effect=lambda _: db.update(self.conn, task['id'], **change)) as sleep:
                with self.assertRaisesRegex(ValueError, 'running coordinated step'):
                    res.acquire_wait(self.cfg, self.conn, task, 'unity_batch', 60)
                self.assertEqual(sleep.call_count, 1)
            self.assertEqual(res.leases(self.conn), [])
        with patch.object(res.time, 'sleep') as sleep:
            with self.assertRaisesRegex(ValueError, 'unknown resource'):
                res.acquire_wait(self.cfg, self.conn, self.running(), 'not-a-resource', 60)
            sleep.assert_not_called()

    def test_nonmemory_probe_failure_still_refuses_without_retry(self):
        with patch.object(capacity, 'sample', return_value={'error': 'disk probe denied', 'error_retryable': False}), \
                patch.object(res.time, 'sleep') as sleep:
            with self.assertRaisesRegex(ValueError, 'not retryable'):
                res.acquire_wait(self.cfg, self.conn, self.running(), 'unity_batch', 300)
            sleep.assert_not_called()
        self.assertEqual(res.leases(self.conn), [])

    def test_busy_slot_still_waits_with_unknown_memory(self):
        owner, waiter = self.running(), self.running()
        res.acquire(self.cfg, self.conn, owner, 'unity_batch')
        unknown = {k: v for k, v in HEALTHY.items() if k not in ('available_memory_mb', 'memory_pressure')}
        unknown.update(memory_error='denied', memory_retryable=False, pressure_error='denied', pressure_retryable=False)
        with patch.object(capacity, 'sample', return_value=unknown), \
                patch.object(res.time, 'sleep', side_effect=lambda _: res.release(self.cfg, self.conn, owner, 'unity_batch')):
            reasons = []
            res.acquire_wait(self.cfg, self.conn, waiter, 'unity_batch', 60, notify=reasons.append)
        self.assertEqual([r['kind'] for r in reasons], ['resource_busy'])
        self.assertEqual([row['task_id'] for row in res.leases(self.conn)], [waiter['id']])

    def test_retry_timeout_is_temporary_and_never_steals_lease(self):
        a, b = self.running(), self.running()
        res.acquire(self.cfg, self.conn, a, 'unity_batch')
        with patch.object(res.time, 'monotonic', side_effect=[0, 0, 11]), patch.object(res.time, 'sleep') as sleep:
            with self.assertRaises(res.ResourceWait):
                res.acquire_wait(self.cfg, self.conn, b, 'unity_batch', 10)
            sleep.assert_called_once_with(10)
        self.assertEqual([l['task_id'] for l in res.leases(self.conn)], [a['id']])
        from argparse import Namespace
        with self.assertRaises(SystemExit) as exit:
            res.command(self.cfg, self.conn, Namespace(operation='acquire', task=b['id'],
                        resource='unity_batch', wait_seconds=0))
        self.assertEqual(exit.exception.code, 75)
        for seconds in (-1, 3601, float('nan'), float('inf')):
            with self.assertRaisesRegex(ValueError, 'wait-seconds'):
                res.acquire_wait(self.cfg, self.conn, b, 'unity_batch', seconds)

    def test_success_report_with_lease_becomes_hold(self):
        task = self.running()
        res.acquire(self.cfg, self.conn, task, 'main_project')
        self.d.close(task['id'], 'done', summary='done')
        self.assertEqual(self.row(task['id'])['status'], 'needs_decision')
        self.assertTrue(self.row(task['id'])['hold'])
        self.assertEqual(len(res.leases(self.conn)), 1)

    def test_exit_with_lease_cannot_silently_requeue_budget_or_quota_recovery(self):
        task = self.running()
        res.acquire(self.cfg, self.conn, task, 'unity_batch')
        with patch.object(self.d, 'check_gates', return_value=[]), patch.object(self.d, 'model_mismatch', return_value=[]), \
                patch.object(self.d, 'budgeted', return_value=True), patch.object(self.d, 'continue_budget') as continuation:
            self.d.finalize(task, 1)
        continuation.assert_not_called()
        self.assertEqual(self.row(task['id'])['status'], 'needs_decision')
        self.assertTrue(self.row(task['id'])['hold'])
        self.assertEqual(len(res.leases(self.conn)), 1)

    def test_two_boss_stages_integrate_sequentially_without_lost_edits(self):
        a, b = self.running(), self.running()
        one, stage_a, path_a = self.prepare_asset(a)
        two, stage_b, path_b = self.prepare_asset(b, 'Assets/Bosses/WaterDragon.prefab')
        res.acquire(self.cfg, self.conn, a, 'main_project')
        with self.assertRaisesRegex(ValueError, 'acquire main_project'):
            assets.apply(self.cfg, self.conn, b, two, stage_b)
        assets.apply(self.cfg, self.conn, a, one, stage_a)
        res.release(self.cfg, self.conn, a, 'main_project')
        res.acquire(self.cfg, self.conn, b, 'main_project')
        assets.apply(self.cfg, self.conn, b, two, stage_b)
        self.assertEqual(path_a.read_bytes(), b'new model')
        self.assertEqual(path_b.read_bytes(), b'new model')
        self.assertEqual(Path(str(path_a) + '.meta').read_bytes(), b'guid: original')
        self.assertEqual(self.conn.execute("SELECT count(*) FROM asset_integrations WHERE state='done'").fetchone()[0], 2)

    def test_changed_original_or_missing_meta_refused_before_copy(self):
        for changed in (True, False):
            with self.subTest(changed=changed):
                task = self.running()
                ident, stage, path = self.prepare_asset(task, f'Assets/Model{changed}.prefab')
                res.acquire(self.cfg, self.conn, task, 'main_project')
                if changed:
                    path.write_bytes(b'owner changed')
                else:
                    Path(str(stage / path.relative_to(self.ws)) + '.meta').unlink()
                with self.assertRaisesRegex(ValueError, 'original changed|missing or symlinked'):
                    assets.apply(self.cfg, self.conn, task, ident, stage)
                self.assertEqual(path.read_bytes(), b'owner changed' if changed else b'old model')
                res.release(self.cfg, self.conn, task, 'main_project')

    def test_integration_rejects_protected_or_foreign_sources(self):
        task = self.running()
        self.cfg.raw['approvals']['categories']['server'] = {'watch': [str(self.ws / 'Assets/Protected/**')]}
        for name in ('../outside', '/absolute', 'Tools/execute.py', 'Assets/Protected/config.json'):
            with self.assertRaises(ValueError):
                assets.begin(self.cfg, self.conn, task, [name])
        ident, stage, path = self.prepare_asset(task)
        res.acquire(self.cfg, self.conn, task, 'main_project')
        with self.assertRaisesRegex(ValueError, 'private Unity staging'):
            assets.apply(self.cfg, self.conn, task, ident, self.ws)

    def test_interrupted_integration_retains_claims_lease_and_recovery(self):
        task = self.running()
        ident, stage, path = self.prepare_asset(task)
        res.acquire(self.cfg, self.conn, task, 'main_project')
        replace = os.replace
        calls = []
        def fail_second(src, dest):
            calls.append(dest)
            if len(calls) == 2:
                raise OSError('interrupted fixture')
            replace(src, dest)
        with patch.object(assets.os, 'replace', side_effect=fail_second):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                assets.apply(self.cfg, self.conn, task, ident, stage)
        state = self.conn.execute('SELECT * FROM asset_integrations WHERE id=?', (ident,)).fetchone()
        self.assertEqual(state['state'], 'needs_reconciliation')
        self.assertTrue(self.row(task['id'])['hold'])
        self.assertTrue(Path(json.loads(state['detail'])['backup']).is_dir())
        with self.assertRaisesRegex(ValueError, 'integration before releasing'):
            res.release(self.cfg, self.conn, task, 'main_project', reconciled=True)
        with self.assertRaisesRegex(ValueError, 'stay reserved'):
            coordination.unclaim(self.cfg, self.conn, task, ['Assets/Bosses/Gardong.prefab'])
        db.update(self.conn, task['id'], status='blocked')
        with patch.dict(os.environ, {'ECHO_TASK_ID': str(task['id'])}):
            with self.assertRaises(ValueError):
                assets.resolve(self.cfg, self.conn, task, ident, True)
        assets.resolve(self.cfg, self.conn, task, ident, True)
        res.release(self.cfg, self.conn, self.row(task['id']), 'main_project', reconciled=True)
        self.assertEqual(res.leases(self.conn), [])
        self.assertTrue(self.row(task['id'])['hold'])  # owner must also explicitly release the hold

    def test_apply_pins_lease_and_claims_against_release(self):
        task = self.running()
        ident, stage, path = self.prepare_asset(task)
        res.acquire(self.cfg, self.conn, task, 'main_project')
        replace = os.replace
        def inspect_pin(src, dest):
            with self.assertRaisesRegex(ValueError, 'integration before releasing'):
                res.release(self.cfg, self.conn, task, 'main_project')
            with self.assertRaisesRegex(ValueError, 'stay reserved'):
                coordination.unclaim(self.cfg, self.conn, task, ['Assets/Bosses/Gardong.prefab'])
            replace(src, dest)
        with patch.object(assets.os, 'replace', side_effect=inspect_pin):
            assets.apply(self.cfg, self.conn, task, ident, stage)
        res.release(self.cfg, self.conn, task, 'main_project')
        self.assertEqual(res.leases(self.conn), [])

    def test_removed_active_workspace_does_not_break_admission(self):
        old = self.queued()
        db.update(self.conn, old, workspace='removed', status='running')
        active = self.row(old)
        new = self.row(self.queued())
        self.assertIsNone(res.contract(self.cfg, self.conn, active))
        self.assertTrue(capacity.owner_directed(self.conn, active))
        db.update(self.conn, old, source='automerge-fix')   # an autonomous step is still counted
        active = self.row(old)
        automatic = self.row(self.queued(source='voice-auto-continue'))
        self.assertIsNotNone(res.count_wait(self.cfg, self.conn, automatic, {old: (active, 'old')}))
        self.assertIn('configuration unavailable', res.wait(self.cfg, self.conn, new, [active]))

    def test_config_rejects_shared_staging_or_unbounded_resources(self):
        ws = self.cfg.workspace('dev')
        prof = self.cfg.profile('dev')
        self.assertEqual(self.cfg._coordinated_problems(ws, prof), [])
        for change in ({'staging_root': '../shared'}, {'staging_root': 'Temp/Stage-A'}, {'resources': {'unity_batch': 0}},
                       {'git_worktree': True},
                       {'resources': {'main_project': 2, 'publish': 1, 'unity_batch': 2}},
                       {'resources': {'main_project': 1, 'publish': 1, 'unity_batch': True}},
                       {'resources': {'main_project': 1, 'publish': 1, 'unity_batch': '2'}},
                       {'resources': {'main_project': 1, 'publish': 1, 'unity_batch': 1.5}},
                       {'resources': {'main_project': 1, 'publish': 1}}):
            self.assertTrue(self.cfg._coordinated_problems({**ws, **change}, prof))

    def test_pr103_exactly_one_unity_slot_regression_two_or_more_slots_validate(self):
        # PR #103 rejected any unity_batch other than 1, so restoring PR #63's two
        # independent Unity runs was impossible without a code change (task #503/#522).
        ws, prof = self.cfg.workspace('dev'), self.cfg.profile('dev')
        for slots in (1, 2, 3):
            with self.subTest(slots=slots):
                change = {'resources': {'main_project': 1, 'publish': 1, 'unity_batch': slots}}
                self.assertEqual(self.cfg._coordinated_problems({**ws, **change}, prof), [])

    def two_unity_slots(self):
        self.cfg.raw['workspaces']['dev']['resources'] = {'main_project': 1, 'publish': 1, 'unity_batch': 2}

    def test_two_independent_roots_hold_unity_batch_simultaneously_and_third_waits(self):
        self.two_unity_slots()
        a, b, c = self.running(), self.running(agent='fake2'), self.running()
        stages = {res.contract(self.cfg, self.conn, t)['staging'] for t in (a, b, c)}
        self.assertEqual(len(stages), 3)               # every root builds in its own project
        barrier = threading.Barrier(3)
        results = {}
        def take(task):
            conn = db.connect(self.cfg.db_path)
            try:
                barrier.wait(timeout=5)
                results[task['id']] = ('ok', res.acquire(self.cfg, conn, task, 'unity_batch'))
            except res.ResourceWait as error:
                results[task['id']] = ('busy', str(error))
            finally:
                conn.close()
        threads = [threading.Thread(target=take, args=(t,)) for t in (a, b, c)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=10)
        self.assertEqual(sorted(r[0] for r in results.values()), ['busy', 'ok', 'ok'])
        held = res.leases(self.conn)
        self.assertEqual(len(held), 2)
        self.assertEqual({r['scope'] for r in held}, {'host'})
        waiting = next(t for t in (a, b, c) if results[t['id']][0] == 'busy')
        holder = next(t for t in (a, b, c) if results[t['id']][0] == 'ok')
        self.assertIn('unity_batch busy', results[waiting['id']][1])
        # Reacquiring is idempotent: one step never occupies both slots.
        self.assertEqual(res.acquire(self.cfg, self.conn, holder, 'unity_batch'), results[holder['id']][1])
        self.assertEqual(len(res.leases(self.conn)), 2)
        res.release(self.cfg, self.conn, holder, 'unity_batch')
        res.acquire(self.cfg, self.conn, waiting, 'unity_batch')
        self.assertEqual(len(res.leases(self.conn)), 2)

    def test_two_slots_keep_main_project_and_publish_exclusive(self):
        self.two_unity_slots()
        a, b = self.running(), self.running(agent='fake2')
        for name in ('unity_batch', 'main_project'):
            res.acquire(self.cfg, self.conn, a, name)
        res.acquire(self.cfg, self.conn, b, 'unity_batch')
        with self.assertRaisesRegex(ValueError, 'main_project busy'):
            res.acquire(self.cfg, self.conn, b, 'main_project')

    def test_two_slots_still_apply_cpu_and_disk_checks_to_each_lease(self):
        self.two_unity_slots()
        a, b = self.running(), self.running(agent='fake2')
        res.acquire(self.cfg, self.conn, a, 'unity_batch')
        with patch.object(capacity, 'sample', return_value={**HEALTHY, 'load_5m': 17}):
            with self.assertRaises(res.ResourceWait):
                res.acquire(self.cfg, self.conn, b, 'unity_batch')
        with patch.object(capacity, 'sample', return_value={**HEALTHY, 'load_5m': 15,
                                                            'memory_pressure': 'critical', 'available_memory_mb': 100}):
            res.acquire(self.cfg, self.conn, b, 'unity_batch')   # memory stays advisory
        self.assertEqual(len(res.leases(self.conn)), 2)

    def test_stale_lease_of_ended_step_frees_its_slot_only_after_processes_are_gone(self):
        from echo_daemon import execution, operations, procinfo
        self.two_unity_slots()
        a, b, c = self.running(), self.running(agent='fake2'), self.running()
        res.acquire(self.cfg, self.conn, a, 'unity_batch')
        res.acquire(self.cfg, self.conn, b, 'unity_batch')
        # Step a ended while its Unity child (pid 102) was still registered alive.
        db.update(self.conn, a['id'], pid=101, pid_started='root', log_path='run')
        rows = {101: dict(pid=101, parent=1, group=101, identity='root', state='S'),
                102: dict(pid=102, parent=101, group=101, identity='unity', state='R')}
        operations.inventory(self.conn, self.row(a['id']), procinfo.ProcessSnapshot(rows), 1)
        db.update(self.conn, a['id'], status='needs_decision', pid=None,
                  hold='Shared resources still leased; reconcile stopped processes: unity_batch')
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            execution.reconcile_held(self.conn, procinfo.ProcessSnapshot({102: rows[102]}), 10)
        with self.assertRaisesRegex(ValueError, 'unity_batch busy'):
            res.acquire(self.cfg, self.conn, c, 'unity_batch')   # a live Unity keeps the slot
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            execution.reconcile_held(self.conn, procinfo.ProcessSnapshot({}), 20)
        self.assertIsNone(self.row(a['id'])['hold'])
        res.acquire(self.cfg, self.conn, c, 'unity_batch')
        self.assertEqual({r['task_id'] for r in res.leases(self.conn)}, {b['id'], c['id']})

    def test_staging_config_rejects_unity_folders_traversal_and_symlinks(self):
        ws, prof = self.cfg.workspace('dev'), self.cfg.profile('dev')
        for path in ('', '.', '/tmp/stage.private', '../stage.private', 'Stage.private/../Temp',
                     'Temp/EchoWorkstreams', 'temp/EchoWorkstreams', 'Assets/Stage.private',
                     'Library/Stage.private', 'Packages/Stage.private', 'ProjectSettings/Stage.private'):
            with self.subTest(path=path):
                self.assertTrue(self.cfg._coordinated_problems({**ws, 'staging_root': path}, prof))
        for path in ('EchoWorkstreams.private', 'Custom.private/staging'):
            self.assertEqual(self.cfg._coordinated_problems({**ws, 'staging_root': path}, prof), [])
        (self.ws / 'Redirect.private').symlink_to(self.ws / 'Temp', target_is_directory=True)
        self.assertTrue(self.cfg._coordinated_problems({**ws, 'staging_root': 'Redirect.private'}, prof))
        self.assertTrue(self.cfg._coordinated_problems(
            {**ws, 'staging': {'fake': 'EchoWorkstreams.private/legacy'}}, prof))

    def test_shipped_config_selects_durable_staging_without_changing_legacy_locations(self):
        cfg = cli.config_mod.load(cli.config_mod.DEFAULT_CONFIG)
        cfg.raw['workspaces']['force_dev']['path'] = str(self.ws)
        ws = cfg.workspace('force_dev')
        self.assertEqual(ws['staging_root'], 'EchoWorkstreams.private')
        self.assertEqual(ws['staging'], {'claude': 'Temp/CourtyardBuild-Echo',
                                         'codex': 'Temp/CourtyardBuild-EchoCodex'})
        self.assertEqual(cfg._coordinated_problems(ws, cfg.profile('force_dev')), [])
        # Two independent Unity runs host-wide; integration and publication stay single.
        self.assertEqual(ws['resources'], {'unity_batch': 2, 'main_project': 1, 'publish': 1})

    def test_doctor_explains_fresh_pool_and_missing_retained_copies(self):
        output = io.StringIO()
        # No service command is executed; only inspect diagnostic text from the
        # disposable configuration. Missing fixture paths correctly give exit 1.
        with patch.object(cli.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as stopped:
            cli.cmd_doctor(self.cfg, self.conn, argparse.Namespace())
        self.assertEqual(stopped.exception.code, 1)
        text = output.getvalue()
        self.assertIn('Fresh workstream staging (created on demand):', text)
        self.assertIn('EchoWorkstreams.private', text)
        self.assertIn('missing retained copy:', text)
        self.assertIn('Verify candidate recovery', text)
        self.assertNotIn('APFS-clone', text)


if __name__ == '__main__':
    unittest.main()
