"""Staging-copy inventory (task #582): report-only evidence for reclaiming Force disk."""
import argparse
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_force_resources as fr
from echo_daemon import cli, db, force_resources as res, staging_inventory as inv


real_projects = inv._unity_projects


def set_up_fixture(self):
    fr.ForceResourcesTests.setUp(self)
    self.cfg.raw["workspaces"]["dev"]["library_cleanup"] = True
    # Never let host editors or sandbox visibility determine fixture results.
    snapshot = patch.object(inv, '_unity_projects', return_value=set())
    snapshot.start()
    self.addCleanup(snapshot.stop)


class StagingInventoryTests(unittest.TestCase):
    setUp = set_up_fixture
    tearDown = fr.ForceResourcesTests.tearDown
    submit = fr.ForceResourcesTests.submit
    row = fr.ForceResourcesTests.row
    queued = fr.ForceResourcesTests.queued

    def root(self, status, hold=None):
        tid = self.queued()
        res.reserve_contract(self.cfg, self.conn, self.row(tid))
        db.update(self.conn, tid, status=status, hold=hold)
        stage = self.ws / 'EchoWorkstreams.private' / f'task-{tid}' / 'Unity'
        (stage / 'Assets').mkdir(parents=True)
        (stage / 'Library').mkdir()
        (stage / 'Library' / 'ArtifactDB').write_bytes(b'x' * 4096)
        return tid, stage

    def by_root(self):
        return {r['root']: r for r in inv.inventory(self.cfg, self.conn)}

    def test_finished_root_with_released_claims_is_retire_candidate(self):
        tid, _ = self.root('done')
        row = self.by_root()[tid]
        self.assertEqual(row['state'], inv.FINISHED)
        self.assertTrue(row['retire_candidate'])
        self.assertTrue(row['library_reclaimable'])

    def test_running_root_is_never_reclaimable(self):
        tid, _ = self.root('running')
        row = self.by_root()[tid]
        self.assertEqual(row['state'], inv.ACTIVE)
        self.assertFalse(row['retire_candidate'])
        self.assertFalse(row['library_reclaimable'])

    def test_root_waiting_for_owner_keeps_copy_but_library_is_regenerable(self):
        tid, _ = self.root('needs_decision')
        row = self.by_root()[tid]
        self.assertEqual(row['state'], inv.WAITING)
        self.assertFalse(row['retire_candidate'])
        self.assertTrue(row['library_reclaimable'])

    def test_held_done_root_is_not_treated_as_finished(self):
        tid, _ = self.root('done', hold='checking processes')
        self.assertEqual(self.by_root()[tid]['state'], inv.WAITING)

    def test_open_unity_lease_blocks_library_and_retirement(self):
        tid, _ = self.root('done')
        self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) '
                          'VALUES (?,?,?,?,?)', (tid, tid, 'host', 'unity_batch', time.time()))
        row = self.by_root()[tid]
        self.assertEqual(row['open_leases'], ['unity_batch'])
        self.assertFalse(row['library_reclaimable'])
        self.assertFalse(row['retire_candidate'])

    def test_prepared_copy_back_or_open_claim_blocks_retirement(self):
        a, _ = self.root('done')
        self.conn.execute('INSERT INTO asset_integrations(task_id,root_task,manifest,state,created_at) '
                          'VALUES (?,?,?,?,?)', (a, a, '[]', 'prepared', time.time()))
        b, _ = self.root('done')
        self.conn.execute('INSERT INTO claims(root_task,task_id,workspace,path,created_at) VALUES (?,?,?,?,?)',
                          (b, b, 'dev', 'Assets/X.cs', time.time()))
        rows = self.by_root()
        self.assertFalse(rows[a]['retire_candidate'])
        self.assertFalse(rows[b]['retire_candidate'])
        self.assertTrue(rows[a]['library_reclaimable'])

    def test_continuation_keeps_root_active(self):
        tid, _ = self.root('done')
        child = self.submit('SLEEP 10', parent_id=tid)
        db.update(self.conn, child, status='queued')
        self.assertEqual(self.by_root()[tid]['state'], inv.ACTIVE)

    def test_report_marks_auto_reclaim_exactly_when_the_sweep_would(self):
        locked, lstage = self.root('done')
        (lstage / 'Temp').mkdir()
        (lstage / 'Temp' / 'UnityLockfile').write_text('')
        redirected, rstage = self.root('done')
        shutil.move(str(rstage.parent), str(self.tmp / 'away'))
        rstage.parent.symlink_to(self.tmp / 'away')
        retained, _ = self.root('done')
        self.conn.execute('UPDATE writer_workstreams SET staging=? WHERE root_task=?', ('Temp/Stage-A', retained))
        (self.ws / 'Temp' / 'Stage-A' / 'Library').mkdir(parents=True)
        ok, _ = self.root('done')
        self.cfg.raw['workspaces']['dev']['library_cleanup'] = False
        rows = self.by_root()
        self.assertEqual({r['auto_reclaim_blocked'] for r in rows.values()}, {'cleanup disabled'})
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.cfg.raw['workspaces']['dev']['library_cleanup'] = True
        rows = self.by_root()
        self.assertEqual({r: rows[r]['auto_reclaim_blocked'] for r in (locked, redirected, retained, ok)},
                         {locked: 'Unity editor lock', redirected: 'symlinked stage',
                          retained: 'retained or retargeted contract', ok: None})
        swept = [r['root'] for r in inv.reclaim_libraries(self.cfg, self.conn) if r['outcome'] == 'removed']
        self.assertEqual(swept, [r for r, row in rows.items() if row['auto_reclaim']])

    def test_report_and_sweep_agree_on_odd_temp_paths(self):
        self.cfg.raw['workspaces']['dev']['library_cleanup'] = True
        dangling, dstage = self.root('done')
        (dstage / 'Temp').symlink_to(self.tmp / 'nowhere')
        plain, pstage = self.root('done')
        (pstage / 'Temp').write_text('not a folder')
        rows = self.by_root()
        for tid in (dangling, plain):
            self.assertFalse(rows[tid]['auto_reclaim'])
            self.assertEqual(rows[tid]['auto_reclaim_blocked'], 'stage Temp is not a plain directory')
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((dstage / 'Library').is_dir() and (pstage / 'Library').is_dir())

    def test_case_variant_legacy_contracts_share_one_copy(self):
        finished, running = self.submit('legacy done'), self.submit('legacy running')
        db.update(self.conn, finished, status='done')
        db.update(self.conn, running, status='running')
        (self.ws / 'Temp' / 'Stage-A' / 'Library').mkdir(parents=True)
        if not (self.ws / 'Temp' / 'stage-a').exists():
            self.skipTest('case-sensitive volume')
        for tid, path in ((finished, 'Temp/Stage-A'), (running, 'Temp/stage-a')):
            self.conn.execute('INSERT INTO writer_workstreams VALUES (?,?,?,?,?)',
                              (tid, 'dev', 'legacy', path, time.time()))
        row = self.by_root()[finished]
        self.assertEqual(row['shared_with'], [running])
        self.assertFalse(row['retire_candidate'] or row['library_reclaimable'])

    def test_shared_copy_with_an_active_contract_is_not_reclaimable(self):
        finished = self.submit('legacy done')
        running = self.submit('legacy running')
        db.update(self.conn, finished, status='done')
        db.update(self.conn, running, status='running')
        for tid in (finished, running):
            self.conn.execute('INSERT INTO writer_workstreams VALUES (?,?,?,?,?)',
                              (tid, 'dev', 'legacy', 'Temp/Stage-A', time.time()))
        (self.ws / 'Temp' / 'Stage-A' / 'Library').mkdir(parents=True)
        row = self.by_root()[finished]
        self.assertEqual(row['shared_with'], [running])
        self.assertFalse(row['retire_candidate'])
        self.assertFalse(row['library_reclaimable'])
        self.assertFalse(row['auto_reclaim'])

    def test_cli_staging_report_deletes_nothing(self):
        tid, stage = self.root('done')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_staging(self.cfg, self.conn, argparse.Namespace(measure=True, json=True))
        rows = {r['root']: r for r in json.loads(out.getvalue())}
        self.assertTrue(rows[tid]['retire_candidate'])
        self.assertTrue((stage / 'Library' / 'ArtifactDB').exists())
        self.assertTrue((stage / 'Assets').is_dir())
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            cli.cmd_staging(self.cfg, self.conn, argparse.Namespace(measure=False, json=False))
        self.assertIn('nothing is deleted', text.getvalue())
        self.assertIn(f'#{tid}', text.getvalue())


