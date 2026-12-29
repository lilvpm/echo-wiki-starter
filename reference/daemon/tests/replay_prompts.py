"""Rebuild real launches with the current code and compare them with what was sent.

    sqlite3 "$HOME/Library/Application Support/Echo/echo.sqlite3" ".backup /tmp/echo-copy.sqlite3"
    python3 daemon/tests/replay_prompts.py /tmp/echo-copy.sqlite3 [TASK...] [--save DIR]
    python3 daemon/tests/replay_prompts.py /tmp/echo-copy.sqlite3 --recall

Never give it the live database: it works on its own scratch copy, but the source is read while
Echo writes. Notes, claims, receipts and other tasks' results are rewound to the launch; wiki hits
are the recorded ones (no search runs). --recall scores note selection against the
independent labels in fixtures/note-relevance.json. Use both before and after changing
working_notes, note_context, the claims section or the standing prompt text.
"""
import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))


def rewind(conn, ts=None, last_note=None):
    conn.execute('DELETE FROM note_decisions WHERE ts>?', (ts or 0,))
    if last_note is not None:
        conn.execute('DELETE FROM notes WHERE id>?', (last_note,))
        return
    conn.execute('DELETE FROM notes WHERE created_at>?', (ts,))
    conn.execute('UPDATE claims SET released_at=NULL WHERE released_at>? AND created_at<=?', (ts, ts))
    conn.execute('DELETE FROM claims WHERE created_at>?', (ts,))
    conn.execute("DELETE FROM events WHERE ts>? AND kind LIKE 'note_context%'", (ts,))
    conn.execute('DELETE FROM tasks WHERE created_at>?', (ts,))
    conn.execute("UPDATE tasks SET status='running', result_summary=NULL, result_json=NULL, result_text=NULL "
                 'WHERE finished_at>?', (ts,))


def rebuild(cfg, tid):
    """(prompt now, composition as sent)."""
    from echo_daemon import db, force_resources, runner, scheduling
    from echo_daemon.context import WikiHits
    daemon = runner.Daemon(cfg)
    conn = daemon.conn
    sent = conn.execute("SELECT ts, detail FROM events WHERE task_id=? AND kind='prompt_composition' ORDER BY id LIMIT 1",
                        (tid,)).fetchone()
    if not sent:
        return None, None
    conn.execute('PRAGMA foreign_keys=OFF')     # later tasks are removed for the replay
    conn.execute('SAVEPOINT replay')
    try:
        rewind(conn, sent['ts'])
        conn.execute('UPDATE tasks SET progress=NULL, result_json=NULL, result_text=NULL, result_summary=NULL WHERE id=?', (tid,))
        conn.execute('DELETE FROM checkpoints WHERE task_id=?', (tid,))
        task = dict(db.get(conn, tid), attempts=0, phase=None)
        seen = conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='context' ORDER BY id LIMIT 1", (tid,)).fetchone()
        seen = json.loads(seen['detail']) if seen else {}
        hits = WikiHits([{'path': f"{cfg.raw['context']['wiki_dir']}/{s}.md", 'slug': s, 'title': s.split('/')[-1], 'score': .5}
                         for s in seen.get('wiki_hits', [])], health=seen.get('wiki_health'))
        runner.wiki_hits = lambda *a, **k: hits
        ws = cfg.workspace(task['workspace'])
        prompt = daemon.prompt_for(task, ws) + scheduling.scope_note(cfg, conn, task) + force_resources.note(cfg, conn, task)
    finally:
        conn.execute('ROLLBACK TO replay')
        conn.execute('RELEASE replay')
        conn.close()
    return prompt, json.loads(sent['detail'])


def recall(cfg):
    from echo_daemon import db, working_notes
    conn = db.connect(cfg.db_path)
    total = dict(must=0, full=0, opening=0)
    for tid, label in json.loads((HERE / 'fixtures/note-relevance.json').read_text())['tasks'].items():
        conn.execute('SAVEPOINT replay')
        rewind(conn, last_note=label['last_note'])
        task = db.get(conn, int(tid))
        began = time.perf_counter()
        full, short, _ = working_notes.select(conn, task, task['objective'])
        took = time.perf_counter() - began
        conn.execute('ROLLBACK TO replay')
        conn.execute('RELEASE replay')
        full, short, must = {n['id'] for n, _ in full}, {n['id'] for n, _ in short}, set(label['must'])
        good = must | set(label['useful'])
        total['must'] += len(must)
        total['full'] += len(must & full)
        total['opening'] += len(must & short)
        print(f"#{tid}: needed {len(must)}, in full {len(must & full)}, as openings {len(must & short)}"
              f"; {len(full & good)} of {len(full)} full notes relevant; {took * 1000:.0f} ms"
              + (f"; MISSED {sorted(must - full - short)}" if must - full - short else ''))
    print(f"needed notes: {total['must']}; in full {total['full']}; as openings {total['opening']}; "
          f"left to search {total['must'] - total['full'] - total['opening']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('database', type=Path)
    parser.add_argument('tasks', type=int, nargs='*')
    parser.add_argument('--save', type=Path)
    parser.add_argument('--recall', action='store_true')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        os.environ['ECHO_STATE_DIR'] = tmp
        from echo_daemon import config, context
        (Path(tmp) / 'runs').mkdir()
        shutil.copy(args.database, Path(tmp) / 'echo.sqlite3')
        cfg = config.load()
        if args.recall:
            return recall(cfg)
        before, after = [], []
        for tid in args.tasks or [541, 553, 557, 572, 577, 579, 581, 583]:
            prompt, sent = rebuild(cfg, tid)
            if not sent:
                print(f'#{tid}: no recorded prompt')
                continue
            now = context.composition(prompt)
            before.append(sent['total'])
            after.append(now['total'])
            part = lambda c, *names: sum(v for k, v in c['sections'].items() if k.startswith(names))
            print(f"#{tid}: {sent['total']:,} -> {now['total']:,} characters (notes "
                  f"{part(sent, 'Echo note delivery', 'Working-note', 'Working notes'):,} -> {part(now, 'Working notes'):,}; "
                  f"claims {part(sent, 'Claims'):,} -> {part(now, 'Claims'):,})")
            if args.save:
                args.save.mkdir(parents=True, exist_ok=True)
                (args.save / f'{tid}.md').write_text(prompt)
        print(f'median: {statistics.median(before):,.0f} -> {statistics.median(after):,.0f}')


if __name__ == '__main__':
    main()
