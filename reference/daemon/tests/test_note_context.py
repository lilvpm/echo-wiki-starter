"""Offline context regressions. No real provider or live daemon state."""
import contextlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_daemon as fixtures
from echo_daemon import adapters, db, note_context, note_digest, working_notes
from echo_daemon.mcp_server import Tools, TOOLS
from echo_daemon.runner import Daemon


class NoteContextTests(unittest.TestCase):
    setUp = fixtures.DaemonTests.setUp
    submit = fixtures.DaemonTests.submit
    run_until = fixtures.DaemonTests.run_until

    def tearDown(self):
        self.conn.close()
        fixtures.DaemonTests.tearDown(self)

    def prompt(self, tid):
        with patch('echo_daemon.runner.wiki_hits', return_value=[]):
            return self.d.prompt_for(db.get(self.conn, tid), self.cfg.workspace('ws'))

    def received(self, tid, session='session-a', error=None, final='Read the notes.'):
        task = db.get(self.conn, tid)
        log = note_context.stem(self.cfg, task).with_suffix('.jsonl')
        db.update(self.conn, tid, log_path=str(log), attempts=task['attempts'] + 1,
                  session_id=session, status='done')
        note_context.acknowledge(self.conn, db.get(self.conn, tid),
                                 adapters.RunOutcome(session_id=session, final_text=final, error=error))

    def followup(self, tid, text='Continue context validation'):
        return db.create_followup(self.conn, db.get(self.conn, tid), text, source='voice-reply')

    def snapshot(self, tid):
        event = self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='note_context_prepared' "
                                  "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        info = json.loads(event['detail'])
        return json.loads(Path(info['path']).read_text()), info

    def test_resumed_session_gets_only_what_is_new_even_after_a_restart(self):
        db.add_note(self.conn, 'Keep the mandatory safeguard', 'voice', pinned=True)
        tid = self.submit('context')
        first = self.prompt(tid)
        self.received(tid)
        follow = self.followup(tid)
        new = db.add_note(self.conn, 'New context finding', 'codex')
        # A different Daemon/connection models restart: no in-memory seen set.
        other = Daemon(self.cfg)
        try:
            with patch('echo_daemon.runner.wiki_hits', return_value=[]):
                prompt = other.prompt_for(db.get(self.conn, follow), self.cfg.workspace('ws'))
        finally:
            other.conn.close()
        self.assertNotIn('Keep the mandatory safeguard', prompt)
        self.assertIn('New context finding', prompt)
        self.assertIn('## Permission profile', first)
        self.assertIn('## Permission profile', prompt)
        snapshot, info = self.snapshot(follow)
        self.assertEqual((snapshot['delivered'], info['mode']), ([new], 'delta'))

    def test_session_is_told_when_a_note_it_read_was_retired(self):
        pin = db.add_note(self.conn, 'Original requirement', 'voice', pinned=True)
        tid = self.submit('context')
        self.prompt(tid)
        self.received(tid)
        newer = db.add_note(self.conn, 'Corrected requirement', 'voice', pinned=True)
        note_digest._append(self.conn, pin, 'test', 'historical', reason=f'replaced by note #{newer}')
        follow = self.followup(tid)
        prompt = self.prompt(follow)
        self.assertIn('Corrected requirement', prompt)
        self.assertRegex(prompt, rf'Changed since you read them: #{pin} .*historical: replaced by note #{newer}')
        self.received(follow)
        self.assertNotIn('Changed since you read them', self.prompt(self.followup(follow)))   # said once

    def test_sessions_started_before_relevance_selection_keep_their_receipt(self):
        old = db.add_note(self.conn, 'Delivered by the previous version', 'voice', pinned=True)
        partly = db.add_note(self.conn, 'Only a fragment was delivered', 'voice', pinned=True)
        tid = self.submit('context')
        self.prompt(tid)
        _, info = self.snapshot(tid)
        snapshot = {'version': 2, 'seen': {str(old): 'hash', str(partly): 'hash'}, 'retained': [partly]}
        Path(info['path']).write_text(json.dumps(snapshot))
        self.conn.execute("UPDATE events SET detail=? WHERE task_id=? AND kind='note_context_prepared'",
                          (json.dumps(dict(info, sha256=note_context.digest(snapshot))), tid))
        self.received(tid)
        prompt = self.prompt(self.followup(tid))
        self.assertNotIn('Delivered by the previous version', prompt)
        self.assertIn('Only a fragment was delivered', prompt)

    def test_no_receipt_on_preparation_init_crash_or_rejection(self):
        db.add_note(self.conn, 'Required', 'voice', pinned=True)
        for error, final in ((None, None), ('quota rejected', 'Try later')):
            with self.subTest(error=error):
                tid = self.submit('context')
                self.prompt(tid)
                self.assertFalse(self.conn.execute("SELECT 1 FROM events WHERE task_id=? "
                                 "AND kind='note_context_received'", (tid,)).fetchone())
                self.received(tid, error=error, final=final)
                follow = self.followup(tid)
                self.assertIn('Required', self.prompt(follow))
                self.assertEqual(self.snapshot(follow)[1]['mode'], 'full')

    def test_unacknowledged_new_note_is_retried(self):
        tid = self.submit('context')
        self.prompt(tid)
        self.received(tid)
        follow = self.followup(tid)
        db.add_note(self.conn, 'Unseen owner decision', 'voice')
        self.prompt(follow)
        self.received(follow, error='rejected', final='error')
        retry = self.followup(follow)
        self.assertIn('Unseen owner decision', self.prompt(retry))

    def test_corrupt_or_missing_snapshot_resends(self):
        for content in (None, '{}', 'not json'):
            with self.subTest(content=content):
                db.add_note(self.conn, 'Never omit mandatory text', 'voice', pinned=True)
                tid = self.submit('context')
                self.prompt(tid)
                self.received(tid)
                _, info = self.snapshot(tid)
                path = Path(info['path'])
                if content is None:
                    path.unlink()
                else:
                    path.write_text(content)
                follow = self.followup(tid)
                self.assertIn('Never omit mandatory text', self.prompt(follow))
                self.assertEqual(self.snapshot(follow)[1]['mode'], 'full')

    def test_other_root_session_agent_or_profile_never_reuses_receipt(self):
        db.add_note(self.conn, 'Isolated requirement', 'voice', pinned=True)
        tid = self.submit('context')
        self.prompt(tid)
        self.received(tid)
        fresh = self.submit('context', resume_session='session-a')
        self.assertIn('Isolated requirement', self.prompt(fresh))
        for field, value in (('resume_session', 'another'), ('profile', 'reader'), ('agent', 'alias')):
            follow = self.followup(tid)
            if field == 'agent':
                self.cfg.raw['agents']['alias'] = dict(self.cfg.raw['agents']['fake'])
            db.update(self.conn, follow, **{field: value})
            self.assertIn('Isolated requirement', self.prompt(follow))

    def test_reviews_never_receive_notes_memory_or_sidecars(self):
        db.add_note(self.conn, 'Secret author reasoning', 'codex', pinned=True)
        for resume in (None, 'independent-review-session'):
            tid = self.submit('Independent review', source='automerge-review', resume_session=resume)
            prompt = self.prompt(tid)
            self.assertNotIn('Secret author reasoning', prompt)
            self.assertNotIn('## Working notes', prompt)
            self.assertNotIn('MEMORY.md', prompt)
            self.assertFalse(self.conn.execute("SELECT 1 FROM events WHERE task_id=? AND "
                                              "kind='note_context_prepared'", (tid,)).fetchone())

    def test_receipt_in_real_fake_cli_finalization_and_resume(self):
        db.add_note(self.conn, 'Finalization requirement', 'voice', pinned=True)
        tid = self.submit('normal work')
        task = self.run_until(tid)
        self.assertEqual(task['status'], 'done')
        self.assertTrue(self.conn.execute("SELECT 1 FROM events WHERE task_id=? AND "
                                         "kind='note_context_received'", (tid,)).fetchone())
        # Preparation latency and prompt composition are recorded per launch.
        started = json.loads(self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='started'",
                                               (tid,)).fetchone()[0])
        for phase in ('workdir_s', 'notes_s', 'search_s', 'prompt_s', 'adapter_s', 'total_s', 'prompt_chars'):
            self.assertIn(phase, started['prep'])
        shape = json.loads(self.conn.execute("SELECT detail FROM events WHERE task_id=? AND "
                                             "kind='prompt_composition'", (tid,)).fetchone()[0])
        self.assertEqual(shape['total'], started['prep']['prompt_chars'])
        self.assertEqual(sum(shape['sections'].values()), shape['total'])
        follow = self.followup(tid)
        task = self.run_until(follow)
        prompt = Path(task['log_path']).with_suffix('.prompt.md').read_text()
        self.assertNotIn('Finalization requirement', prompt)
        self.assertIn('New or newly relevant since your last step', prompt)

    def test_resume_preserves_instruction_and_execution_contract(self):
        self.cfg.raw['execution'] = {'disable_children': True}
        self.cfg.raw['workspaces']['ws']['read_first'] = ['CLAUDE.md']
        tid = self.submit('Keep full objective', skill='demo', outcomes=['verify requirement'])
        self.prompt(tid)
        self.received(tid)
        db.update(self.conn, tid, resume_session='session-a', phase='extension',
                  continuation='Checkpoint and finish only remaining work')
        prompt = self.prompt(tid)
        for required in ('Checkpoint and finish only remaining work',
                         'verify requirement', 'SKILL.md', 'CLAUDE.md', 'Do not launch native nested agents',
                         'Never publish', 'echo-report', 'Remaining ledger'):
            self.assertIn(required, prompt)

    def test_recovery_does_not_reissue_original_action(self):
        tid = self.submit('Perform expensive original operation', resume_session='old')
        db.update(self.conn, tid, phase='recovery', continuation='Echo report recovery: report only; no tools')
        prompt = self.prompt(tid)
        self.assertNotIn('Perform expensive original operation', prompt)
        self.assertIn('Echo report recovery: report only; no tools', prompt)

    def test_current_approval_context_rebuilt_without_carryover(self):
        self.cfg.raw['profiles']['read_only']['approvals'] = True
        self.cfg.raw['approvals'] = {'categories': {'publish': {'summary': 'Publishing needs owner OK'}}}
        tid = self.submit('Approved action #17, exact artifact only', resume_session='prior')
        unlocked = self.d.prompt_for(db.get(self.conn, tid), self.cfg.workspace('ws'), ['publish'])
        self.assertIn('publish: Publishing needs owner OK (UNLOCKED for this step)', unlocked)
        self.assertIn('Approved action #17, exact artifact only', unlocked)
        self.received(tid, session='prior')
        follow = self.followup(tid)
        locked = self.prompt(follow)
        self.assertIn('Publishing needs owner OK', locked)
        self.assertNotIn('UNLOCKED for this step', locked)
        self.assertIsNone(db.get(self.conn, follow)['approval_id'])

    def test_both_provider_kinds_receive_deltas_and_updated_rules(self):
        for kind in ('claude', 'codex'):
            with self.subTest(kind=kind):
                self.cfg.raw['agents']['fake']['kind'] = kind
                tid = self.submit('context')
                db.add_note(self.conn, 'Required provider note', 'voice', pinned=True)
                self.prompt(tid)
                self.received(tid, session=kind + '-session')
                follow = self.followup(tid)
                self.cfg.raw['workspaces']['ws']['rules'] = 'Updated workspace instruction'
                prompt = self.prompt(follow)
                self.assertNotIn('Required provider note', prompt)
                self.assertIn('Updated workspace instruction', prompt)
                self.assertIn('New or newly relevant since your last step', prompt)

    def test_receipt_idempotence_and_corruption_before_acknowledgement(self):
        tid = self.submit('context')
        db.add_note(self.conn, 'Durable note', 'voice', pinned=True)
        self.prompt(tid)
        self.received(tid)
        task = db.get(self.conn, tid)
        note_context.acknowledge(self.conn, task, adapters.RunOutcome(
            session_id='session-a', final_text='Repeated finalization'))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE task_id=? "
                         "AND kind='note_context_received'", (tid,)).fetchone()[0], 1)
        follow = self.followup(tid)
        self.prompt(follow)
        _, info = self.snapshot(follow)
        Path(info['path']).write_text('{}')
        self.received(follow)
        self.assertFalse(self.conn.execute("SELECT 1 FROM events WHERE task_id=? "
                         "AND kind='note_context_received'", (follow,)).fetchone())

    def test_note_no_longer_stored_is_reported(self):
        pin = db.add_note(self.conn, 'Original owner boundary', 'voice', pinned=True)
        tid = self.submit('context')
        self.prompt(tid)
        self.received(tid)
        self.conn.execute('DELETE FROM notes WHERE id=?', (pin,))
        prompt = self.prompt(self.followup(tid))
        self.assertNotIn('Original owner boundary', prompt)
        self.assertIn(f'#{pin} (no longer stored)', prompt)


