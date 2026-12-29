"""Fixed task diagnostics through a SQLite read-only connection, no log paths/SQL inputs.

The view includes the task's stored final report (what `echoctl show` prints), so a
read-only agent of either provider can read an earlier task's findings without searching
raw run logs, whose long lines defeat the search tools."""
from __future__ import annotations

import json
import sqlite3
import sys
import tomllib
from pathlib import Path

from . import execution
from .config import DEFAULT_CONFIG, expand

REPORT_TEXT_CHARS = 20000   # the agent's final message, cut to this; the report JSON is whole


def _report(task):
    """The stored echo-report, parsed; None when there is none or it isn't a JSON object."""
    try:
        report = json.loads(task['result_json']) if task['result_json'] else None
    except (json.JSONDecodeError, TypeError):
        return None
    return report if isinstance(report, dict) else None


def read_task(path, task_id):
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
        raise ValueError('task id must be a positive integer')
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        task = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not task:
            raise ValueError(f'no task #{task_id}')
        keys = ('id', 'status', 'agent', 'workspace', 'profile', 'started_at', 'finished_at',
                'result_summary', 'error', 'pid', 'pid_started', 'hold')
        text = task['result_text'] or ''
        return {**{key: task[key] for key in keys}, 'report': _report(task),
                'result_text': text[:REPORT_TEXT_CHARS] or None,
                'result_text_truncated': len(text) > REPORT_TEXT_CHARS,
                'execution': execution.inspection(conn, task_id),
                'process_note': 'Recorded process identity only; no OS liveness or descendant claim'}
    finally:
        conn.close()


def main():
    if len(sys.argv) != 3 or sys.argv[1] != 'task' or not sys.argv[2].isdigit():
        raise SystemExit('usage: echo-inspect task POSITIVE_ID')
    # The wrapper never accepts database/config/log paths or environment overrides.
    with Path(DEFAULT_CONFIG).open('rb') as stream:
        config = tomllib.load(stream)
    path = expand(config['daemon']['state_dir']) / 'echo.sqlite3'
    print(json.dumps(read_task(path, int(sys.argv[2])), indent=2))