class LibraryCleanupPolicyTests(unittest.TestCase):
    """Owner-approved Dec 15, 2026 (task #587): Library-only cleanup of finished roots."""
    setUp = set_up_fixture
    tearDown = fr.ForceResourcesTests.tearDown
    submit = fr.ForceResourcesTests.submit
    row = fr.ForceResourcesTests.row
    queued = fr.ForceResourcesTests.queued
    root = StagingInventoryTests.root
    by_root = StagingInventoryTests.by_root

    def enable(self, on=True):
        self.cfg.raw['workspaces']['dev']['library_cleanup'] = on

    def ops(self):
        return [(r['state'], json.loads(r['detail']).get('outcome')) for r in self.conn.execute(
            'SELECT * FROM operations WHERE kind=? ORDER BY started_at', (inv.OP_KIND,))]

    def events(self, kind):
        return [json.loads(r['detail']) for r in self.conn.execute(
            'SELECT detail FROM events WHERE kind=? ORDER BY id', (kind,))]

    def test_finished_root_loses_only_its_library(self):
        self.enable()
        tid, stage = self.root('done')
        (stage / 'Assets' / 'Candidate.cs').write_text('work')
        backup = stage.parent / 'integration-1'
        backup.mkdir()
        (backup / 'before.cs').write_text('old')
        (stage.parent / 'evidence.log').write_text('evidence')
        done = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([d['root'] for d in done], [tid])
        self.assertFalse((stage / 'Library').exists())
        self.assertEqual((stage / 'Assets' / 'Candidate.cs').read_text(), 'work')
        self.assertEqual((backup / 'before.cs').read_text(), 'old')
        self.assertTrue((stage.parent / 'evidence.log').exists())
        self.assertEqual(list(stage.parent.glob(inv.RECLAIM_PREFIX + '*')), [])
        self.assertEqual(self.events('staging_library_reclaim')[0]['root'], tid)
        self.assertEqual(self.events('staging_library_reclaimed')[0]['outcome'], 'removed')
        self.assertEqual(self.ops(), [('done', 'removed')])
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])   # idempotent

    def test_cleanup_is_off_unless_the_workspace_enables_it(self):
        self.cfg.raw["workspaces"]["dev"].pop("library_cleanup")
        _, stage = self.root('done')
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.enable(False)
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((stage / 'Library' / 'ArtifactDB').exists())

    def test_unfinished_held_leased_claimed_or_prepared_roots_keep_library(self):
        self.enable()
        kept = []
        for status in ('running', 'needs_decision', 'needs_approval', 'failed', 'blocked'):
            kept.append(self.root(status)[1])
        kept.append(self.root('done', hold='checking processes')[1])
        tid, stage = self.root('done')
        self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) '
                          'VALUES (?,?,?,?,?)', (tid, tid, 'host', 'unity_batch', time.time()))
        kept.append(stage)
        tid, stage = self.root('done')
        self.conn.execute('INSERT INTO claims(root_task,task_id,workspace,path,created_at) VALUES (?,?,?,?,?)',
                          (tid, tid, 'dev', 'Assets/X.cs', time.time()))
        kept.append(stage)
        tid, stage = self.root('done')
        self.conn.execute('INSERT INTO asset_integrations(task_id,root_task,manifest,state,created_at) '
                          'VALUES (?,?,?,?,?)', (tid, tid, '[]', 'prepared', time.time()))
        kept.append(stage)
        tid, stage = self.root('done')
        db.update(self.conn, self.submit('SLEEP 10', parent_id=tid), status='queued')
        kept.append(stage)
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        for stage in kept:
            self.assertTrue((stage / 'Library' / 'ArtifactDB').exists(), stage)

    def test_hold_on_an_earlier_step_keeps_library(self):
        self.enable()
        tid, stage = self.root('needs_decision', hold='echo_security files changed')
        db.update(self.conn, self.submit('SLEEP 10', parent_id=tid), status='done')
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((stage / 'Library').is_dir())

    def test_symlinked_or_retargeted_stage_is_never_cleaned(self):
        self.enable()
        tid, stage = self.root('done')
        real = self.tmp / 'elsewhere'
        shutil.move(str(stage.parent), str(real))
        stage.parent.symlink_to(real)
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((real / 'Unity' / 'Library' / 'ArtifactDB').exists())
        other, ostage = self.root('done')
        self.conn.execute('UPDATE writer_workstreams SET staging=? WHERE root_task=?', ('Library', other))
        (self.ws / 'Library').mkdir()
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((ostage / 'Library').is_dir() and (self.ws / 'Library').is_dir())

    def interrupt(self):
        return patch.object(inv, '_empty_dir', side_effect=PermissionError('busy'))

    def test_removal_failure_after_rename_is_recovered_by_identity(self):
        self.enable()
        _, stage = self.root('done')
        with self.interrupt():
            first = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in first], ['failed'])
        renamed = list(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        self.assertEqual(len(renamed), 1)
        self.assertEqual(self.ops(), [('running', None)])
        again = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in again], ['recovered'])
        self.assertFalse(renamed[0].exists())
        self.assertEqual(self.ops(), [('done', 'recovered')])
        self.assertEqual([e['outcome'] for e in self.events('staging_library_reclaimed')], ['recovered'])

    def test_recorded_target_replaced_by_another_folder_is_kept(self):
        self.enable()
        _, stage = self.root('done')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        renamed = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        shutil.move(str(renamed), str(self.tmp / 'moved'))
        (renamed / 'someone-elses').mkdir(parents=True)
        self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['ambiguous'])
        self.assertTrue((renamed / 'someone-elses').is_dir())
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])   # never retried or deleted
        self.assertTrue((renamed / 'someone-elses').is_dir())
        self.assertEqual(self.ops()[0][0], 'unresolved')

    def test_persistent_error_on_one_root_does_not_stop_others(self):
        self.enable()
        a, astage = self.root('done')
        b, bstage = self.root('done')
        lib = os.stat(astage / 'Library')
        real = inv._empty_dir

        def flaky(fd, expected=None):
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) == (lib.st_dev, lib.st_ino):
                raise PermissionError('denied')
            return real(fd, expected)
        with patch.object(inv, '_empty_dir', side_effect=flaky):
            first = {r['root']: r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)}
            second = {r['root']: r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)}
            with self.assertRaisesRegex(RuntimeError, f'root\\(s\\) {a}'):
                self.d.reclaim_staging()
        self.assertEqual(first, {a: 'failed', b: 'removed'})
        self.assertEqual(second, {a: 'failed'})
        self.assertFalse((bstage / 'Library').exists())

    def swap_target_during_measurement(self, stage):
        """Replace the renamed Library with an integration backup while usage() measures it."""
        real = inv.usage

        def measuring(paths):
            got = real(paths)
            target = Path(paths[0])
            if target.name.startswith(inv.RECLAIM_PREFIX):
                shutil.move(str(target), str(self.tmp / 'original-library'))
                shutil.copytree(stage.parent / 'integration-9', target)
            return got
        return patch.object(inv, 'usage', side_effect=measuring)

    def backup(self, stage):
        (stage.parent / 'integration-9').mkdir()
        (stage.parent / 'integration-9' / 'before.cs').write_text('backup')

    def test_replacement_during_measurement_is_never_deleted(self):
        self.enable()
        _, stage = self.root('done')
        self.backup(stage)
        with self.swap_target_during_measurement(stage):
            result = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in result], ['ambiguous'])
        target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        self.assertEqual((target / 'before.cs').read_text(), 'backup')
        self.assertTrue((self.tmp / 'original-library' / 'ArtifactDB').exists())

    def test_replacement_during_recovery_measurement_is_never_deleted(self):
        self.enable()
        _, stage = self.root('done')
        self.backup(stage)
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        with self.swap_target_during_measurement(stage):
            result = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in result], ['ambiguous'])
        target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        self.assertEqual((target / 'before.cs').read_text(), 'backup')

    def at_final_stat(self, act):
        real, calls = inv._verified_stage, []

        def wrapped(where):
            got = real(where)
            calls.append(1)
            # step-1 inventory, step-1 check, step-2 inventory, then the final check before the rename
            if len(calls) == 4:
                act()
            return got
        return patch.object(inv, '_verified_stage', side_effect=wrapped)

    def test_lock_created_after_the_final_library_stat_restores_library(self):
        self.enable()
        _, stage = self.root('done')
        before = os.stat(stage / 'Library')
        with self.at_final_stat(lambda: ((stage / 'Temp').mkdir(), (stage / 'Temp' / 'UnityLockfile').write_text(''))):
            result = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in result], ['skipped'])
        self.assertIn('Library restored', result[0]['reason'])
        after = os.stat(stage / 'Library')
        self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
        self.assertTrue((stage / 'Library' / 'ArtifactDB').exists())

    def test_library_replaced_after_the_final_stat_is_quarantined(self):
        self.enable()
        _, stage = self.root('done')

        def replace():
            shutil.move(str(stage / 'Library'), str(self.tmp / 'real-library'))
            (stage / 'Library').mkdir()
            (stage / 'Library' / 'owner-work.txt').write_text('keep')
        with self.at_final_stat(replace):
            result = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in result], ['ambiguous'])
        kept = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*/owner-work.txt'))
        self.assertFalse(os.path.lexists(stage / 'Library'))
        self.assertTrue((self.tmp / 'real-library' / 'ArtifactDB').exists())
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])    # recovery leaves it alone
        self.assertEqual(kept.read_text(), 'keep')

    def test_disabled_workspace_keeps_its_interrupted_operation(self):
        self.enable()
        _, stage = self.root('done')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        renamed = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        other = self.tmp / 'other-ws'
        other.mkdir()
        self.cfg.raw['workspaces']['other'] = dict(self.cfg.raw['workspaces']['dev'], path=str(other),
                                                   library_cleanup=True)
        self.enable(False)
        self.conn.execute("UPDATE operations SET state='unresolved'")     # a restart
        self.d.reclaim_staging()
        self.assertTrue((renamed / 'ArtifactDB').exists())
        self.assertEqual(self.ops()[0][0], 'unresolved')
        self.enable(True)
        self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['recovered'])

    def test_case_variant_alias_of_an_active_copy_is_not_cleaned(self):
        self.enable()
        tid, stage = self.root('done')
        alias = str(stage.relative_to(self.ws)).swapcase()
        if not (self.ws / alias).exists():
            self.skipTest('case-sensitive volume')
        running = self.submit('legacy running')
        db.update(self.conn, running, status='running')
        self.conn.execute('INSERT INTO writer_workstreams VALUES (?,?,?,?,?)',
                          (running, 'dev', 'legacy', alias, time.time()))
        row = self.by_root()[tid]
        self.assertEqual(row['shared_with'], [running])
        self.assertFalse(row['auto_reclaim'] or row['library_reclaimable'] or row['retire_candidate'])
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((stage / 'Library' / 'ArtifactDB').exists())

    def test_unrecorded_prefixed_folders_are_never_removed(self):
        self.enable()
        running, rstage = self.root('running')
        done, dstage = self.root('done')
        mine = []
        for stage in (rstage, dstage):
            keep = stage.parent / (inv.RECLAIM_PREFIX + 'evidence')
            (keep / 'notes').mkdir(parents=True)
            mine.append(keep)
        inv.reclaim_libraries(self.cfg, self.conn)
        for keep in mine:
            self.assertTrue((keep / 'notes').is_dir(), keep)
        self.assertFalse((dstage / 'Library').exists())
        self.assertTrue((rstage / 'Library').is_dir())

    def test_crash_before_validation_commit_cannot_authorize_removal(self):
        self.enable()
        _, stage = self.root('done')
        real = inv._set_op

        def crash(conn, op, state, detail):
            if detail.get('phase') == 'renamed':
                raise sqlite3.OperationalError('disk I/O error')
            return real(conn, op, state, detail)
        with patch.object(inv, '_set_op', side_effect=crash):
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['failed'])
        self.assertEqual(len(list(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))), 1)
        self.conn.execute("UPDATE operations SET state='unresolved'")   # what a restart does
        self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['ambiguous'])
        self.assertTrue(next(stage.parent.glob(inv.RECLAIM_PREFIX + '*/ArtifactDB')).is_file())
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])

    def late(self, act):
        real, calls = inv.inventory, []

        def wrapped(cfg, conn, **kw):
            calls.append(1)
            if len(calls) == 3:          # report once, then step 1, then step 2 (the rename)
                act()
            return real(cfg, conn, **kw)
        return patch.object(inv, 'inventory', side_effect=wrapped)

    def test_lock_created_just_before_the_rename_keeps_library(self):
        self.enable()
        _, stage = self.root('done')
        inv.inventory(self.cfg, self.conn)
        with self.late(lambda: ((stage / 'Temp').mkdir(), (stage / 'Temp' / 'UnityLockfile').write_text(''))):
            inv.inventory(self.cfg, self.conn)
            result = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in result], ['skipped'])
        self.assertTrue((stage / 'Library' / 'ArtifactDB').exists())

    def test_stage_redirected_just_before_the_rename_keeps_library(self):
        self.enable()
        _, stage = self.root('done')
        elsewhere = self.tmp / 'redirect'

        def redirect():
            shutil.move(str(stage.parent), str(elsewhere))
            stage.parent.symlink_to(elsewhere)
        with self.late(redirect):
            inv.inventory(self.cfg, self.conn)
            result = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in result], ['skipped'])
        self.assertTrue((elsewhere / 'Unity' / 'Library' / 'ArtifactDB').exists())

    def test_invalid_or_temp_staging_root_is_refused_at_deletion(self):
        self.enable()
        tid, stage = self.root('done')
        ws = self.cfg.raw['workspaces']['dev']
        temp = self.ws / 'Temp' / 'EchoWorkstreams' / f'task-{tid}'
        temp.parent.mkdir(parents=True)
        shutil.copytree(stage.parent, temp)
        ws['staging_root'] = 'Temp/EchoWorkstreams'
        self.conn.execute('UPDATE writer_workstreams SET staging=? WHERE root_task=?',
                          (f'Temp/EchoWorkstreams/task-{tid}/Unity', tid))
        rows = {r['root']: r for r in inv.inventory(self.cfg, self.conn)}
        self.assertEqual(rows[tid]['auto_reclaim_blocked'], 'invalid staging_root')
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((temp / 'Unity' / 'Library').is_dir())

    def test_unity_editor_lock_keeps_library(self):
        self.enable()
        _, stage = self.root('done')
        (stage / 'Temp').mkdir()
        (stage / 'Temp' / 'UnityLockfile').write_text('')
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((stage / 'Library').is_dir())

    def test_unity_evidence_without_lock_and_unknown_library_are_kept(self):
        self.enable()
        for name in ('EditorInstance.json', 'LastBuild.buildreport', 'integration-91', 'personal-backup'):
            tid, stage = self.root('done')
            (stage / 'Library' / name).write_text('preserve')
            self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        tid, stage = self.root('done')
        (stage / 'Library' / 'ArtifactDB').unlink()
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])

    def test_recovery_waits_for_continuation_lease_and_editor(self):
        self.enable()
        tid, stage = self.root('done')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        child = self.submit('continue', parent_id=tid)
        db.update(self.conn, child, status='queued')
        inv.reclaim_libraries(self.cfg, self.conn)
        self.assertTrue((target / 'ArtifactDB').exists())
        db.update(self.conn, child, status='done')
        self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) '
                          'VALUES (?,?,?,?,?)', (child, tid, 'host', 'unity_batch', time.time()))
        inv.reclaim_libraries(self.cfg, self.conn)
        self.assertTrue(target.exists())
        self.conn.execute('UPDATE resource_leases SET released_at=?', (time.time(),))
        (stage / 'Temp').mkdir()
        lock = stage / 'Temp' / 'UnityLockfile'
        lock.touch()
        inv.reclaim_libraries(self.cfg, self.conn)
        self.assertTrue(target.exists())
        lock.unlink()
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'recovered')

    def test_lease_arrives_during_measurement(self):
        self.enable()
        tid, stage = self.root('done')

        def leased(paths):
            self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) '
                              'VALUES (?,?,?,?,?)', (tid, tid, 'host', 'unity_batch', time.time()))
        with patch.object(inv, 'usage', side_effect=leased):
            inv.reclaim_libraries(self.cfg, self.conn)
        self.assertTrue(list(stage.parent.rglob('ArtifactDB')))

    def test_backup_cannot_be_selected_by_recovery_record(self):
        self.enable()
        _, stage = self.root('done')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        backup = stage.parent / 'integration-99'
        backup.mkdir()
        (backup / 'before.cs').write_text('keep')
        op = self.conn.execute('SELECT * FROM operations WHERE kind=?', (inv.OP_KIND,)).fetchone()
        detail = dict(json.loads(op['detail']), target=backup.name, library_ident=inv._ident(backup.stat()))
        inv._set_op(self.conn, op['id'], 'unresolved', detail)
        inv.reclaim_libraries(self.cfg, self.conn)
        self.assertTrue((backup / 'before.cs').exists())
        self.assertTrue(target.exists())

    def test_interrupted_cleanup_cannot_remove_injected_backup(self):
        self.enable()
        _, stage = self.root('done')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        (target / 'integration-17').mkdir()
        (target / 'integration-17' / 'save').write_text('keep')
        inv.reclaim_libraries(self.cfg, self.conn)
        self.assertTrue((target / 'integration-17' / 'save').exists())

    def test_process_snapshot_uses_project_identity_and_fails_closed(self):
        self.enable()
        tid, stage = self.root('done')
        alias = self.tmp / 'Alias Folder'
        alias.symlink_to(stage, target_is_directory=True)
        args = ['/Applications/Unity', '-batchmode', '-projectPath', str(alias), '-quit']
        with patch.object(inv.subprocess, 'check_output', return_value=b'  314 Unity  '), \
                patch.object(inv, '_editor_argv', return_value=args):
            self.assertEqual(real_projects(), {tuple(inv._ident(stage.stat())),
                                               tuple(inv._ident((stage / 'Library').stat()))})
        for raw in [b'', b'Unity             /Applications/Unity -batchmode']:
            with patch.object(inv.subprocess, 'check_output', return_value=raw):
                self.assertIsNone(real_projects())
        with patch.object(inv.subprocess, 'check_output', side_effect=PermissionError):
            self.assertIsNone(real_projects())
        for projects in (None, {tuple(inv._ident(stage.stat()))}):
            with patch.object(inv, '_unity_projects', return_value=projects):
                self.assertFalse(self.by_root()[tid]['auto_reclaim'])
                self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((stage / 'Library' / 'ArtifactDB').exists())

    def test_editor_arguments_preserve_boundaries_and_ignore_environment(self):
        original = str(self.ws / 'Force - QA')
        args = ['/Applications/Unity', '-projectPath', original, '-batchmode', '']
        raw = (inv.struct.pack("=i", len(args)) + b"/Applications/Unity\0\0"
               + b"\0".join(os.fsencode(arg) for arg in args) + b"\0KEY=x\0-projectPath\0/foo\0")
        self.assertEqual(inv._mac_arguments(raw), args)
        self.assertEqual(inv._project_argument(inv._mac_arguments(raw)), original)
        self.assertEqual(inv._project_argument(['Unity', '-projectPath=' + original]), original)
        self.assertIsNone(inv._project_argument(args + ['-projectPath=/other']))
        self.assertIsNone(inv._project_argument(['Unity', '-projectPath']))
        with self.assertRaises(ValueError):
            inv._mac_arguments(raw[:22])
        with patch.object(inv.subprocess, 'check_output', return_value=b'1 Unity Hub  \n2 Unity  '), \
                patch.object(inv, '_editor_argv', side_effect=PermissionError):
            self.assertIsNone(real_projects())

    def test_dash_in_external_editor_path_protects_shared_subdirectories(self):
        tid, fresh, target = self.pending_and_fresh()
        (self.tmp / 'Force').mkdir()
        actual = self.tmp / 'Force - QA'
        (actual / 'Library').mkdir(parents=True)
        (actual / 'Library' / 'Bee').symlink_to(target / 'Artifacts')
        (actual / 'Library' / 'Artifacts').symlink_to(fresh / 'Artifacts')
        args = ['/Applications/Unity', '-projectPath', str(actual), '-quit']
        with patch.object(inv.subprocess, 'check_output', return_value=b'  123 Unity  '), \
                patch.object(inv, '_editor_argv', return_value=args):
            editors = real_projects()
        self.assertEqual(editors.paths, {actual})
        with patch.object(inv, '_unity_projects', return_value=editors), patch.object(inv, '_empty_dir') as remove:
            self.assertFalse(self.by_root()[tid]['auto_reclaim'])
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
            remove.assert_not_called()

    def test_dash_in_new_editor_path_changes_coverage_at_rename(self):
        _, stage = self.root('done')
        first, second = self.tmp / 'Force', self.tmp / 'Force - QA'
        for project in (first, second):
            (project / 'Library').mkdir(parents=True)
        args = {1: ['Unity', '-projectpath', str(first)], 2: ['Unity', '-projectPath', str(second)]}
        ps = [b'1 Unity']
        def observe():
            with patch.object(inv.subprocess, 'check_output', return_value=ps[0]), \
                    patch.object(inv, '_editor_argv', side_effect=args.__getitem__):
                return real_projects()
        move = inv._move
        def add_editor(src, dst, source, dest):
            if src == 'Library':
                (second / 'Library' / 'Artifacts').symlink_to(stage / 'Library')
                ps[0] += b'\n2 Unity'
                self.assertEqual(observe().paths, {first, second})
            move(src, dst, source, dest)
        with patch.object(inv, '_unity_projects', side_effect=observe), patch.object(
                inv, '_move', side_effect=add_editor):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'skipped')
        self.assertTrue((second / 'Library' / 'Artifacts' / 'ArtifactDB').exists())

    def test_late_process_and_empty_replacement_neither_is_overwritten(self):
        self.enable()
        _, stage = self.root('done')
        original = inv._move
        new = []
        def race(*args):
            original(*args)
            (stage / 'Library').mkdir()
            new.append((stage / 'Library').stat().st_ino)
        with patch.object(inv, '_move', side_effect=race), patch.object(
                inv, '_unity_projects', side_effect=lambda: {tuple(inv._ident(stage.stat()))} if new else set()):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'ambiguous')
        self.assertEqual((stage / 'Library').stat().st_ino, new[0])
        self.assertTrue(next(stage.parent.glob(inv.RECLAIM_PREFIX + '*/ArtifactDB')).is_file())

    def test_partial_failure_then_restart_does_not_touch_new_library(self):
        self.enable()
        _, stage = self.root('done')
        (stage / 'Library' / 'SourceAssetDB').touch()
        real = os.unlink
        calls = []
        def fault(name, *, dir_fd):
            if calls:
                raise PermissionError('simulate full volume')
            calls.append(name)
            real(name, dir_fd=dir_fd)
        with patch.object(inv.os, 'unlink', side_effect=fault):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'failed')
        target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        self.assertEqual(len(list(target.iterdir())), 1)
        (stage / 'Library').mkdir()
        (stage / 'Library' / 'fresh').write_text('untouched')
        self.conn.execute("UPDATE operations SET state='unresolved'")
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'recovered')
        self.assertFalse(target.exists())
        self.assertEqual((stage / 'Library' / 'fresh').read_text(), 'untouched')

    def test_alias_symlink_blocks_and_nested_links_do_not_escape(self):
        self.enable()
        tid, stage = self.root('done')
        alias = self.ws / 'other'
        alias.symlink_to(stage)
        running = self.submit('running')
        db.update(self.conn, running, status='running')
        self.conn.execute('INSERT INTO writer_workstreams VALUES (?,?,?,?,?)',
                          (running, 'dev', 'legacy', 'other', time.time()))
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        db.update(self.conn, running, status='done')
        backup = stage.parent / 'integration-1'
        backup.mkdir()
        (backup / 'source').write_text('untouched')
        (stage / 'Library' / 'Artifacts').mkdir()
        (stage / 'Library' / 'Artifacts' / 'link').symlink_to(backup)
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((stage / 'Library' / 'Artifacts' / 'link').is_symlink())
        self.assertEqual((backup / 'source').read_text(), 'untouched')

    def test_pre_upgrade_copy_never_enrolled_by_continuation(self):
        self.enable()
        root, stage = self.root('done')
        self.conn.execute("DELETE FROM events WHERE kind='private_stage_reserved'")
        res.reserve_contract(self.cfg, self.conn, self.row(root))
        self.assertEqual(self.by_root()[root]['auto_reclaim_blocked'], 'unverified or retained staging copy')
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((stage / 'Library' / 'ArtifactDB').exists())

    def test_existing_cancelled_copy_is_not_enrolled(self):
        tid = self.queued()
        lib = self.ws / res.contract(self.cfg, self.conn, self.row(tid))['staging'] / 'Library'
        lib.mkdir(parents=True)
        (lib / 'ArtifactDB').touch()
        res.reserve_contract(self.cfg, self.conn, self.row(tid))
        db.update(self.conn, tid, status='cancelled')
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue((lib / 'ArtifactDB').exists())

    def test_reservation_binds_checkout_parent_and_project(self):
        tid, stage = self.root('done')
        other = self.tmp / 'another'
        alternative = other / stage.relative_to(self.ws)
        shutil.copytree(stage, alternative)
        ws = self.cfg.raw['workspaces']['dev']
        original = ws['path']
        ws['path'] = str(other)
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        ws['path'] = original
        stage.rename(stage.parent / 'original')
        shutil.copytree(alternative, stage)
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        for copy in (stage, alternative, stage.parent / 'original'):
            self.assertTrue((copy / 'Library' / 'ArtifactDB').exists())

    def test_missing_workspace_still_blocks_fresh_and_detached_removal(self):
        _, first = self.root('done')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        target = next(first.parent.glob(inv.RECLAIM_PREFIX + '*'))
        tid, stage = self.root('done')
        alias = self.submit('running')
        db.update(self.conn, alias, status='running')
        self.conn.execute('INSERT INTO writer_workstreams VALUES (?,?,?,?,?)',
                          (alias, 'retired', 'legacy', str(stage), time.time()))
        self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) '
                          'VALUES (?,?,?,?,?)', (alias, alias, 'host', 'unity_batch', time.time()))
        for status in ('running', 'done'):
            db.update(self.conn, alias, status=status)
            self.assertFalse(self.by_root()[tid]['auto_reclaim'])
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
            for cache in (stage / 'Library', target):
                self.assertTrue((cache / 'ArtifactDB').exists())

    def test_active_project_library_alias_blocks_fresh_and_recovery(self):
        _, first = self.root('done')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        target = next(first.parent.glob(inv.RECLAIM_PREFIX + '*'))
        tid, stage = self.root('done')
        for cache in (stage / 'Library', target):
            active, project = self.root('running')
            (project / 'Library').rename(project / 'own')
            (project / 'Library').symlink_to(cache)
            self.conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) '
                              'VALUES (?,?,?,?,?)', (active, active, 'host', 'unity_batch', time.time()))
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
        for cache in (stage / 'Library', target):
            self.assertTrue((cache / 'ArtifactDB').exists())

    def test_rollback_swap_at_rename_quarantines_link_and_blocks_reuse(self):
        tid, stage = self.root('done')
        unrelated = self.tmp / 'unrelated'
        unrelated.mkdir()
        (unrelated / 'keep').touch()
        real = inv._move
        def race(src, dst, source, destination):
            if dst == 'Library':
                (stage.parent / src).rename(self.tmp / 'real-cache')
                (stage.parent / src).symlink_to(unrelated)
            real(src, dst, source, destination)
        with self.at_final_stat(lambda: ((stage / 'Temp').mkdir(), (stage / 'Temp' / 'UnityLockfile').touch())), \
                patch.object(inv, '_move', side_effect=race):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'ambiguous')
        self.assertFalse(os.path.lexists(stage / 'Library'))
        self.assertTrue((unrelated / 'keep').exists())
        self.assertTrue((self.tmp / 'real-cache' / 'ArtifactDB').exists())
        # Also model interruption before the link could be quarantined.
        (stage / 'Library').symlink_to(unrelated)
        db.update(self.conn, tid, status='running')
        with self.assertRaisesRegex(ValueError, 'retargeted'):
            res.reserve_contract(self.cfg, self.conn, self.row(tid))
        with self.assertRaisesRegex(ValueError, 'retargeted'):
            res.acquire(self.cfg, self.conn, self.row(tid), 'unity_batch')

    def test_unverified_nested_restore_blocks_launch_and_lease_across_restart(self):
        root, stage = self.root('done')
        main = self.ws / 'Library' / 'Artifacts'
        main.mkdir(parents=True)
        (main / 'keep').touch()
        real = inv._move

        def race(src, dst, source, dest):
            if dst == 'Library':
                moved = stage.parent / src
                moved.rename(self.tmp / 'real-cache')
                moved.mkdir()
                (moved / 'Artifacts').symlink_to(main)
                real(src, dst, source, dest)
                raise OSError('interruption before verification')
            real(src, dst, source, dest)

        with self.at_final_stat(lambda: ((stage / 'Temp').mkdir(), (stage / 'Temp' / 'UnityLockfile').touch())), \
                patch.object(inv, '_move', side_effect=race):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'ambiguous')
        self.assertTrue((stage / 'Library' / 'Artifacts').samefile(main))
        (stage / 'Temp' / 'UnityLockfile').unlink()
        child = self.queued('continue', parent_id=root)
        self.d.recover()
        self.d.start_ready()
        self.assertEqual(self.row(child)['status'], 'queued')
        with self.assertRaisesRegex(ValueError, 'reconciliation'):
            self.d.launch(self.row(child), self.cfg.workspace('dev'))
        db.update(self.conn, child, status='running')
        with self.assertRaisesRegex(ValueError, 'reconciliation'):
            res.acquire(self.cfg, self.conn, self.row(child), 'unity_batch')
        # A crash inside the transaction leaves only the original intent.
        self.conn.execute("UPDATE operations SET detail=json_set(detail,'$.phase','recorded') WHERE kind=?",
                          (inv.OP_KIND,))
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'ambiguous')
        with self.assertRaisesRegex(ValueError, 'reconciliation'):
            res.reserve_contract(self.cfg, self.conn, self.row(child))
        self.assertTrue((main / 'keep').exists())

    def pending_and_fresh(self):
        def populate(path):
            folder = path / 'Library' / 'Artifacts' / 'ab'
            folder.mkdir(parents=True)
            (folder / 'object').touch()
        _, first = self.root('done')
        populate(first)
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        target = next(first.parent.glob(inv.RECLAIM_PREFIX + '*'))
        tid, stage = self.root('done')
        populate(stage)
        return tid, stage / 'Library', target

    def test_retargeted_busy_checkout_protects_original_on_restart(self):
        self.retarget_busy('enrolled')

    def test_retargeted_disabled_checkout_with_lease(self):
        self.retarget_busy('disabled')

    def test_retargeted_existing_checkout_with_lease(self):
        self.retarget_busy('existing')

    def retarget_busy(self, mode, move_project=False):
        tid, fresh, target = self.pending_and_fresh()
        raw = self.cfg.raw['workspaces']
        base = self.tmp / 'original'
        base.mkdir()
        raw['other'] = dict(raw['dev'], path=str(base))
        active = self.queued(workspace='other')
        project = base / raw['other']['staging_root'] / f'task-{active}' / 'Unity'
        if mode == 'disabled':
            raw['other']['library_cleanup'] = False
        if mode != 'enrolled':
            project.mkdir(parents=True)
        res.reserve_contract(self.cfg, self.conn, self.row(active))
        db.update(self.conn, active, status='running')
        res.acquire(self.cfg, self.conn, self.row(active), 'unity_batch')
        self.assertEqual(bool(self.by_root()[active]['_reservation']), mode == 'enrolled')
        (project / 'Temp').mkdir()
        (project / 'Temp' / 'UnityLockfile').touch()
        new = self.tmp / 'elsewhere'
        new.mkdir()
        if move_project:
            project.rename(new / 'moved')
            project.mkdir()
            project = new / 'moved'
        else:
            raw['other']['path'] = str(new)
        for cache in (fresh, target):
            (project / 'Library').symlink_to(cache)
            self.assertFalse(self.by_root()[tid]['auto_reclaim'])
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
            self.assertTrue((project / 'Library' / 'ArtifactDB').exists())
            (project / 'Library').unlink()

    def test_canonical_library_protected_without_editor_visibility(self):
        tid, fresh, target = self.pending_and_fresh()
        (self.ws / 'Temp').mkdir(exist_ok=True)
        (self.ws / 'Temp' / 'UnityLockfile').touch()
        for cache in (fresh, target):
            (self.ws / 'Library').symlink_to(cache)
            self.assertFalse(self.by_root()[tid]['auto_reclaim'])
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
            self.assertTrue((self.ws / 'Library' / 'ArtifactDB').exists())
            (self.ws / 'Library').unlink()

    def test_shared_subtrees_in_canonical_and_running_library(self):
        tid, fresh, target = self.pending_and_fresh()
        active, project = self.root('running')
        res.acquire(self.cfg, self.conn, self.row(active), 'unity_batch')
        (self.ws / 'Library').mkdir()
        for path in (self.ws, project):
            (path / 'Temp').mkdir(exist_ok=True)
            (path / 'Temp' / 'UnityLockfile').touch()
            for cache in (fresh, target):
                link = path / 'Library' / 'Artifacts'
                link.symlink_to(cache / 'Artifacts')
                with patch.object(inv, '_unity_projects', return_value={tuple(inv._ident(path.stat()))}), \
                        patch.object(inv, '_empty_dir') as remove:
                    self.assertFalse(self.by_root()[tid]['auto_reclaim'])
                    self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
                    remove.assert_not_called()
                self.assertTrue((link / 'ab' / 'object').exists())
                link.unlink()

    def test_repeat_editor_path_never_overwrites_first_observation(self):
        tid, fresh, target = self.pending_and_fresh()
        active, project = self.root('running')
        res.acquire(self.cfg, self.conn, self.row(active), 'unity_batch')
        editors = inv._Editors()
        editors.paths.add(project)
        editors.add(tuple(inv._ident(project.stat())))
        original = inv._plain_tree
        for cache in (fresh, target):
            link = project / 'Library' / 'Artifacts'

            def inject(fd, path, guard):
                result = original(fd, path, guard)
                if os.path.samestat(os.fstat(fd), link.parent.stat()) and not link.is_symlink():
                    link.symlink_to(cache / 'Artifacts')
                    self.addCleanup(os.close, os.open(link, os.O_RDONLY))
                return result

            with patch.object(inv, '_plain_tree', side_effect=inject), patch.object(
                    inv, '_unity_projects', return_value=editors), patch.object(inv, '_empty_dir') as remove:
                self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
                self.assertFalse(self.by_root()[tid]['auto_reclaim'])
                remove.assert_not_called()
            self.assertTrue((link / 'ab' / 'object').is_file())
            link.unlink()

    def test_reacquisition_cannot_identify_replaced_project(self):
        tid, fresh, target = self.pending_and_fresh()
        raw = self.cfg.raw['workspaces']
        raw['off'] = dict(raw['dev'], library_cleanup=False)
        active = self.queued(workspace='off')
        res.reserve_contract(self.cfg, self.conn, self.row(active))
        db.update(self.conn, active, status='running')
        lease = res.acquire(self.cfg, self.conn, self.row(active), 'unity_batch')
        project = self.ws / raw['off']['staging_root'] / f'task-{active}' / 'Unity'
        (project / 'Library').mkdir(parents=True)
        (project / 'Library' / 'Artifacts').symlink_to(fresh / 'Artifacts')
        (project / 'Library' / 'Bee').symlink_to(target / 'Artifacts')
        project.rename(self.tmp / 'open-project')
        project.mkdir()
        res.reserve_contract(self.cfg, self.conn, self.row(active))
        self.assertEqual(res.acquire(self.cfg, self.conn, self.row(active), 'unity_batch'), lease)
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        with patch.object(inv, '_empty_dir') as remove:
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
            remove.assert_not_called()

    def test_new_external_editor_invalidates_recursive_coverage(self):
        tid, fresh, target = self.pending_and_fresh()
        external = self.tmp / 'external'
        (external / 'Library').mkdir(parents=True)
        (external / 'Library' / 'Artifacts').symlink_to(fresh / 'Artifacts')
        (external / 'Library' / 'Bee').symlink_to(target / 'Artifacts')
        editors = inv._Editors()
        editors.paths.add(external)
        editors.add(tuple(inv._ident(external.stat())))
        original = inv._plain_tree
        visible = []

        def appear(*args):
            result = original(*args)
            visible.append(True)
            return result

        with patch.object(inv, '_plain_tree', side_effect=appear), patch.object(
                inv, '_unity_projects', side_effect=lambda: editors if visible else set()), patch.object(
                inv, '_empty_dir') as remove:
            self.assertFalse(self.by_root()[tid]['auto_reclaim'])
            visible.clear()
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
            remove.assert_not_called()
        self.assertTrue((external / 'Library' / 'Bee' / 'ab' / 'object').exists())

    def test_external_editor_appears_at_rename(self):
        _, stage = self.root('done')
        external = self.tmp / 'external'
        (external / 'Library').mkdir(parents=True)
        editors = inv._Editors()
        real = inv._move

        def race(src, dst, source, dest):
            if src == 'Library':
                (external / 'Library' / 'Artifacts').symlink_to(stage / 'Library')
                editors.paths.add(external)
                editors.add(tuple(inv._ident(external.stat())))
            real(src, dst, source, dest)

        with patch.object(inv, '_move', side_effect=race), patch.object(
                inv, '_unity_projects', return_value=editors):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'skipped')
            self.assertTrue((external / 'Library' / 'Artifacts' / 'ArtifactDB').exists())

    def test_project_identity_does_not_count_as_scanned_library(self):
        tid, fresh, target = self.pending_and_fresh()
        active, busy = self.root('running')
        res.acquire(self.cfg, self.conn, self.row(active), 'unity_batch')
        alias = self.ws / 'legacy'
        alias.symlink_to(busy / 'Library')
        self.cfg.raw['workspaces']['dev']['staging'] = {'fake': 'legacy'}
        (busy / 'Library' / 'Artifacts').symlink_to(fresh / 'Artifacts')
        (busy / 'Library' / 'Bee').symlink_to(target / 'Artifacts')
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        with patch.object(inv, '_empty_dir') as remove:
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
            remove.assert_not_called()

    def test_disabled_reservation_retains_moved_project_identity(self):
        self.retarget_busy('disabled', move_project=True)

    def test_existing_reservation_retains_moved_project_identity(self):
        self.retarget_busy('existing', move_project=True)

    def test_link_after_subtree_scan_defers_fresh_and_recovered_cleanup(self):
        _, fresh, target = self.pending_and_fresh()
        main = self.ws / 'Library'
        folder = main / 'Bee'
        folder.mkdir(parents=True)
        original = inv._plain_tree
        for cache in (target, fresh):
            link = folder / 'shared'

            def swap(fd, path, guard):
                result = original(fd, path, guard)
                if os.path.samestat(os.fstat(fd), folder.stat()) and not link.is_symlink():
                    link.symlink_to(cache / 'Artifacts')
                    self.addCleanup(os.close, os.open(link, os.O_RDONLY))
                return result

            with patch.object(inv, '_plain_tree', side_effect=swap), patch.object(inv, '_empty_dir') as remove:
                self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
                remove.assert_not_called()
            self.assertTrue((link / 'ab' / 'object').is_file())
            link.unlink()

    def test_nested_link_added_at_rename_keeps_unverified_detachment(self):
        _, stage = self.root('done')
        (stage / 'Library' / 'Artifacts').mkdir()
        (stage / 'Library' / 'Artifacts' / 'keep').touch()
        main = self.ws / 'Library'
        main.mkdir()
        real = inv._move
        opened = []

        def race(*args):
            link = main / 'Artifacts'
            link.symlink_to(stage / 'Library' / 'Artifacts')
            opened.append(os.open(link, os.O_RDONLY))
            self.addCleanup(os.close, opened[0])
            real(*args)

        with patch.object(inv, '_move', side_effect=race):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'ambiguous')
        (main / 'Artifacts').unlink()
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertIn('keep', os.listdir(opened[0]))

    def test_restore_substitution_after_subtree_scan_blocks_admission(self):
        self.change_restored('during')

    def test_restart_substitution_after_subtree_scan_blocks_admission(self):
        self.change_restored('during-restart')

    def test_nested_link_inside_restored_inode_blocks_reuse(self):
        self.change_restored('link')

    def test_recovery_rechecks_entire_restored_manifest(self):
        self.change_restored('crash')

    def test_editor_change_on_restore_never_detaches_again(self):
        self.change_restored('editor')

    def change_restored(self, mode):
        root, stage = self.root('done')
        library = stage / 'Library'
        identity = library.stat()
        shared = self.ws / 'Library' / 'Artifacts'
        shared.mkdir(parents=True)
        (shared / 'keep').touch()
        nested = library / 'Artifacts' / 'ab'
        nested.mkdir(parents=True)
        (nested / 'object').touch()
        real = inv._move
        calls = []

        def race(src, dst, source, dest):
            calls.append(src)
            real(src, dst, source, dest)
            if dst != 'Library':
                return
            if mode == 'during-restart':
                raise RuntimeError('lost restore transaction')
            if mode == 'during':
                return
            if mode == 'editor':
                (library / 'SourceAssetDB').touch()
            else:
                nested.rename(self.tmp / 'original')
                nested.symlink_to(shared)
                if mode == 'crash':
                    raise RuntimeError('lost restore transaction')

        original = inv._manifest

        def mutate(fd, **kwargs):
            result = original(fd, **kwargs)
            if (mode.startswith('during') and kwargs.get('guard') is not None
                    and os.path.samestat(os.fstat(fd), nested.parent.stat())):
                nested.rename(self.tmp / 'original')
                nested.symlink_to(shared)
            return result

        visitor = patch.object(inv, '_manifest', side_effect=mutate)
        visitor.start()
        self.addCleanup(visitor.stop)
        with self.at_final_stat(lambda: ((stage / 'Temp').mkdir(), (stage / 'Temp' / 'UnityLockfile').touch())), \
                patch.object(inv, '_move', side_effect=race):
            result = inv.reclaim_libraries(self.cfg, self.conn)[0]
        if mode in ('crash', 'during-restart'):
            self.assertEqual(result['outcome'], 'failed')
            inv.operations.interrupted(self.conn)
            result = inv.reclaim_libraries(self.cfg, self.conn)[0]
        self.assertEqual(result['outcome'], 'ambiguous')
        self.assertEqual(len(calls), 2)
        self.assertTrue(os.path.samestat(identity, library.stat()))
        self.assertTrue((shared / 'keep').exists())
        if mode == 'editor':
            self.assertTrue((library / 'SourceAssetDB').exists())
        child = self.queued('continue', parent_id=root)
        self.d.recover()
        self.d.start_ready()
        self.assertEqual(self.row(child)['status'], 'queued')
        db.update(self.conn, child, status='running')
        with self.assertRaisesRegex(ValueError, 'reconciliation'):
            res.acquire(self.cfg, self.conn, self.row(child), 'unity_batch')

    def test_new_alias_at_detachment_preserves_open_cache(self):
        _, stage = self.root('done')
        active, project = self.root('running')
        res.acquire(self.cfg, self.conn, self.row(active), 'unity_batch')
        (project / 'Temp').mkdir()
        (project / 'Temp' / 'UnityLockfile').touch()
        (project / 'Library').rename(project / 'own')
        real = inv._move
        opened = []

        def race(src, dst, source, dest):
            if src == 'Library':
                (project / 'Library').symlink_to(stage / 'Library')
                fd = os.open(project / 'Library', os.O_RDONLY)
                self.addCleanup(os.close, fd)
                opened.append(fd)
            real(src, dst, source, dest)

        with patch.object(inv, '_move', side_effect=race), patch.object(
                inv, '_unity_projects', return_value={tuple(inv._ident(project.stat()))}):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'skipped')
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertIn('ArtifactDB', os.listdir(opened[0]))
        self.assertTrue(os.path.samestat(os.fstat(opened[0]), (project / 'Library').stat()))

    def test_inaccessible_active_alias_blocks_sweep_and_recovery(self):
        self.enable()
        _, first = self.root('done')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        target = next(first.parent.glob(inv.RECLAIM_PREFIX + '*'))
        tid, stage = self.root('done')
        parent = self.ws / 'inaccessible'
        parent.mkdir()
        (parent / 'alias').symlink_to(stage)
        running = self.submit('running')
        db.update(self.conn, running, status='running')
        self.conn.execute('INSERT INTO writer_workstreams VALUES (?,?,?,?,?)',
                          (running, 'dev', 'legacy', 'inaccessible/alias', time.time()))
        parent.chmod(0)
        try:
            self.assertIsNone(inv._copy_key(parent / 'alias'))
            row = self.by_root()[tid]
            self.assertFalse(row['auto_reclaim'] or row['retire_candidate'] or row['library_reclaimable'])
            self.assertEqual([r['outcome'] for r in inv.reclaim_libraries(self.cfg, self.conn)], ['deferred'])
        finally:
            parent.chmod(0o700)
        self.assertTrue((parent / 'alias').samefile(stage))
        self.assertTrue((stage / 'Library' / 'ArtifactDB').exists())
        self.assertTrue((target / 'ArtifactDB').exists())

    def test_rollback_rejects_target_swapped_during_editor_inspection(self):
        self.enable()
        _, stage = self.root('done')
        unrelated = self.tmp / 'main-library'
        unrelated.mkdir()
        (unrelated / 'keep').touch()
        def inspect():
            target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'), None)
            if not target:
                return set()
            target.rename(self.tmp / 'original')
            target.symlink_to(unrelated)
            return {tuple(inv._ident(stage.stat()))}
        with patch.object(inv, '_unity_projects', side_effect=inspect):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'ambiguous')
        self.assertFalse(os.path.lexists(stage / 'Library'))
        self.assertTrue((self.tmp / 'original' / 'ArtifactDB').exists())
        self.assertTrue((unrelated / 'keep').exists())
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])

    def test_failed_ambiguity_event_cannot_enable_restart_deletion(self):
        self.enable()
        _, stage = self.root('done')
        original = inv._move
        def race(*args):
            original(*args)
            (stage / 'Library').mkdir()
            (stage / 'Temp').mkdir()
            (stage / 'Temp' / 'UnityLockfile').touch()
        self.conn.execute("CREATE TEMP TRIGGER fail_ambiguity BEFORE INSERT ON events "
                          "WHEN NEW.kind='staging_library_reclaim_ambiguous' "
                          "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        with patch.object(inv, '_move', side_effect=race):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'failed')
        self.conn.execute('DROP TRIGGER fail_ambiguity')
        (stage / 'Temp' / 'UnityLockfile').unlink()
        inv.operations.interrupted(self.conn)
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        self.assertTrue(next(stage.parent.glob(inv.RECLAIM_PREFIX + '*/ArtifactDB')).exists())
        self.assertTrue((stage / 'Library').is_dir())

    def test_cache_files_cannot_be_directories_or_vice_versa(self):
        self.enable()
        for name in ('SourceAssetDB', 'ShaderCache.db', 'UndoData.bin', 'Bee'):
            tid, stage = self.root('done')
            suspect = stage / 'Library' / name
            if name == 'Bee':
                suspect.touch()
            else:
                suspect.mkdir()
                (suspect / 'evidence').touch()
            self.assertFalse(self.by_root()[tid]['auto_reclaim'])
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
            self.assertTrue(suspect.exists())

    def test_preserve_nested_evidence_before_and_during_detachment(self):
        self.enable()
        tid, stage = self.root('done')
        nested = stage / 'Library' / 'Bee' / 'work'
        nested.mkdir(parents=True)
        report = nested / 'LastBuild.buildreport'
        report.touch()
        self.assertFalse(self.by_root()[tid]['auto_reclaim'])
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn), [])
        report.unlink()
        with self.at_final_stat(report.touch):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'ambiguous')
        target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        self.assertTrue((target / 'Bee' / 'work' / report.name).exists())
        self.assertTrue((target / 'ArtifactDB').exists())

    def test_recovery_rejects_new_or_changed_nested_files(self):
        self.enable()
        stages = []
        for _ in range(3):
            _, stage = self.root('done')
            stages.append(stage)
            folder = stage / 'Library' / 'Artifacts' / 'ab'
            folder.mkdir(parents=True)
            (folder / 'original').write_bytes(b'cache')
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        for stage, name in zip(stages, ['original', 'new', 'LastBuild.buildreport']):
            target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
            (target / 'Artifacts' / 'ab' / name).write_text('evidence')
        result = inv.reclaim_libraries(self.cfg, self.conn)
        self.assertEqual([r['outcome'] for r in result], ['ambiguous'] * 3)
        for stage in stages:
            target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
            self.assertTrue(any(f.read_text() == 'evidence' for f in (target / 'Artifacts' / 'ab').iterdir()))

    def test_interrupted_nested_subset_can_finish_and_release_manifest(self):
        self.enable()
        _, stage = self.root('done')
        folder = stage / 'Library' / 'Bee' / 'work'
        folder.mkdir(parents=True)
        (folder / 'one').touch()
        (folder / 'two').touch()
        with self.interrupt():
            inv.reclaim_libraries(self.cfg, self.conn)
        target = next(stage.parent.glob(inv.RECLAIM_PREFIX + '*'))
        (target / 'Bee' / 'work' / 'one').unlink()
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'recovered')
        self.assertFalse(target.exists())
        self.assertFalse(self.conn.execute("SELECT 1 FROM staging_manifests").fetchone())

    def test_exclusive_move_does_not_replace_empty_destination(self):
        a, b = self.tmp / 'a', self.tmp / 'b'
        a.mkdir()
        b.mkdir()
        before = [p.stat().st_ino for p in (a, b)]
        fd = os.open(self.tmp, inv._DIR)
        try:
            with self.assertRaises(FileExistsError):
                inv._move('a', 'b', fd, fd)
        finally:
            os.close(fd)
        self.assertEqual([p.stat().st_ino for p in (a, b)], before)

    def test_late_database_writer_cannot_acquire_lease_at_rename(self):
        self.enable()
        tid, _ = self.root('done')
        other = sqlite3.connect(self.cfg.db_path, timeout=0)
        self.addCleanup(other.close)
        observed = []
        real = inv._move

        def racing_writer(*args):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                other.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) '
                              'VALUES (?,?,?,?,?)', (tid, tid, 'host', 'unity_batch', time.time()))
            observed.append(True)
            real(*args)

        with patch.object(inv, '_move', side_effect=racing_writer):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'removed')
        self.assertEqual(observed, [True])

    def test_final_event_error_is_reconciled_once(self):
        self.enable()
        self.root('done')
        real = db.event
        def fail(conn, task, kind, detail):
            if kind == 'staging_library_reclaimed':
                raise sqlite3.OperationalError('write interrupted')
            return real(conn, task, kind, detail)
        with patch.object(db, 'event', side_effect=fail):
            self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'failed')
        self.assertFalse(self.events('staging_library_reclaimed'))
        self.assertEqual(inv.reclaim_libraries(self.cfg, self.conn)[0]['outcome'], 'already_removed')
        self.assertEqual(len(self.events('staging_library_reclaimed')), 1)

    def test_daemon_tick_sweeps_finished_roots(self):
        self.enable()
        _, stage = self.root('done')
        self.d.tick()
        self.assertFalse((stage / 'Library').exists())

    def test_config_rejects_non_boolean_library_cleanup(self):
        for value in ('yes', 0, 1):
            self.cfg.raw['workspaces']['dev']['library_cleanup'] = value
            self.assertIn('library_cleanup must be true or false', ' | '.join(self.cfg.check()))