class SeparateWorkTests(unittest.TestCase):
    setUp = fixtures.DaemonTests.setUp
    submit = fixtures.DaemonTests.submit

    def tearDown(self):
        self.conn.close()
        fixtures.DaemonTests.tearDown(self)

    def test_explicit_fresh_reply_preserves_old_state_and_uses_new_root(self):
        tid = self.submit('previous objective', source='voice', model='smart', effort='high')
        db.update(self.conn, tid, status='done', session_id='old-session', hold='needs reconciliation')
        before = dict(db.get(self.conn, tid))
        result = json.loads(Tools(self.cfg).reply_to_echo_task(tid, 'Separate new work', fresh=True))
        task = db.get(self.conn, result['queued'])
        for field in ('resume_session', 'parent_id', 'approval_id', 'depends_on', 'workdir'):
            self.assertIsNone(task[field])
        self.assertEqual(task['model'], 'smart')
        self.assertEqual(task['effort'], 'high')
        self.assertEqual(dict(db.get(self.conn, tid)), before)
        self.assertEqual(result['separate_from'], tid)
        self.assertNotIn('previous objective', task['objective'])

    def test_fresh_uses_normal_caps_and_does_not_clear_hold_on_failure(self):
        tid = self.submit('prior', source='voice')
        db.update(self.conn, tid, hold='held')
        self.submit('another', source='voice')
        self.cfg.raw['mcp']['voice'].update(max_per_burst=2, burst_window_seconds=600)
        with self.assertRaisesRegex(ValueError, 'runaway guard'):
            Tools(self.cfg).reply_to_echo_task(tid, 'Separate', fresh=True)
        self.assertEqual(db.get(self.conn, tid)['hold'], 'held')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM tasks').fetchone()[0], 2)

    def test_ordinary_reply_retains_session_and_explicit_schema(self):
        tid = self.submit('prior', source='voice')
        db.update(self.conn, tid, status='done', session_id='old-session')
        result = json.loads(Tools(self.cfg).reply_to_echo_task(tid, 'Finish prior'))
        follow = db.get(self.conn, result['queued'])
        self.assertEqual((follow['parent_id'], follow['resume_session']), (tid, 'old-session'))
        schema = next(t for t in TOOLS if t['name'] == 'reply_to_echo_task')['inputSchema']
        self.assertFalse(schema['properties']['fresh']['default'])


