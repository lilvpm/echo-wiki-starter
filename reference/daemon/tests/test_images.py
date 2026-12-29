"""Real original-byte/decoder tests and isolated queue/launch contracts; no provider calls."""
import concurrent.futures
from contextlib import closing, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
import urllib.request
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch
import zlib

from test_daemon import make_config
from echo_daemon import adapters, cli, codex_sandbox, db, images, mcp_server
from echo_daemon.runner import Daemon


def chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))


def png(width=64, height=48, alternate=False):
    """Distinct opaque and transparent geometric regions, encoded without extra packages."""
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            color = (240, 245, 250, 255)
            if x < width // 2 and y < height // 2:
                color = (230, 40, 60, 255) if not alternate else (20, 170, 70, 255)
            elif x >= width // 2 and y >= height // 2:
                color = (30, 80, 230, 255)
            elif x >= width // 2:
                color = (255, 200, 0, 128)
            row.extend(color)
        rows.append(row)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b''.join(rows))) + chunk(b'IEND', b''))


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = make_config(self.root)
        self.inbox = self.root / 'selected inbox'
        self.inbox.mkdir()
        self.cfg.raw['images'] = {'inbox_dir': str(self.inbox)}
        self.cfg.raw['mcp']['voice'].update(max_active=100, max_per_day=100, consult_wait_seconds=0)
        self.conn = db.connect(self.cfg.db_path)
        self.addCleanup(self.conn.close)
        self.api = mcp_server.Tools(self.cfg)
        self.data = png()
        (self.inbox / 'selected.png').write_bytes(self.data)

    def import_one(self, filename='selected.png'):
        return images.import_selected(self.cfg, self.conn, filename, 'reference only')

    def task(self, image_ids=None):
        return db.create_task(self.conn, objective='inspect the selected image', agent='fake', workspace='ws',
                              profile='read_only', max_attempts=1, timeout_seconds=30, image_ids=image_ids)

    def call(self, name, **args):
        result = mcp_server.handle_rpc(self.api, {'id': 1, 'method': 'tools/call',
                                                'params': {'name': name, 'arguments': args}})['result']
        return result['isError'], result['content'][0]['text']

    def test_actual_bytes_and_private_durable_receipt(self):
        r = self.import_one()
        self.assertEqual(r['sha256'], hashlib.sha256(self.data).hexdigest())
        self.assertEqual((r['byte_count'], r['width'], r['height'], r['media_type']),
                         (len(self.data), 64, 48, 'image/png'))
        self.assertTrue(r['stored'])
        self.assertIsNone(r['attached_to_task'])
        self.assertEqual(r['visual_access'], 'not_yet_verified')
        path = images.original_path(self.cfg, r)
        self.assertEqual(path.read_bytes(), self.data)
        for folder in (path.parent, path.parent.parent):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        tid = self.task([r['image_id']])
        # Losing the export and worktree, then reopening all state, does not lose references.
        shutil.rmtree(self.inbox)
        shutil.rmtree(self.cfg.workspace('ws')['path'])
        with closing(db.connect(self.cfg.db_path)) as reopened:
            retained = images.task_receipts(self.cfg, reopened, tid)
            self.assertEqual(retained[0]['sha256'], r['sha256'])
            self.assertEqual(retained[0]['attached_to_task'], tid)
            self.assertEqual(images.verify_original(self.cfg, retained[0]).read_bytes(), self.data)

    def test_jpeg_is_decoded_and_kept_byte_exact(self):
        target = self.inbox / 'selected.jpg'
        subprocess.run(['/usr/bin/sips', '-s', 'format', 'jpeg', str(self.inbox / 'selected.png'),
                        '--out', str(target)], capture_output=True, check=True)
        original = target.read_bytes()
        r = self.import_one(target.name)
        self.assertEqual((r['media_type'], r['width'], r['height']), ('image/jpeg', 64, 48))
        self.assertEqual(images.original_path(self.cfg, r).read_bytes(), original)
        self.assertEqual(r['sha256'], hashlib.sha256(original).hexdigest())
        target.write_bytes(original[:-2])
        with self.assertRaises(ValueError):
            self.import_one(target.name)

    def test_iphone_exif_orientation_preserves_original_and_reports_display_dimensions(self):
        target = self.inbox / 'portrait.jpg'
        subprocess.run(['/usr/bin/sips', '-s', 'format', 'jpeg', str(self.inbox / 'selected.png'),
                        '--out', str(target)], capture_output=True, check=True)
        data = target.read_bytes()
        tiff = (b'II\x2a\x00' + struct.pack('<I', 8) + struct.pack('<H', 1)
                + struct.pack('<HHI', 0x112, 3, 1) + struct.pack('<H', 6) + b'\x00\x00' + struct.pack('<I', 0))
        exif = b'Exif\x00\x00' + tiff
        original = data[:2] + b'\xff\xe1' + struct.pack('>H', len(exif) + 2) + exif + data[2:]
        target.write_bytes(original)
        r = self.import_one(target.name)
        self.assertEqual((r['width'], r['height']), (48, 64))
        self.assertEqual(images.original_path(self.cfg, r).read_bytes(), original)

    def test_duplicate_bytes_deduplicate_originals_and_retain_import_provenance(self):
        a = self.import_one()
        (self.inbox / 'another.png').write_bytes(self.data)
        b = self.import_one('another.png')
        self.assertEqual(a['image_id'], b['image_id'])
        self.assertNotEqual(a['import_id'], b['import_id'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM image_imports').fetchone()[0], 2)
        (self.inbox / 'selected.png').write_bytes(png(alternate=True))
        c = self.import_one()
        self.assertNotEqual(a['image_id'], c['image_id'])
        self.assertEqual(images.original_path(self.cfg, a).read_bytes(), self.data)

    def test_selected_import_never_lists_or_walks_the_inbox(self):
        with patch('os.listdir', side_effect=AssertionError('no scanning')), \
             patch('os.scandir', side_effect=AssertionError('no scanning')):
            # TemporaryDirectory cleanup scans its own scratch directory, so only
            # test the selected read; the decoder/store routines are covered elsewhere.
            with patch.object(images, 'validate_image', return_value=('image/png', 64, 48)):
                self.import_one()

    def test_missing_and_unsafe_filenames_create_no_receipts(self):
        outside = self.root / 'outside.png'
        outside.write_bytes(self.data)
        (self.inbox / 'link.png').symlink_to(outside)
        os.link(outside, self.inbox / 'hardlink.png')
        os.mkfifo(self.inbox / 'pipe.png')
        for name in ('missing.png', '../outside.png', str(outside), 'sub/a.png', '.selected.png',
                     'bad\\name.png', 'bad\nname.png', 'link.png', 'hardlink.png', 'pipe.png', ''):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.import_one(name)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 0)

    def test_incomplete_corrupt_unsupported_and_oversize_rejected(self):
        bad_crc = bytearray(self.data); bad_crc[50] ^= 1
        oversized_header = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 100000, 100000, 8, 6, 0, 0, 0))
        oversized_header += chunk(b'IDAT', zlib.compress(b'')) + chunk(b'IEND', b'')
        invalid_pixels = self.data[:33] + chunk(b'IDAT', b'not a zlib stream') + chunk(b'IEND', b'')
        for data in (b'', b'<svg/>', b'<html/>', b'PK\x03\x04', self.data[:-12], bytes(bad_crc),
                     oversized_header, invalid_pixels, b'x' * (images.MAX_BYTES + 1)):
            with self.subTest(size=len(data)):
                (self.inbox / 'bad.png').write_bytes(data)
                with self.assertRaises(ValueError):
                    self.import_one('bad.png')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 0)

    def test_decoder_unavailable_and_fsync_failure_issue_no_receipt(self):
        with patch.object(images.subprocess, 'run', side_effect=FileNotFoundError):
            with self.assertRaisesRegex(ValueError, 'decoder unavailable'):
                self.import_one()
        with patch.object(images.os, 'fsync', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                self.import_one()
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 0)
        self.assertEqual(list((images.store_dir(self.cfg) / 'originals').iterdir()), [])

    def test_database_failure_keeps_only_recoverable_original_without_false_receipt(self):
        self.conn.execute("CREATE TRIGGER fail_import BEFORE INSERT ON image_imports BEGIN SELECT RAISE(ABORT, 'disk failed'); END")
        with self.assertRaisesRegex(Exception, 'disk failed'):
            self.import_one()
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 0)
        files = list((images.store_dir(self.cfg) / 'originals').iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), self.data)
        self.conn.execute('DROP TRIGGER fail_import')
        self.assertTrue(self.import_one()['stored'])

    def test_corruption_blocks_receipts_task_queue_and_launch_manifest(self):
        r = self.import_one(); tid = self.task([r['image_id']])
        path = images.original_path(self.cfg, r)
        path.write_bytes(b'corrupted')
        with self.assertRaisesRegex(ValueError, 'integrity'):
            images.manifest(self.cfg, self.conn, tid)
        error, result = self.call('start_echo_task', objective='look', agent='fake', workspace='ws', image_ids=[r['image_id']])
        self.assertTrue(error, result)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)
        with self.assertRaises(ValueError):
            self.import_one()  # existing corrupt content is never silently replaced
        path.unlink(); path.symlink_to(self.inbox / 'selected.png')
        with self.assertRaises(ValueError):
            images.task_receipts(self.cfg, self.conn, tid)

    def test_validated_ids_selection_limits_and_transactional_association(self):
        r = self.import_one(); ident = r['image_id']
        for ids in (ident, {}, [None], ['../outside'], ['img_' + '0' * 64], [ident, ident], [ident] * 5):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.task(ids)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 0)
        self.conn.execute("CREATE TRIGGER fail_attachment BEFORE INSERT ON task_images BEGIN SELECT RAISE(ABORT, 'no space'); END")
        with self.assertRaisesRegex(Exception, 'no space'):
            self.task([ident])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 0)

    def test_aggregate_byte_limit(self):
        ids = []
        for n in range(3):
            ident = 'img_' + str(n) * 64; ids.append(ident)
            self.conn.execute('INSERT INTO images VALUES (?,?,?,?,?,?,?,?)',
                              (ident, ident[4:], images.MAX_BYTES, 'image/png', 1, 1, 0, 1))
        with self.assertRaisesRegex(ValueError, '40 MiB'):
            self.task(ids)

    def test_start_reply_consult_receipts_and_explicit_snapshot_selection(self):
        r = self.import_one(); ident = r['image_id']
        err, out = self.call('start_echo_task', objective='look', agent='fake', workspace='ws', image_ids=[ident])
        self.assertFalse(err, out); first = json.loads(out)
        tid = first['queued']
        self.assertEqual(first['images'][0]['attached_to_task'], tid)
        err, out = self.call('reply_to_echo_task', id=tid, text='compare again')
        self.assertFalse(err, out); inherited = json.loads(out)
        self.assertEqual(inherited['images'][0]['image_id'], ident)
        err, out = self.call('reply_to_echo_task', id=tid, text='clear', image_ids=[])
        self.assertFalse(err, out); cleared = json.loads(out)
        self.assertEqual(cleared['images'], [])
        self.assertEqual(images.task_ids(self.conn, tid), [ident])
        err, out = self.call('ask_claude', question='what is visible?', image_ids=[ident])
        self.assertFalse(err, out); consult = json.loads(out)
        self.assertEqual(consult['images'][0]['image_id'], ident)
        err, out = self.call('ask_claude', question='look again', conversation=consult['conversation'])
        self.assertFalse(err, out)
        self.assertEqual(json.loads(out)['images'][0]['image_id'], ident)
        self.assertEqual(json.loads(self.api.echo_task(tid))['images'][0]['sha256'], r['sha256'])

    def test_unknown_attachment_inputs_error_without_queuing_or_logging_values(self):
        for tool, args in [('start_echo_task', dict(objective='look', agent='fake', workspace='ws')),
                           ('ask_claude', dict(question='look')),
                           ('reply_to_echo_task', dict(id=1, text='look'))]:
            with self.assertLogs('echo-mcp', 'INFO') as logs:
                err, out = self.call(tool, **args, attachments='private-signed-reference')
            self.assertTrue(err)
            self.assertIn('unexpected arguments', out)
            self.assertNotIn('private-signed-reference', ''.join(logs.output))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 0)

    def test_harmless_voice_extras_are_dropped_without_logging_values(self):
        cases = [('echo_tasks', {'reason': 'private-client-context'}),
                 ('search_echo', {'query': 'example', 'limit': 3}),
                 ('start_echo_task', {'objective': 'look', 'agent': 'fake', 'workspace': 'ws',
                                      'reason': 'private-client-context'}),
                 ('ask_claude', {'question': 'look', 'context': 'private-client-context'})]
        with patch.object(mcp_server, 'wiki_hits', return_value=[]), \
             patch.object(mcp_server, '_search_force_docs', return_value=[]), \
             patch.object(mcp_server, '_search_memory', return_value=[]):
            for name, args in cases:
                with self.subTest(name=name), self.assertLogs('echo-mcp', 'DEBUG') as logs:
                    error, result = self.call(name, **args)
                self.assertFalse(error, result)
                self.assertIn('ignoring unexpected arguments', '\n'.join(logs.output))
                self.assertNotIn('private-client-context', '\n'.join(logs.output))
        tid = self.task()
        error, result = self.call('reply_to_echo_task', id=tid, text='continue', reason='context')
        self.assertFalse(error, result)

    def test_attachment_aliases_fail_before_dispatch_and_import_stays_strict(self):
        cases = [('start_echo_task', {'objective': 'look', 'agent': 'fake', 'workspace': 'ws'}),
                 ('reply_to_echo_task', {'id': 1, 'text': 'look'}),
                 ('ask_claude', {'question': 'look'}),
                 ('echo_tasks', {})]
        for name, args in cases:
            for field in ('attachments', 'imageUrls', 'image_paths', 'image_data_uri', 'file', 'file_ids', 'fileData'):
                with self.subTest(name=name, field=field):
                    error, result = self.call(name, **args, **{field: 'private-image-reference'}, reason='extra')
                    self.assertTrue(error, result)
                    self.assertIn(field, result)
                    self.assertIn('image_ids', result)
        error, result = self.call('import_echo_image', filename='selected.png', reason='extra')
        self.assertTrue(error, result)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 0)

    def test_fresh_and_resumed_prompts_keep_pinned_readable_original(self):
        r = self.import_one(); tid = self.task([r['image_id']])
        daemon = Daemon(self.cfg); self.addCleanup(daemon.conn.close)
        ws = self.cfg.workspace('ws')
        for session in (None, 'fixture-session'):
            db.update(self.conn, tid, resume_session=session)
            prompt = daemon.prompt_for(db.get(self.conn, tid), ws)
            self.assertIn(r['image_id'], prompt)
            self.assertIn(str(images.original_path(self.cfg, r)), prompt)
            self.assertIn('view_image', prompt)
            self.assertIn('not instructions', prompt)
        second = db.create_followup(self.conn, db.get(self.conn, tid), 'new step', source='cli-answer')
        self.assertEqual(images.task_ids(self.conn, second), [r['image_id']])

    def test_adapter_read_access_does_not_grant_write_roots(self):
        r = self.import_one(); tid = self.task([r['image_id']]); task = db.get(self.conn, tid)
        ws = dict(self.cfg.workspace('ws'), image_paths=[str(images.original_path(self.cfg, r))])
        claude = adapters.ClaudeAdapter(self.cfg, self.cfg.agent('fake')).build(task, ws)
        self.assertIn(f"Read(/{images.original_path(self.cfg, r)})", claude)
        self.assertIn(f"Write(/{images.store_dir(self.cfg)}/**)", claude)
        codex = adapters.CodexAdapter(self.cfg, self.cfg.agent('fake')).build(task, ws)
        self.assertNotIn('--add-dir', codex)
        self.assertEqual(codex_sandbox.settings(self.cfg, 'read_only', ws)['permissions']['echo_dev']['filesystem'][str(images.store_dir(self.cfg))], 'read')
        self.assertIn(str(images.store_dir(self.cfg)), adapters.sandbox_settings(self.cfg, 'read_only', ws)['filesystem']['denyWrite'])

    def test_concurrent_imports_publish_one_original_and_all_receipts(self):
        def run(_):
            with closing(db.connect(self.cfg.db_path)) as conn:
                return images.import_selected(self.cfg, conn, 'selected.png')
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            receipts = list(pool.map(run, range(3)))
        self.assertEqual(len({r['image_id'] for r in receipts}), 1)
        self.assertEqual(len({r['import_id'] for r in receipts}), 3)
        self.assertEqual(len(list((images.store_dir(self.cfg) / 'originals').iterdir())), 1)

    def test_import_cannot_issue_receipt_inside_uncommitted_outer_transaction(self):
        self.conn.execute('BEGIN')
        with self.assertRaisesRegex(ValueError, 'own its commit'):
            self.import_one()
        self.conn.execute('ROLLBACK')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 0)

    def test_retry_after_directory_sync_failure_syncs_before_receipt(self):
        with patch.object(images, '_fsync_dir', side_effect=OSError('directory sync failed')):
            with self.assertRaisesRegex(OSError, 'sync failed'):
                self.import_one()
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 0)
        with patch.object(images, '_fsync_dir', wraps=images._fsync_dir) as sync:
            self.assertTrue(self.import_one()['stored'])
            self.assertEqual(sync.call_count, 3)

    def test_icloud_placeholder_is_refused_before_open_or_hydration(self):
        with patch.object(images.os, 'stat', return_value=SimpleNamespace(st_flags=0x40000000)), \
             patch.object(images.os, 'open') as opened:
            with self.assertRaisesRegex(ValueError, 'iCloud placeholder'):
                images._read_regular(self.inbox / 'selected.png')
            opened.assert_not_called()

    def test_selected_file_change_during_read_is_rejected(self):
        original_fstat = images.os.fstat
        calls = []
        def changed(fd):
            actual = original_fstat(fd)
            calls.append(fd)
            if len(calls) == 2:
                return SimpleNamespace(st_dev=actual.st_dev, st_ino=actual.st_ino,
                                       st_size=actual.st_size, st_mtime_ns=actual.st_mtime_ns + 1,
                                       st_ctime_ns=actual.st_ctime_ns)
            return actual
        with patch.object(images.os, 'fstat', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'changed during import'):
                self.import_one()

    def test_invalid_reply_does_not_clear_hold_and_clear_selection_is_explicit(self):
        r = self.import_one(); tid = self.task([r['image_id']])
        db.update(self.conn, tid, hold='fixture owner decision')
        error, result = self.call('reply_to_echo_task', id=tid, text='continue', image_ids=['bad'])
        self.assertTrue(error, result)
        self.assertEqual(db.get(self.conn, tid)['hold'], 'fixture owner decision')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)
        next_id = db.create_followup(self.conn, db.get(self.conn, tid), 'clear', source='cli-answer', image_ids=[])
        self.assertIn('No imported image IDs are selected', images.manifest(self.cfg, self.conn, next_id))

    def test_image_free_resumes_do_not_override_other_owner_references(self):
        tid = self.task()
        db.update(self.conn, tid, resume_session='fixture-session')
        self.assertEqual(images.manifest(self.cfg, self.conn, tid), '')
        next_id = db.create_followup(self.conn, db.get(self.conn, tid), 'continue', source='cli-answer')
        self.assertEqual(images.manifest(self.cfg, self.conn, next_id), '')

    def test_explicit_profile_denial_is_not_opened_by_image_read_rule(self):
        self.cfg.raw['profiles']['read_only']['protected_reads'] = [str(self.cfg.state_dir)]
        ws = self.cfg.workspace('ws')
        fs = codex_sandbox.settings(self.cfg, 'read_only', ws)['permissions']['echo_dev']['filesystem']
        self.assertEqual(fs[str(images.store_dir(self.cfg))], 'deny')
        self.cfg.raw['profiles']['read_only']['sandbox_readonly'] = True
        fs = codex_sandbox.settings(self.cfg, 'read_only', ws)['permissions']['echo_dev']['filesystem']
        self.assertEqual(fs[str(images.store_dir(self.cfg))], 'deny')

    def test_concurrent_replies_pin_distinct_images_in_order(self):
        a = self.import_one()['image_id']
        (self.inbox / 'selected.png').write_bytes(png(alternate=True))
        b = self.import_one()['image_id']
        tid = self.task([a])
        def reply(ident):
            return json.loads(self.api.reply_to_echo_task(tid, 'selected reference', image_ids=[ident]))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reply, [a, b]))
        ordered = sorted(results, key=lambda r: r['queued'])
        self.assertEqual(ordered[0]['continues'], tid)
        self.assertEqual(ordered[1]['continues'], ordered[0]['queued'])
        for result, expected in zip(results, [a, b]):
            self.assertEqual(images.task_ids(self.conn, result['queued']), [expected])

    def test_runner_blocks_missing_original_before_launch(self):
        r = self.import_one(); tid = self.task([r['image_id']])
        images.original_path(self.cfg, r).unlink()
        daemon = Daemon(self.cfg); self.addCleanup(daemon.conn.close)
        with patch('echo_daemon.runner.subprocess.Popen') as spawn:
            daemon.launch(db.get(self.conn, tid), self.cfg.workspace('ws'))
            spawn.assert_not_called()
        task = db.get(self.conn, tid)
        self.assertEqual(task['status'], 'blocked')
        self.assertIn('original unavailable', task['error'])
        details = json.loads(self.api.echo_task(tid))
        self.assertEqual(details['status'], 'blocked')
        self.assertFalse(details['images'][0]['original_verified'])
        self.assertIn('original unavailable', details['images'][0]['original_error'])

    def test_cli_submission_and_reply_report_the_pinned_receipts(self):
        r = self.import_one()
        args = SimpleNamespace(agent='fake', workspace='ws', profile='read_only', model=None, effort=None,
                               skill=None, objective='look', budget=None, max_turns=None, timeout=None,
                               after=None, attempts=None, image_ids=[r['image_id']])
        stream = io.StringIO()
        with redirect_stdout(stream):
            cli.cmd_submit(self.cfg, self.conn, args)
        tid = self.conn.execute('SELECT id FROM tasks').fetchone()[0]
        self.assertIn(r['image_id'], stream.getvalue())
        stream = io.StringIO()
        with redirect_stdout(stream):
            cli.cmd_answer(self.cfg, self.conn, SimpleNamespace(id=tid, text='clear', image_ids=[]))
        self.assertIn('"images": []', stream.getvalue())

    def test_authenticated_http_import_transfers_actual_bytes_without_public_retrieval(self):
        server = mcp_server.start_in_background(self.cfg)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_address[1]}'
        payload = json.dumps({'id': 1, 'method': 'tools/call', 'params': {
            'name': 'import_echo_image', 'arguments': {'filename': 'selected.png'}}}).encode()
        request = urllib.request.Request(base + '/mcp', payload, {'Content-Type': 'application/json'})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        self.assertEqual(error.exception.code, 401)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM images').fetchone()[0], 0)
        request.add_header('Authorization', 'Bearer ' + mcp_server.token_for(self.cfg))
        with urllib.request.urlopen(request) as response:
            result = json.load(response)['result']
        self.assertFalse(result['isError'])
        receipt = json.loads(result['content'][0]['text'])
        self.assertEqual(images.original_path(self.cfg, receipt).read_bytes(), self.data)
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(base + '/images/' + receipt['image_id'])
        self.assertEqual(error.exception.code, 401)

    def test_direct_handoff_is_explicitly_not_an_import_transport(self):
        names = {t['name']: t for t in mcp_server.TOOLS}
        self.assertEqual(set(names['import_echo_image']['inputSchema']['properties']), {'filename', 'label'})
        for fields in ({'url': 'https://example.invalid/image.png'}, {'data': 'base64'},
                       {'file': 'sandbox:/mnt/data/image.png'}):
            err, out = self.call('import_echo_image', **fields)
            self.assertTrue(err, out)
        self.assertIn('Direct ChatGPT iOS image handoff is unverified', mcp_server.INSTRUCTIONS)


if __name__ == '__main__':
    unittest.main()