@unittest.skipUnless(sys.platform == 'darwin', 'APFS clone accounting')
class ApfsUsageTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_clone_counts_once_not_per_copy(self):
        a = self.tmp / 'a' / 'big.bin'
        a.parent.mkdir()
        a.write_bytes(b'\x01' * (4 << 20))
        b = self.tmp / 'b'
        if subprocess.run(['cp', '-cR', str(a.parent), str(b)], capture_output=True).returncode:
            self.skipTest('volume does not support clonefile')
        alone = inv.usage([a.parent])
        both = inv.usage([a.parent, b])
        if alone is None:
            self.skipTest('getattrlist clone attributes unavailable')
        self.assertEqual(alone['private'], 0)        # the clone still holds the blocks
        self.assertEqual(alone['est_freed'], 0)
        self.assertGreaterEqual(both['est_freed'], 4 << 20)  # deleting both frees them once
        self.assertLess(both['est_freed'], 2 * (4 << 20) + 65536)

    def test_unshared_file_is_private(self):
        f = self.tmp / 'solo.bin'
        f.write_bytes(b'\x02' * (1 << 20))
        got = inv.usage([f])
        if got is None:
            self.skipTest('getattrlist clone attributes unavailable')
        self.assertGreaterEqual(got['private'], 1 << 20)
        self.assertEqual(got['private'], got['est_freed'])


if __name__ == '__main__':
    unittest.main()