class SelectionTests(unittest.TestCase):
    """Dec 16, 2026: a routing table kept by hand stopped at note #423, so ~100 later notes went
    to every agent in full (prompts back at ~98k characters). Notes are now chosen by what the
    request names and matches; nothing has to be maintained for a new note to be found."""
    setUp = fixtures.DaemonTests.setUp
    submit = fixtures.DaemonTests.submit
    tearDown = NoteContextTests.tearDown
    prompt = NoteContextTests.prompt
    snapshot = NoteContextTests.snapshot
    received = NoteContextTests.received
    followup = NoteContextTests.followup

    def crowd(self, n=120, pinned=True):
        """Enough unrelated owner decisions that selection matters (~30k characters)."""
        for i in range(n):
            db.add_note(self.conn, f'Owner decided palette entry q{i} for lantern w{i}: keep hue r{i}, '
                        + ' '.join(f'shade{i}x{j}' for j in range(20)), 'voice', pinned=pinned)

    def notes_part(self, prompt):
        return prompt.split('## Working notes')[1].split('\nAll notes, one per line')[0]

    def test_unrelated_pins_stay_out_and_stay_findable(self):
        self.crowd()
        self.crowd(5)
        wanted = db.add_note(self.conn, 'Bubble Ward refreshes its charges at the start of each round', 'voice')
        tid = self.submit('Fix the Bubble Ward charges when a round starts')
        prompt = self.prompt(tid)
        part = self.notes_part(prompt)
        self.assertIn('Bubble Ward refreshes its charges', part)
        self.assertNotIn('palette entry', part)
        self.assertIn('of 126 live notes', part)                         # the rest is counted ...
        listed = (self.cfg.logs_dir / 'echo-notes.md').read_text()       # ... and one grep away
        self.assertEqual(len(re.findall(r'^#\d+ \|', listed, re.M)), 126)
        self.assertIn(str(self.cfg.logs_dir / 'echo-notes.md'), prompt)
        self.assertEqual(self.snapshot(tid)[0]['selected'], [wanted])

    def test_unrelated_research_gets_no_notes(self):
        self.crowd()
        tid = self.submit('Research consumer demand for handmade ceramics on public marketplaces')
        self.prompt(tid)
        snapshot, _ = self.snapshot(tid)
        self.assertEqual((snapshot['selected'], snapshot['openings']), ([], []))

    def test_a_note_saved_just_now_needs_no_upkeep_to_be_found(self):
        self.crowd()
        tid = self.submit('Change the Thorn Watch trap overlap rule')
        self.assertNotIn('consume one shared capacity', self.prompt(tid))
        db.add_note(self.conn, 'Thorn Watch overlap: one entry triggers one trap, consume one shared capacity', 'voice')
        self.assertIn('consume one shared capacity', self.prompt(self.submit('Change the Thorn Watch trap overlap rule')))

    def test_named_notes_and_ranges_arrive_in_full_whatever_they_say(self):
        self.crowd(30)
        ids = [db.add_note(self.conn, f'Opaque zebra {i} ' + 'z' * 400, 'claude') for i in range(4)]
        self.crowd(90)
        tid = self.submit(f'Implement notes {ids[0]}-{ids[2]} and note #{ids[3]}')
        prompt = self.prompt(tid)
        for i in range(4):
            self.assertIn(f'Opaque zebra {i} ' + 'z' * 400, prompt)
        self.assertIn('[named in your objective]', prompt)

    def test_a_correction_travels_with_the_note_it_corrects(self):
        old = db.add_note(self.conn, 'Rolling Boil explodes on contact with MagMag allies', 'voice', pinned=True)
        self.crowd()
        fix = db.add_note(self.conn, f'Clarification superseding note #{old}: only enemies set it off', 'voice')
        again = db.add_note(self.conn, f'Owner amends note {fix}: neutral props count too', 'voice')
        prompt = self.prompt(self.submit('Rework when Rolling Boil explodes near MagMag allies'))
        for text in ('explodes on contact', 'only enemies set it off', 'neutral props count too'):
            self.assertIn(text, prompt)
        self.assertIn(f'[refers to note #{old}]', prompt)
        self.assertGreater(again, fix)

    def test_correction_reaches_a_session_that_read_the_old_rule(self):
        old = db.add_note(self.conn, 'Rolling Boil explodes on contact with MagMag allies', 'voice', pinned=True)
        self.crowd()
        tid = self.submit('Rework when Rolling Boil explodes near MagMag allies')
        self.prompt(tid)
        self.received(tid)
        db.add_note(self.conn, f'Replaces note {old}: only enemies set it off', 'voice')
        self.assertIn('only enemies set it off', self.prompt(self.followup(tid, 'Continue')))

    def test_notes_about_the_workstreams_an_objective_names(self):
        self.crowd()
        tid = self.submit('Matchmaking lobby work')
        step = db.create_followup(self.conn, db.get(self.conn, tid), 'next step', source='cli')
        db.add_note(self.conn, f'#{step} installed the server candidate; not active yet', 'codex')
        prompt = self.prompt(self.submit(f'Release build: check what #{tid} left unfinished'))
        self.assertIn('installed the server candidate', self.notes_part(prompt))

    def test_named_tasks_come_with_their_recorded_state(self):
        """135 of 196 recent objectives named another task; agents could not tell what it was, or
        mistook a note with the same number for it."""
        audit = self.submit('Audit matchmaking rooms')
        db.update(self.conn, audit, status='done', result_summary='Found a stale cancellation')
        fix = db.create_followup(self.conn, db.get(self.conn, audit), 'fix it', source='cli')
        other = self.submit('Draft a poem')
        tid = self.submit(f'Release build: include #{audit}, see approval #{other}')
        prompt = self.prompt(tid)
        self.assertIn(f'- task #{audit} done; latest step #{fix} queued: Audit matchmaking rooms | '
                      f'#{audit} reported: Found a stale cancellation', prompt)
        self.assertNotIn('Draft a poem', prompt)
        db.update(self.conn, other, source='automerge-review')
        own = db.create_followup(self.conn, db.get(self.conn, tid), f'continue #{tid}; reviewer task #{other}', source='cli')
        self.assertNotIn('Tasks your objective names', self.prompt(own))
        many = [self.submit(f'Unrelated thing {i}') for i in range(12)]
        crowd = self.prompt(self.submit('Compare ' + ', '.join(f'#{i}' for i in many)))
        self.assertIn('- also named: ' + ', '.join(f'#{i}' for i in many[8:]), crowd)

    def test_overflow_becomes_openings_never_silence(self):
        ids = [db.add_note(self.conn, f'Grapple hook physics finding {i}: ' + ' '.join(f'detail{i}n{j}' for j in range(90)),
                           'claude') for i in range(15)]
        self.crowd()
        tid = self.submit('Tune the grapple hook physics')
        prompt = self.prompt(tid)
        snapshot, info = self.snapshot(tid)
        self.assertEqual(set(snapshot['selected']) | set(snapshot['openings']), set(ids))
        self.assertTrue(snapshot['selected'] and snapshot['openings'])
        self.assertLessEqual(info['chars'], 8000)
        self.assertIn('read the whole note before relying on one', prompt)

    def test_standing_rules_are_always_visible_and_pins_are_not(self):
        rule = db.add_note(self.conn, 'Standing owner rule: never rename player saves', 'voice', pinned=True)
        self.crowd()
        tid = self.submit('Draw a kite')
        self.assertIn('never rename player saves', self.prompt(tid))
        self.assertEqual(self.snapshot(tid)[0]['openings'], [rule])

    def test_age_alone_never_hides_a_persons_note(self):
        self.crowd()
        nid = db.add_note(self.conn, 'Turtle shells reflect projectiles twice', 'voice')      # unpinned
        self.conn.execute('UPDATE notes SET created_at=0 WHERE id=?', (nid,))
        self.assertIn('reflect projectiles twice', self.prompt(self.submit('Turtle shells reflect projectiles')))

    def test_thousands_of_notes_stay_fast_and_bounded(self):
        words = [f'word{chr(97 + i % 26)}{i}' for i in range(900)]
        self.conn.execute('BEGIN')
        for i in range(5000):
            text = ' '.join(words[(i * 37 + j * 11) % 900] for j in range(60))
            self.conn.execute('INSERT INTO notes(created_at, source, text, pinned) VALUES (?,?,?,1)', (time.time() - i, 'voice', text))
        self.conn.execute('COMMIT')
        wanted = db.add_note(self.conn, 'Hushmaw swallow keeps captive statuses ticking', 'voice')
        tid = self.submit('Hushmaw swallow: captive statuses')
        began = time.monotonic()
        prompt = self.prompt(tid)
        self.assertLess(time.monotonic() - began, 10)                    # ~1 s here; a cold cache included
        self.assertEqual(self.snapshot(tid)[0]['selected'], [wanted])
        self.assertLess(len(prompt), 20000)

    def test_references_are_read_as_people_write_them(self):
        tree = {7: None, 8: 7, 20: None}
        self.assertEqual(working_notes.note_refs('see notes 5-7, 9 and #11; superseding note #3'), {5, 6, 7, 9, 11, 3})
        self.assertEqual(working_notes.task_refs('task 8, #20/21, PR #5, approval #6, restart #4'), ({8, 20, 21}, {5}))
        self.assertEqual(working_notes.task_refs('agents #573-575, #577/#579')[0], {573, 574, 575, 577, 579})
        self.assertEqual(working_notes.task_refs('PR #12-14 and #90-3'), ({90, 3}, {12, 13, 14}))
        self.assertEqual(working_notes.links('#8 follows', tree), {'#7'})   # any step is its workstream


class LifecycleTests(unittest.TestCase):
    """Notes retire only through an approved digest whose claims still hold, reversibly."""
    submit = fixtures.DaemonTests.submit
    tearDown = NoteContextTests.tearDown
    prompt = NoteContextTests.prompt

    def setUp(self):
        fixtures.DaemonTests.setUp(self)
        self.repo = self.tmp / 'wiki-repo'
        self.repo.mkdir()
        self.cfg.raw['wiki'] = {'repo': str(self.repo), 'ref': 'main', 'mirror': str(self.tmp / 'no-mirror')}
        self.git('init', '-q', '-b', 'main')
        self.write('wiki/page.md', '# Page\n\n## Bubble Ward rules\nText.\n')

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                       check=True, capture_output=True)

    def write(self, rel, text, commit=True):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if commit:
            self.git('add', '-A')
            self.git('commit', '-q', '--allow-empty', '-m', rel)

    def apply(self):
        return note_digest.apply_pending(self.cfg, self.conn, note_digest.approved(self.cfg))

    def path(self, name='a'):
        return f'{note_digest.FOLDER}/{name}.json'

    def digest(self, *items, name='a', **more):
        """Merge a digest (texts filled in as the librarian's tool does) and apply it."""
        data = self.fill({'notes': list(items), **more})
        self.write(self.path(name), json.dumps(data))
        return self.apply()[self.path(name)]

    def fill(self, data):
        after = {i['id']: i.get('after') for i in data['notes']}
        data, wrong = note_digest.fill(data, [{'id': r['id'], 'text': r['text'], 'after': after[r['id']]}
                                              for r in self.conn.execute('SELECT id, text FROM notes') if r['id'] in after])
        self.assertEqual(wrong, [])
        return data

    def item(self, nid, decision, **more):
        return {'id': nid, 'after': note_digest.last_change(self.conn, nid), 'decision': decision, 'later': 'none', **more}

    def view(self, nid):
        return dict(self.conn.execute('SELECT * FROM note_view WHERE id=?', (nid,)).fetchone())

    def state(self, nid):
        return self.view(nid)['state']

    def note(self, text='Bubble Ward refreshes each round', source='voice', pinned=True, **kw):
        return db.add_note(self.conn, text, source, pinned=pinned, **kw)

    def age(self, days, *ids):
        for i in ids:
            self.conn.execute('UPDATE notes SET created_at=created_at-? WHERE id=?', (days * 86400, i))

    def test_documented_note_leaves_selection_and_stays_retrievable(self):
        nid = self.note()
        self.assertIn('refreshes each round', self.prompt(self.submit('Bubble Ward')))
        out = self.digest(self.item(nid, 'documented', doc='wiki/page.md#Bubble Ward rules'))
        self.assertEqual(out['retired'], [nid])
        self.assertNotIn('refreshes each round', self.prompt(self.submit('Bubble Ward')))
        self.assertIn('refreshes each round', self.prompt(self.submit(f'Check note {nid}')))      # still named
        self.assertIn('documented in wiki/page.md', (self.cfg.logs_dir / 'echo-notes.md').read_text())
        self.assertEqual(working_notes.search(self.conn, 'bubble ward')[0][1]['id'], nid)
        self.assertEqual(self.apply(), {})                                                        # once

    def test_only_the_approved_commit_counts(self):
        """Review of PR #126: an untracked digest and a linked document retired a pinned note."""
        nid = self.note()
        (self.tmp / 'outside.md').write_text('# Outside\n')
        (self.repo / 'wiki/link.md').symlink_to(self.tmp / 'outside.md')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'link')
        data = self.fill({'notes': [self.item(nid, 'documented', doc='wiki/page.md')]})
        self.write(self.path(), json.dumps(data), commit=False)           # lying in the folder, not merged
        self.assertEqual(self.apply(), {})
        self.git('checkout', '-q', '-b', 'draft')
        self.write(self.path(), json.dumps(data))                         # committed on another branch
        self.assertEqual(self.apply(), {})
        approved = note_digest.approved(self.cfg)
        self.write('wiki/page.md', '')                                     # the branch moves meanwhile
        self.git('branch', '-f', 'main', 'draft')
        self.assertIsNone(note_digest.doc_missing(self.cfg, 'wiki/page.md', approved))      # one fixed commit
        self.assertIsNotNone(note_digest.doc_missing(self.cfg, 'wiki/page.md', note_digest.approved(self.cfg)))
        self.assertIn('no such document', note_digest.doc_missing(self.cfg, 'wiki/link.md', approved))
        self.assertIn('no such document', note_digest.doc_missing(self.cfg, 'wiki/link.md', note_digest.Files(self.repo)))
        for bad in ('../x.md', '/etc/hosts', '', './wiki/page.md', 'wiki/page.md#---', 'wiki/page.md#', 'force:CodexAssistance/x.md'):
            self.assertTrue(note_digest.doc_missing(self.cfg, bad, approved), bad)
        self.assertIsNone(self.state(nid))

    def test_force_documents_count_only_inside_their_folder(self):
        force = self.tmp / 'force'
        (force / 'CodexAssistance').mkdir(parents=True)
        (force / 'CodexAssistance/ECHO.md').write_text('# Wards\n')
        (force / 'secret.md').write_text('# Wards\n')
        (force / 'CodexAssistance/link.md').symlink_to(force / 'secret.md')
        self.cfg.raw['workspaces']['force_readonly'] = {'path': str(force)}
        check = lambda doc: note_digest.doc_missing(self.cfg, doc, None)
        self.assertIsNone(check('force:CodexAssistance/ECHO.md#Wards'))
        for bad in ('force:secret.md', 'force:CodexAssistance/../secret.md', 'force:CodexAssistance/link.md'):
            self.assertTrue(check(bad), bad)

    def test_refusals_leave_notes_live(self):
        waiting, queued = self.submit('open question'), self.submit('still queued')
        db.update(self.conn, waiting, status='needs_decision', finished_at=time.time())
        nodoc, nohead = self.note('Note a'), self.note('Note b')
        own = self.note('Note c', task_id=waiting)
        mentions = self.note(f'Task #{waiting} proposes a nerf')
        hidden = self.note('Ward lasts two rounds', task_id=queued)
        out = self.digest(
            self.item(nodoc, 'documented', doc='wiki/missing.md'),
            self.item(nohead, 'documented', doc='wiki/page.md#No such heading'),
            self.item(own, 'documented', doc='wiki/page.md'),
            self.item(mentions, 'historical', reason='looks finished'),
            self.item(hidden, 'documented', doc='wiki/page.md'))
        self.assertEqual((len(out['refused']), out['retired']), (5, []))
        for nid in (nodoc, nohead, own, mentions, hidden):
            self.assertEqual(self.view(nid)['rev'], 0)

    def test_quotes_must_match_what_is_stored(self):
        nid = self.note('Ward lasts two rounds')
        self.write(self.path(), json.dumps({'version': 1, 'notes': [
            {'id': nid, 'text': 'invented', 'decision': 'historical', 'reason': 'done', 'later': 'none'}]}))
        self.assertIn('differs', self.apply()[self.path()]['refused'][0]['why'])
        self.assertIsNone(self.state(nid))

    def test_credentials_never_reach_the_file(self):
        key = 'sk-' + 'a1B2' * 8
        leaky, private = self.note(f'The key is {key}'), self.note('Call Sam Example at 555 0100')
        for text in ('the admin password is correcthorse', 'passcode is 482913', 'vercel token AbCd1234AbCd1234AbCd',
                     'Authorization: Basic dXNlcjpwYXNzd29yZA==', 'https://hooks.slack.com/services/T0/B0/x',
                     'https://x.test/mcp?token=0123456789abcdef'):
            self.assertTrue(note_digest.sensitive(text), text)
        for text in ('Tokens are awarded per match', 'the secret boss room', 'basic attacks deal 2', 'key decisions: ward lasts 3 rounds'):
            self.assertFalse(note_digest.sensitive(text), text)
        fine = self.note(f'Manifest {"ab12" * 16} in LabReports/November10PhoneRelease-2026-11-10')
        data = self.fill({'notes': [self.item(leaky, 'documented', doc='wiki/page.md'), self.item(private, 'keep'),
                                    self.item(fine, 'historical', reason='done')]})
        self.assertEqual((data['kept'], [n['id'] for n in data['notes']]), ([leaky, private], [fine]))
        self.assertNotIn(key, json.dumps(data))
        self.assertNotIn('Sam', json.dumps(data))
        self.assertEqual(note_digest.problems(data), [])
        data['notes'][0]['reason'] = f'password: {key}'
        self.assertIn('credential', note_digest.problems(data)[0])
        self.age(3, leaky, private, fine)
        self.assertEqual([n['id'] for n in note_digest.candidates(self.conn)], [private, fine])

    def test_malformed_digests_are_reported_and_do_not_stop_the_others(self):
        nid = self.note()
        good = {'id': nid, 'text': self.view(nid)['text'], 'decision': 'historical', 'reason': 'done', 'later': 'none'}
        bad = [dict(good, decision=[]), dict(good, decision={}), dict(good, id=True),
               dict(good, reason={}), dict(good, after=[]), dict(good, id=2 ** 70), dict(good, reason='\ud800'), dict(good, reason='a\n#9 | live | x'), dict(good, reason='x' * 301),
               dict(good, later=''), dict(good, later='x' * 1001), {k: v for k, v in good.items() if k != 'later'}, 7, None]
        for n, item in enumerate(bad):
            self.assertTrue(note_digest.problems({'version': 1, 'notes': [item]}), item)
            self.write(self.path(f'a{n}'), json.dumps({'version': 1, 'notes': [item]}))
        for n, data in enumerate(([], {'version': 1, 'notes': [], 'kept': 'x'})):
            self.assertTrue(note_digest.problems(data), data)
        self.write(self.path('a-nested'), '[' * 100000)
        self.write(self.path('z'), json.dumps({'version': 1, 'notes': [good]}))
        with patch.object(note_digest, 'problems', side_effect=[TypeError('surprise'), *[['bad']] * (len(bad) - 1), []]):
            out = self.apply()
        self.assertEqual(out[self.path('z')]['retired'], [nid])
        self.assertEqual(sum('invalid' in r for r in out.values()), len(bad) + 1)
        self.assertEqual(self.apply(), {})

    def test_a_corrected_digest_replaces_its_earlier_version(self):
        old, other = self.note('Ward lasts two rounds'), self.note('Cost is 3')
        self.digest(self.item(old, 'historical', reason='x'), self.item(other, 'historical', reason='wrong'))
        out = self.digest({'id': old, 'decision': 'documented', 'doc': 'wiki/page.md', 'later': 'none'})
        self.assertEqual(out['refused'], [])
        self.assertEqual((self.state(old), self.state(other)), ('documented', None))

    def test_a_standing_rule_is_not_retired_into_a_page_nobody_is_sent(self):
        nid = self.note("Owner's standing rule: never rename player saves")
        home = 'daemon/echo_daemon/context.py'
        self.write(home, '# Principles\nNever rename player saves.\n')
        self.write('.claude/skills/saves/SKILL.md', '# Saves\nNever rename player saves.\n')
        self.write('daemon/README.md', '# Echo\nNever rename player saves.\n')
        for n, item in enumerate((self.item(nid, 'documented', doc='wiki/page.md'), self.item(nid, 'documented', doc='daemon/README.md'),
                                  self.item(nid, 'documented', doc='.claude/skills/saves/SKILL.md'),
                                  self.item(nid, 'historical', reason='looks finished'))):
            self.assertIn('standing rule', self.digest(item, name=f'a{n}')['refused'][0]['why'], item)
        self.assertIn('never rename player saves', self.prompt(self.submit('Draft a marketing calendar')))
        moved = self.item(nid, 'documented', doc=home)
        with patch.object(note_digest, 'RUNNING', b'old'):         # approved, but this Echo started with older code
            self.assertIn('restart pending', self.digest(moved, name='b')['refused'][0]['why'])
        with patch.object(note_digest, 'RUNNING', (self.repo / home).read_bytes()):
            self.assertEqual(self.digest(moved, name='c')['retired'], [nid])

    def test_a_standing_rule_needs_the_configuration_echo_really_loaded(self):
        """Review of PR #126, round 4: the file in the checkout had the rule, the loaded one did not."""
        nid, home = self.note("Owner's standing rule: never rename player saves"), 'daemon/config/echo.toml'
        item = self.item(nid, 'documented', doc=home)
        checkout = (fixtures.DAEMON / 'config/echo.toml').read_text()       # approved and checked out, not loaded
        for n, text in enumerate((checkout, '[workspaces.ws]\nrules = "Never rename player saves."\n', 'workspaces = 3\n', '= broken')):
            self.write(home, text)
            self.assertEqual(self.digest(item, name=f'a{n}')['retired'], [], text[:40])
        self.write(home, '[workspaces.ws]\nrules = "Never rename player saves."\n')
        self.cfg.raw['workspaces'] = {'ws': dict(self.cfg.raw['workspaces']['ws'], rules='Never rename player saves.')}
        self.assertEqual(self.digest(item, name='b')['retired'], [nid])
        self.assertIn('Never rename player saves.', self.prompt(self.submit('Draft a marketing calendar')))

    def test_a_digest_applied_while_a_prompt_is_built_does_not_mix_states(self):
        """Review of PR #126, round 4: "historical" and "holds again" in one prompt, and no later correction."""
        nid, tid = self.note('Stone Soles neutralizes terrain'), self.submit('Stone Soles review')
        self.prompt(tid)
        NoteContextTests.received(self, tid)
        self.digest(self.item(nid, 'historical', reason='first'))
        step = db.create_followup(self.conn, db.get(self.conn, tid), 'go on', source='cli')
        self.prompt(step)
        NoteContextTests.received(self, step, session='s2')
        note_digest.undo(self.conn, self.path())
        step = db.create_followup(self.conn, db.get(self.conn, step), f'Look at note {nid}', source='cli')
        other, select = db.connect(self.cfg.db_path), working_notes.select
        self.addCleanup(other.close)

        def meanwhile(*args, **kw):
            with note_digest._write(other):
                note_digest._append(other, nid, 'digest b', 'historical', 'b', reason='no longer valid')
            return select(*args, **kw)
        before = self.view(nid)['rev']
        with patch.object(working_notes, 'select', meanwhile):
            section = self.prompt(step).split('## Working notes')[1]
        self.assertIn('it was retired and holds again', section)
        self.assertNotIn('no longer valid', section)
        self.assertEqual(NoteContextTests.snapshot(self, step)[0]['seen'][str(nid)], before)
        NoteContextTests.received(self, step, session='s3')
        step = db.create_followup(self.conn, db.get(self.conn, step), 'go on', source='cli')
        self.assertIn('no longer valid', self.prompt(step).split('Changed since you read them')[1])

    def test_a_batch_names_later_notes_outside_it(self):
        old = self.note('Echo concurrency: at most six agents and five voice tasks at once')
        later = self.note('Remove the fixed concurrency caps on voice tasks and agents')
        naming = self.note(f'Correcting note #{old}: hardware decides')
        for i in range(40):
            self.note(f'Unrelated lantern q{i} palette')
        notes = [dict(r) for r in self.conn.execute('SELECT * FROM note_view')]
        found = note_digest.later_notes(notes[0], notes, {})
        self.assertEqual([f['id'] for f in found], [naming, later])
        self.assertEqual([f['id'] for f in note_digest.later_notes(notes[0], notes, {}, limit=0)], [naming])   # never cut

    def test_a_correction_outside_the_batch_stays_live_and_is_accounted_for(self):
        """Review of PR #126, round 3: the batch held one note, its correction came after it."""
        old = self.note('Ward lasts two rounds and costs 3')
        new = self.note(f'Correcting note #{old}: the ward lasts three rounds')
        self.age(3, old, new)
        self.scheduled(min_notes=1, max_notes=1)
        tid = note_digest.queue(self.cfg, self.conn, asked=True)[0]
        objective = db.get(self.conn, tid)['objective']
        batch = json.loads(Path(re.search(r'are in (\S+\.json)\.', objective).group(1)).read_text())['notes']
        self.assertEqual(([n['id'] for n in batch], [n['id'] for n in batch[0]['later']]), ([old], [new]))
        draft = {'id': old, 'decision': 'documented', 'doc': 'wiki/page.md', 'later': 'none'}
        self.assertIn(f'#{new}', note_digest.fill({'notes': [draft]}, batch)[1][0])
        draft['later'] = f'#{new}: three rounds instead of two; the page says three'
        both = note_digest.fill({'notes': [draft, {'id': new, 'decision': 'documented', 'doc': 'wiki/page.md', 'later': 'none'}]}, batch)
        self.assertIn('not in this batch', both[1][0])
        data, wrong = note_digest.fill({'notes': [draft]}, batch)
        self.assertEqual((wrong, note_digest.problems(data)), ([], []))
        self.assertIn('three rounds instead of two', json.dumps(data))      # the reviewer reads it in the pinned file
        self.finish(tid)
        self.write(self.path(), json.dumps(data))
        self.assertEqual(self.apply()[self.path()]['retired'], [old])
        self.assertIsNone(self.state(new))
        self.assertIn(new, [n['id'] for n in note_digest.candidates(self.conn)])       # its own turn comes
        self.assertIn('the ward lasts three rounds', self.prompt(self.submit(f'Check note {old}')))

    def test_a_draft_must_fit_its_batch(self):
        batch = [{'id': 1, 'text': 'a', 'after': 0, 'later': []}, {'id': 2, 'text': 'b', 'after': 0, 'later': []}]
        self.assertIn('no decision for #2', note_digest.fill({'notes': [{'id': 1, 'decision': 'keep'}]}, batch)[1][0])
        self.assertIn('not in this batch: #9', note_digest.fill({'notes': [], 'kept': [1, 2, 9]}, batch)[1][0])
        self.assertIn(b'PRINCIPLES', note_digest.RUNNING)
        for bad in ([], None, {'notes': None}, {'notes': [{'decision': 'keep'}]}, {'notes': [{'id': [1]}]}, {'notes': [3]},
                    {'notes': [], 'kept': None}, {'notes': [], 'kept': [1, 'x']}):
            self.assertEqual(len(note_digest.fill(bad, batch)[1]), 1, bad)

    def test_reviewers_findings_count_as_later_notes(self):
        old = self.note('Ward lasts two rounds')
        item = self.item(old, 'documented', doc='wiki/page.md')
        new = self.note(f'{working_notes.REVIEW_FOLLOW_UPS} PR #9: note #{old} is wrong', 'echo', pinned=False)
        notice = self.note(f'note #{old}: PR merged', 'echo', pinned=False)
        notes = [dict(r) for r in self.conn.execute('SELECT * FROM note_view')]
        self.assertEqual([n['id'] for n in note_digest.later_notes(notes[0], notes, {})], [new])
        self.assertIn(f'note #{new} names it', self.digest(item)['refused'][0]['why'])
        self.assertEqual(self.digest(dict(item, later=f'#{new}: the page is right'), name='b')['retired'], [old])

    def test_named_notes_a_session_has_take_no_room_from_a_new_one(self):
        ids = [self.note(f'Rule {i} ' + f'detail{i} ' * 220) for i in range(9)]
        tid = self.submit(f'Check notes {ids[1]}-{ids[-1]}')
        self.prompt(tid)
        NoteContextTests.received(self, tid)
        step = db.create_followup(self.conn, db.get(self.conn, tid), f'Compare note {ids[0]} with notes {ids[1]}-{ids[-1]}', source='cli')
        self.prompt(step)
        self.assertIn(ids[0], NoteContextTests.snapshot(self, step)[0]['delivered'])

    def test_a_correction_written_after_the_batch_keeps_the_note_live(self):
        old = self.note('Ward lasts two rounds')
        item = self.item(old, 'documented', doc='wiki/page.md')
        new = self.note(f'Correcting note #{old}: three rounds')
        self.assertIn(f'note #{new} names it', self.digest(item)['refused'][0]['why'])
        self.assertIsNone(self.state(old))

    def test_reviewers_get_the_later_notes_in_the_pinned_file(self):
        """A reviewer sees the commit, not the pull request's description or the notes."""
        skills = fixtures.DAEMON.parent / '.claude/skills'
        rubric = (skills / 'reviewer/SKILL.md').read_text().split('### Note digests')[1].split('###')[0]
        self.assertIn('`later`', rubric)
        self.assertNotIn('PR description say', rubric)
        self.assertIn('`later`', (skills / 'librarian/SKILL.md').read_text().split('## Note digest')[1].split('\n## ')[0])

    def test_kept_notes_are_not_asked_about_again_for_a_month(self):
        nid = self.note()
        self.age(50, nid)
        self.digest(self.item(nid, 'keep'))
        self.assertEqual((self.state(nid), note_digest.candidates(self.conn)), (None, []))
        self.conn.execute('UPDATE note_decisions SET ts=ts-40*86400')
        self.assertEqual([n['id'] for n in note_digest.candidates(self.conn)], [nid])

    def test_a_stale_digest_does_not_overrule_a_later_decision(self):
        nid = self.note()
        stale = self.item(nid, 'historical', reason='done')
        self.digest(self.item(nid, 'historical', reason='done'), name='b')
        note_digest.restore(self.conn, [nid])
        self.assertIn('changed after', self.digest(stale, name='c')['refused'][0]['why'])
        self.assertIsNone(self.state(nid))

    def test_session_hears_about_every_change_to_a_note_it_read(self):
        nid, tid = self.note('Stone Soles is Epic and neutralizes terrain'), self.submit('Stone Soles review')
        prompt = self.prompt(tid)
        self.assertIn('is Epic', prompt)
        NoteContextTests.received(self, tid)
        follow = lambda: db.create_followup(self.conn, db.get(self.conn, tid), f'Look at note {nid} again', source='cli')
        self.assertNotIn('neutralizes terrain', self.prompt(follow()))            # nothing changed
        db.update(self.conn, db.latest_in_chain(self.conn, tid)['id'], status='done', finished_at=time.time())
        self.digest(self.item(nid, 'documented', doc='wiki/page.md'))
        step = follow()
        self.assertIn('documented in wiki/page.md', self.prompt(step).split('Changed since you read them')[1])
        NoteContextTests.received(self, step)
        note_digest.undo(self.conn, self.path())
        prompt = self.prompt(follow())
        self.assertIn('it was retired and holds again', prompt)
        self.assertIn('neutralizes terrain', prompt)

    def test_restored_notes_respect_the_budget_and_are_not_acknowledged_unseen(self):
        ids = [self.note(f'Rule {i} ' + f'detail{i} ' * 150) for i in range(12)]
        tid = self.submit(f'Check notes {ids[0]}-{ids[5]}')
        self.prompt(tid)
        NoteContextTests.received(self, tid)
        seen = NoteContextTests.snapshot(self, tid)[0]['delivered']
        self.digest(*[self.item(i, 'historical', reason='x') for i in ids])
        step = db.create_followup(self.conn, db.get(self.conn, tid), 'go on', source='cli')
        self.prompt(step)
        NoteContextTests.received(self, step, session='s2')
        note_digest.undo(self.conn, self.path())
        self.cfg.raw['knowledge']['note_chars'] = 3000
        step = db.create_followup(self.conn, db.get(self.conn, step), 'palette', source='cli')
        prompt = self.prompt(step)
        snapshot, info = NoteContextTests.snapshot(self, step)
        self.assertLessEqual(info['chars'], 3000)
        self.assertTrue(snapshot['delivered'])
        self.assertEqual(set(snapshot['delivered']) | set(snapshot['openings']), set(seen))
        self.assertIn('it was retired and holds again', prompt.split('Openings only')[1])
        for i in set(seen) - set(snapshot['delivered']):
            self.assertNotEqual(snapshot['seen'][str(i)], 0)          # still owed in full

    def test_a_restored_note_the_objective_names_comes_first_and_in_full(self):
        """Review of PR #126, round 3: older receipts spent the budget before the named note."""
        ids = [self.note(f'Rule {i} ' + f'detail{i} ' * 150) for i in range(8)]
        tid = self.submit(f'Check notes {ids[0]}-{ids[-1]}')
        self.prompt(tid)
        NoteContextTests.received(self, tid)
        self.digest(*[self.item(i, 'historical', reason='x') for i in ids])
        step = db.create_followup(self.conn, db.get(self.conn, tid), 'go on', source='cli')
        self.prompt(step)
        NoteContextTests.received(self, step, session='s2')
        note_digest.undo(self.conn, self.path())
        step = db.create_followup(self.conn, db.get(self.conn, step), f'Look at note {ids[0]}', source='cli')
        self.cfg.raw['knowledge']['note_chars'] = 3000
        prompt = self.prompt(step)
        snapshot, _ = NoteContextTests.snapshot(self, step)
        self.assertEqual(snapshot['delivered'][0], ids[0])
        self.assertNotIn(ids[0], snapshot['openings'])
        self.assertIn('named in your objective; you read this; it was retired and holds again', prompt)
        self.assertLessEqual(sum(len(self.view(i)['text']) for i in snapshot['delivered']), 3000)
        self.assertEqual(set(snapshot['delivered']) | set(snapshot['openings']), set(ids))
        self.assertEqual(len(snapshot['delivered']) + len(snapshot['openings']), len(ids))      # each once
        for i in snapshot['openings']:
            self.assertNotEqual(snapshot['seen'][str(i)], self.view(i)['rev'])                   # still owed in full

    def test_corrections_are_followed_through_retired_notes(self):
        a = self.note('Ward lasts two rounds')
        b = self.note(f'Correcting note #{a}: ward lasts three rounds')
        c = self.note(f'Replacing note #{b}: wards end at the next campfire')
        self.digest(self.item(b, 'historical', reason=f'replaced by note #{c}', later=f'#{c} replaces it'))
        prompt = self.prompt(self.submit(f'Check note {a}'))
        self.assertIn('end at the next campfire', prompt)
        self.assertIn(f'historical: replaced by note #{c}', prompt)
        self.digest(self.item(c, 'documented', doc='wiki/page.md'), name='c')
        self.assertIn('documented in wiki/page.md', self.prompt(self.submit(f'Check note {a}')))

    def test_review_follow_ups_are_findings_not_notices(self):
        i = self.note('PR #111 review task #470 non-blocking observations: ["Finished staging copies grow without '
                      'a cleanup path and will reach the disk floor"]', source='echo', pinned=False)
        self.age(30, i)
        self.assertEqual(note_digest.expire_automatic(self.conn), 0)
        self.assertIn(i, [n['id'] for n in note_digest.candidates(self.conn)])

    def test_undo_and_restore_bring_notes_back(self):
        a, b = self.note('Alpha rule'), self.note('Beta rule')
        self.digest(self.item(a, 'documented', doc='wiki/page.md'), self.item(b, 'historical', reason='done'))
        self.assertEqual(note_digest.undo(self.conn, self.path()), [a, b])
        self.assertEqual((self.state(a), self.state(b)), (None, None))
        self.assertEqual(self.apply(), {})                                  # not applied again
        self.assertEqual(note_digest.undo(self.conn, self.path()), [])
        self.digest(self.item(a, 'historical', reason='done'), name='b')
        self.assertEqual(note_digest.restore(self.conn, [a, b]), [a])
        self.assertIsNone(self.state(a))

    def test_overlapping_digests_unwind_in_any_order(self):
        for first, second in (('x', 'y'), ('y', 'x')):
            nid = self.note(f'Rule undone {first} first')
            self.digest(self.item(nid, 'documented', doc='wiki/page.md'), name=first + 'x')
            self.digest(self.item(nid, 'historical', reason='done'), name=first + 'y')
            note_digest.undo(self.conn, self.path(first + first))
            self.assertEqual(self.state(nid), 'historical' if first == 'x' else 'documented')
            note_digest.undo(self.conn, self.path(first + second))
            self.assertEqual(self.view(nid)['rev'], 0)

    def test_a_failed_write_changes_nothing(self):
        a, b = self.note('Alpha rule'), self.note('Beta rule')
        self.digest(self.item(a, 'historical', reason='x'), self.item(b, 'historical', reason='x'))
        real, calls = note_digest._append, []
        def fail_second(*args, **kw):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError('disk full')
            return real(*args, **kw)
        for change in (lambda: note_digest.restore(self.conn, [a, b]), lambda: note_digest.undo(self.conn, self.path())):
            calls.clear()
            with patch.object(note_digest, '_append', fail_second), self.assertRaises(sqlite3.OperationalError):
                change()
            self.assertEqual((self.state(a), self.state(b)), ('historical', 'historical'))

    def test_reopened_workstream_still_sees_its_retired_notes(self):
        tid = self.submit('Build the pier')
        db.update(self.conn, tid, status='done', session_id='s', finished_at=time.time())
        nid = self.note('Pier pilings sit 2 units lower', 'codex', task_id=tid)
        for i in range(60):
            self.note(f'Unrelated lantern q{i} ' + ' '.join(f'shade{i}x{j}' for j in range(25)))
        self.digest(self.item(nid, 'documented', doc='wiki/page.md'))
        follow = db.create_followup(self.conn, db.get(self.conn, tid), 'Reopen: adjust railings', source='cli')
        prompt = self.prompt(follow)
        self.assertIn('Pier pilings sit', prompt)
        self.assertIn('documented in wiki/page.md', prompt)
        self.assertNotIn('Pier pilings sit', self.prompt(self.submit('Adjust railings')))

    def test_only_automatic_notices_expire_by_age(self):
        ids = {s: self.note(f'{s} says the widget changed', s, pinned=False) for s in ('echo', 'voice', 'claude')}
        busy = self.submit('still running')
        about = self.note(f'#{busy} needs a look', 'echo', pinned=False)
        self.age(40, *ids.values(), about)
        self.assertEqual(note_digest.expire_automatic(self.conn), 1)
        self.assertEqual([self.state(i) for i in (*ids.values(), about)], ['historical', None, None, None])
        note_digest.restore(self.conn, [ids['echo']])
        self.assertEqual(note_digest.expire_automatic(self.conn), 0)              # the owner's word stands

    def scheduled(self, **conf):
        self.cfg.raw['knowledge']['digest'] = dict(dict(enabled=True, min_notes=3, max_notes=5, min_hours=20, agent='fake',
                                                        workspace='ws', profile='read_only'), **conf)
        self.age(3, *[self.note(f'Settled fact {i}') for i in range(4)])
        found = patch('echo_daemon.context.discover_skills', return_value={'librarian': Path('x')})
        found.start()
        self.addCleanup(found.stop)

    def maintain(self):
        return note_digest.maintain(self.cfg, self.conn)

    def finish(self, tid, status='done', days=2):
        db.update(self.conn, tid, status=status, finished_at=time.time())
        self.conn.execute('UPDATE tasks SET created_at=created_at-? WHERE id=?', (days * 86400, tid))

    def test_a_digest_task_is_queued_in_batches_one_at_a_time(self):
        self.scheduled(min_notes=9)
        self.assertIn('4 notes are ready', self.maintain()['waiting'])
        self.cfg.raw['knowledge']['digest']['min_notes'] = 3
        tid = self.maintain()['queued']
        task = db.get(self.conn, tid)
        self.assertEqual((task['source'], task['skill'], task['profile']), ('note-digest', 'librarian', 'read_only'))
        batch = next(self.cfg.logs_dir.glob('note-digest-*.json'))
        self.assertIn(str(batch), task['objective'])
        self.assertEqual(len(json.loads(batch.read_text())['notes']), 4)
        for asked in (False, True):                                  # the CLI can't start a second one either
            self.assertIn('is queued', note_digest.queue(self.cfg, self.conn, asked=asked)[1])
        self.finish(tid, days=0)
        self.assertIn('recent', self.maintain()['waiting'])
        second = note_digest.queue(self.cfg, self.conn, asked=True)[0]
        self.assertEqual(len(list(self.cfg.logs_dir.glob('note-digest-*.json'))), 2)     # its own file
        self.finish(second)
        follow = db.create_followup(self.conn, db.get(self.conn, tid), 'finish the digest', source='cli')
        self.assertIn(f'#{follow} is queued', self.maintain()['waiting'])

    def test_the_newest_run_of_a_digest_pull_request_counts(self):
        self.scheduled()
        tid = self.maintain()['queued']
        self.finish(tid)
        add = lambda state: self.conn.execute('INSERT INTO merges(pr,title,branch,head_sha,author_task,author_agent,state,round,source,'
                                              "created_at,updated_at) VALUES (9,'t','b','h',?,'claude',?,0,'cli',1,1)", (tid, state))
        add('needs_owner')
        self.assertIn('PR #9 is needs_owner', self.maintain()['waiting'])
        add('merged')
        second = self.maintain()['queued']
        self.finish(second)
        # Closed or merged on GitHub, where Echo keeps its last state: neither may block for ever.
        self.conn.execute('INSERT INTO merges(pr,author_task,state,created_at,updated_at) VALUES (10,?,?,1,1)', (second, 'needs_owner'))
        self.assertIn('if it was closed, run', self.maintain()['waiting'])
        path = json.loads(self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='note_digest_batch'",
                                            (second,)).fetchone()[0])['path']
        nid = note_digest.candidates(self.conn)[0]['id']
        third, why = note_digest.queue(self.cfg, self.conn, asked=True)
        self.assertIsNone(why)
        self.finish(third)
        self.write(path, json.dumps({'version': 1, 'notes': [], 'kept': [nid]}))
        self.maintain()                                             # PR 10 stays needs_owner and holds nothing up
        fourth = self.conn.execute("SELECT MAX(id) FROM tasks WHERE source='note-digest'").fetchone()[0]
        self.assertGreater(fourth, third)

    def test_a_batch_merged_a_moment_ago_is_not_queued_again(self):
        self.scheduled()
        first = self.maintain()['queued']
        self.finish(first)
        self.conn.execute("INSERT INTO merges(pr,author_task,state,created_at,updated_at) VALUES (10,?,'merged',1,?)", (first, time.time()))
        self.assertIn('just merged', self.maintain()['waiting'])
        self.assertIn('just merged', note_digest.queue(self.cfg, self.conn, asked=True)[1])
        self.conn.execute('UPDATE merges SET updated_at=updated_at-7200')       # its PR held no digest: don't wait for ever
        self.assertIn('queued', self.maintain())

    def test_a_slow_export_does_not_lose_a_newer_note(self):
        self.note('First')
        other, replace = db.connect(self.cfg.db_path), os.replace
        self.addCleanup(other.close)

        def slow(*args):
            if len(patched.call_args_list) == 1:        # the first export stalls just before its last step
                db.add_note(other, 'Saved meanwhile', 'voice')
                working_notes.export(self.cfg, other)
            replace(*args)
        with patch.object(working_notes.os, 'replace', side_effect=slow) as patched:
            path = working_notes.export(self.cfg, self.conn)
        self.assertIn('Saved meanwhile', path.read_text())

    def test_after_asking_past_a_closed_pull_request_the_schedule_goes_on(self):
        self.scheduled()
        first = self.maintain()['queued']
        self.finish(first)
        self.conn.execute("INSERT INTO merges(pr,author_task,state,created_at,updated_at) VALUES (10,?,'needs_owner',1,1)", (first,))
        self.assertIn('if it was closed', self.maintain()['waiting'])
        second = note_digest.queue(self.cfg, self.conn, asked=True)[0]
        self.finish(second)
        self.assertNotIn('PR #10', self.maintain().get('waiting', ''))

    def test_an_old_digest_workstream_that_continues_still_counts(self):
        self.scheduled()
        first = self.maintain()['queued']
        self.finish(first)
        for _ in range(25):
            self.finish(self.submit('digest', source='note-digest'))
        follow = db.create_followup(self.conn, db.get(self.conn, first), 'finish it', source='cli')
        self.assertIn(f'#{follow} is queued', note_digest.queue(self.cfg, self.conn, asked=True)[1])

    def test_the_generated_command_runs_in_a_folder_with_spaces(self):
        self.scheduled()
        logs = self.tmp / 'Application Support' / 'runs'
        logs.mkdir(parents=True)
        with patch.object(type(self.cfg), 'logs_dir', logs):
            tid, _ = note_digest.queue(self.cfg, self.conn)
        objective = db.get(self.conn, tid)['objective']
        command = re.search(r'python3 (-m echo_daemon\.note_digest .+)\)\.', objective).group(1)
        batch = json.loads(next(logs.glob('note-digest-*.json')).read_text())
        path = json.loads(self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='note_digest_batch'",
                                            (tid,)).fetchone()[0])['path']
        nid = batch['notes'][0]['id']
        self.write(path, json.dumps({'notes': [{'id': nid, 'decision': 'documented', 'doc': 'wiki/page.md',
                                              'later': ' '.join(f"#{n['id']}" for n in batch['notes'][0]['later']) or 'none'}],
                                    'kept': [n['id'] for n in batch['notes'][1:]]}))
        (self.repo / 'daemon').mkdir()
        done = subprocess.run(f'{sys.executable} {command}', shell=True, cwd=self.repo / 'daemon', capture_output=True, text=True,
                              env={**os.environ, 'PYTHONPATH': str(fixtures.DAEMON), 'PYTHONDONTWRITEBYTECODE': '1'})
        self.assertEqual((done.stdout.strip(), done.returncode), ('ok', 0), done.stderr)
        self.assertEqual(json.loads((self.repo / path).read_text())['notes'][0]['text'], batch['notes'][0]['text'])

    def test_a_busy_database_postpones_a_digest_instead_of_losing_it(self):
        nid = self.note()
        self.write(self.path(), json.dumps({'version': 1, 'notes': [
            {'id': nid, 'text': self.view(nid)['text'], 'decision': 'historical', 'reason': 'done', 'later': 'none'}]}))
        with patch.object(note_digest, '_append', side_effect=sqlite3.OperationalError('database is locked')), \
                self.assertRaises(sqlite3.OperationalError):
            self.apply()
        self.assertEqual(self.apply()[self.path()]['retired'], [nid])

    def test_notes_about_a_waiting_pull_request_stay(self):
        nid, notice = self.note('PR #77 waits for the merge'), self.note('PR #77 needs you', 'echo', pinned=False)
        self.age(20, nid, notice)
        self.conn.execute("INSERT INTO merges(pr,state,created_at,updated_at) VALUES (77,'needs_owner',1,?)", (time.time(),))
        self.assertEqual((note_digest.expire_automatic(self.conn), note_digest.candidates(self.conn)), (0, []))
        self.assertIn('PR #77', self.digest(self.item(nid, 'historical', reason='x'))['refused'][0]['why'])
        self.conn.execute("UPDATE merges SET updated_at=1, state='authorization'")       # the pipeline still polls it
        self.assertEqual((note_digest.expire_automatic(self.conn), note_digest.candidates(self.conn)), (0, []))
        self.conn.execute("UPDATE merges SET state='needs_owner'")     # no news for two weeks: probably handled on GitHub
        self.assertEqual(note_digest.expire_automatic(self.conn), 1)
        self.assertEqual([n['id'] for n in note_digest.candidates(self.conn)], [nid])

    def test_digests_that_lead_nowhere_stop_and_say_so_once(self):
        self.scheduled()
        for _ in range(2):
            tid = self.maintain()['queued']
            self.finish(tid, 'failed')
        self.write(self.path('unrelated'), '{"version": 1, "notes": [{"decision": 5}]}')     # invalid, and not theirs
        self.assertIn('led to no applied digest', self.maintain()['alert'])
        self.assertNotIn('alert', self.maintain())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE status='queued'").fetchone()[0], 0)
        path = json.loads(self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='note_digest_batch'",
                                            (tid,)).fetchone()[0])['path']
        self.write(path, '{"version": 1, "notes": []}')                       # merged, but it decided nothing
        self.assertIn('led to no applied digest', self.maintain()['waiting'])
        nid = note_digest.candidates(self.conn)[0]['id']
        self.write(path, json.dumps({'version': 1, 'notes': [], 'kept': [nid]}))
        self.assertIn('queued', self.maintain())

    def test_evidence_states_what_records_show(self):
        tid = self.submit('Ward fix')
        db.update(self.conn, tid, status='done', finished_at=time.time())
        self.conn.execute("INSERT INTO asset_integrations(task_id,root_task,manifest,state,created_at) VALUES (?,?,'[]','done',?)",
                          (tid, tid, time.time()))
        self.conn.execute('INSERT INTO doc_updates(root_task,task_id,workspace,doc,mode,proposed,status,created_at,updated_at) '
                          "VALUES (?,?,'ws','x','entry','## Ward fix (local)','applied',1,1)", (tid, tid))
        note = dict(self.conn.execute('SELECT * FROM notes WHERE id=?', (self.note(f'#{tid} done'),)).fetchone())
        facts = note_digest.evidence(self.conn, note, working_notes.parents(self.conn))[0]
        for text in ('done', '1 batches copied into the main Force project', 'changelog entry: Ward fix (local)'):
            self.assertIn(text, facts)

    def test_unreleased_changes_come_from_the_changelog_and_served_build(self):
        log, manifest = self.tmp / 'log.md', self.tmp / 'm.json'
        self.cfg.raw['releases'] = {'changelog': str(log), 'manifest': str(manifest)}
        self.assertIsNone(note_digest.releases(self.cfg))
        manifest.write_text('{"id": "c1024b94aaaa"}')
        log.write_text('## Dec 16 — New ward (local)\nx\n\n## Dec 15 — Phone update live\nBuild `c1024b94` is live.\n\n'
                       '## Dec 14 — Old thing\ny\n')
        log.write_text(log.read_text().replace('## Dec 15', '## Dec 16 — Published early (published Dec 16)\nz\n\n## Dec 15'))
        self.assertEqual(note_digest.releases(self.cfg), {'served_build': 'c1024b94aaaa', 'recorded_in_changelog': True,
                                                         'unreleased_entries': ['Dec 16 — New ward (local)']})
        manifest.write_text('{"id": "ffffffff0000"}')
        self.assertFalse(note_digest.releases(self.cfg)['recorded_in_changelog'])


class UpkeepReportTests(unittest.TestCase):
    """Growth and overlap are flagged for explanation, never capped."""
    setUp = fixtures.DaemonTests.setUp
    submit = fixtures.DaemonTests.submit
    tearDown = NoteContextTests.tearDown

    def test_report_shows_backlog_duplicates_overlaps_sessions_and_growth(self):
        from echo_daemon import knowledge
        rule = db.add_note(self.conn, "Owner's standing preference: short labels", 'voice', pinned=True)
        a = db.add_note(self.conn, 'Memory pressure back to normal', 'echo')
        self.assertEqual(db.add_note(self.conn, 'Memory  pressure back to normal', 'echo'), a)   # one per day
        mine = db.add_note(self.conn, 'Memory pressure back to normal', 'claude')
        self.assertNotEqual(mine, a)                                   # agent and owner notes are kept
        tid = self.submit('x')
        now = time.time()
        for age, size in ((10, 1000), (9, 1100), (8, 1000), (1, 6000), (0.5, 6200)):
            self.conn.execute("INSERT INTO events(task_id, ts, kind, detail) VALUES (?,?,?,?)",
                              (tid, now - age * 86400, 'prompt_composition',
                               json.dumps({'total': size + 500, 'sections': {'objective': 500, 'Notes': size}})))
        self.conn.execute("INSERT INTO events(task_id, ts, kind, detail) VALUES (?,?,?,?)",
                          (tid, now, 'started', json.dumps({'prep': {'search_s': 31.0, 'total_s': 33.0}})))
        self.conn.execute("INSERT INTO events(task_id, ts, kind, detail) VALUES (?,?,?,?)",
                          (tid, now, 'session_context', json.dumps({'first': 90000, 'last': 400000, 'responses': 9})))
        r = knowledge.report(self.cfg, self.conn, now=now)
        self.assertEqual((r['notes']['live'], r['notes']['standing_rules']), (3, [rule]))
        self.assertEqual(r['notes']['next_digest'], 'turned off')
        self.assertEqual(r['notes']['duplicates'], [[a, mine]])
        self.assertEqual(r['sessions'][0]['last'], 400000)
        self.assertEqual({(f['section'], f['was'], f['now']) for f in r['growth_flags']},
                         {('Notes', 1000, 6100), ('total', 1500, 6600)})
        self.assertEqual(r['preparation']['search_s']['median'], 31.0)
        overlaps = knowledge.skill_overlaps([
            {'name': 'unity-build', 'use': 'Build the Unity WebGL player in the staging copy and publish it'},
            {'name': 'webgl-publish', 'use': 'Publish the Unity WebGL player build from the staging copy'},
            {'name': 'tooltips', 'use': 'Write combat tooltip descriptions in the owner voice'}])
        self.assertEqual([o['skills'] for o in overlaps], [['unity-build', 'webgl-publish']])


class SessionContextTests(unittest.TestCase):
    def test_claude_log_yields_context_size_once_per_response(self):
        import tempfile
        usage = lambda n: {'input_tokens': 5, 'cache_read_input_tokens': n, 'cache_creation_input_tokens': 10}
        lines = [{'type': 'assistant', 'session_id': 's', 'message': {'id': i, 'usage': usage(n), 'content': []}}
                 for i, n in (('a', 100), ('a', 100), ('b', 300))]
        lines.append({'type': 'assistant', 'parent_tool_use_id': 't', 'message': {'id': 'c', 'usage': usage(9000), 'content': []}})
        with tempfile.NamedTemporaryFile('w', suffix='.jsonl') as f:
            f.write('\n'.join(map(json.dumps, lines)))
            f.flush()
            stats = adapters.ClaudeAdapter.read(object.__new__(adapters.ClaudeAdapter), Path(f.name)).stats
        self.assertEqual(stats['context'], {'first': 115, 'last': 315, 'responses': 2})
