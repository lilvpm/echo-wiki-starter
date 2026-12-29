"""SQLite task store. The daemon and the CLI both open it; WAL mode lets the
CLI read while the daemon writes.

Task lifecycle:
  queued -> running -> done | blocked | needs_decision | needs_approval | failed | timed_out | cancelled
  running -> queued            (infra failure or daemon restart, attempts remaining)
  queued/running -> cancel_requested -> cancelled
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

TERMINAL = {"done", "blocked", "needs_decision", "needs_approval", "failed", "timed_out", "cancelled"}
AUTO_SOURCES = ("auto-continue", "voice-auto-continue")   # automatic continuations (runner._auto_continue)
WAITING_ON_OWNER = ("needs_decision", "needs_approval", "blocked")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    objective       TEXT    NOT NULL,
    agent           TEXT    NOT NULL,
    workspace       TEXT    NOT NULL,
    profile         TEXT    NOT NULL,
    skill           TEXT,
    status          TEXT    NOT NULL DEFAULT 'queued',
    parent_id       INTEGER REFERENCES tasks(id),
    depends_on      INTEGER REFERENCES tasks(id),
    attempts        INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    max_turns       INTEGER,
    model           TEXT,      -- agent CLI model alias; NULL = the CLI's own default
    effort          TEXT,      -- reasoning effort; NULL = the CLI's own default
    model_used      TEXT,      -- what the provider actually ran (checked against the request)
    approval_id     INTEGER,   -- the owner approval this step may use (approvals.py)
    hold            TEXT,      -- safety stop: steps queued behind this one wait for the owner
    resume_session  TEXT,      -- provider session/thread id to resume from
    session_id      TEXT,      -- provider session/thread id of the latest attempt
    pid             INTEGER,
    pid_started     TEXT,      -- `ps -o lstart` of pid, to tell a reused pid apart
    log_path        TEXT,
    workdir         TEXT,      -- per-task git worktree, if the workspace uses one
    branch          TEXT,      -- branch checked out in that worktree when the task ended
    cli_version     TEXT,
    result_status   TEXT,
    result_summary  TEXT,
    result_json     TEXT,
    result_text     TEXT,      -- agent's final message, report block removed
    error           TEXT,
    created_at      REAL    NOT NULL,
    started_at      REAL,
    finished_at     REAL,
    source          TEXT    NOT NULL DEFAULT 'cli'
);
CREATE TABLE IF NOT EXISTS images (
    image_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, byte_count INTEGER NOT NULL,
    media_type TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
    created_at REAL NOT NULL, decoder_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS image_imports (
    id INTEGER PRIMARY KEY, image_id TEXT NOT NULL REFERENCES images(image_id),
    filename TEXT NOT NULL, label TEXT NOT NULL, method TEXT NOT NULL, imported_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_images (
    task_id INTEGER NOT NULL REFERENCES tasks(id), image_id TEXT NOT NULL REFERENCES images(image_id),
    position INTEGER NOT NULL, PRIMARY KEY(task_id, image_id), UNIQUE(task_id, position)
);
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id  INTEGER NOT NULL REFERENCES tasks(id),
    ts       REAL    NOT NULL,
    kind     TEXT    NOT NULL,
    detail   TEXT
);
CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL    NOT NULL,
    source     TEXT    NOT NULL,   -- voice | claude | codex | cli
    text       TEXT    NOT NULL,
    pinned     INTEGER NOT NULL DEFAULT 0   -- never retired without reviewed evidence; not "for everyone"
);
CREATE TABLE IF NOT EXISTS note_decisions (  -- append-only: what reviewed digests (or age) decided
    id INTEGER PRIMARY KEY, note_id INTEGER NOT NULL, ts REAL NOT NULL, actor TEXT NOT NULL,
    path TEXT,                   -- the digest it came from
    decision TEXT NOT NULL,      -- documented | historical | keep | revoke
    revokes INTEGER,             -- the decision a 'revoke' takes back
    doc TEXT, reason TEXT
);
CREATE INDEX IF NOT EXISTS note_decisions_note ON note_decisions(note_id);
CREATE INDEX IF NOT EXISTS note_decisions_revokes ON note_decisions(revokes);
CREATE TABLE IF NOT EXISTS note_digests (    -- approved digests applied from the wiki (note_digest.py)
    path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, applied_at REAL NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_pressure_state (
    id INTEGER PRIMARY KEY CHECK(id=1), detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS merges (       -- review-then-merge pipeline (automerge.py)
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    pr             INTEGER NOT NULL,
    branch         TEXT,
    title          TEXT,
    url            TEXT,
    author_task    INTEGER,
    author_agent   TEXT,
    state          TEXT    NOT NULL,   -- reviewing | fixing | checks | merged | needs_owner | abandoned
    round          INTEGER NOT NULL DEFAULT 0,
    review_task    INTEGER,
    fix_task       INTEGER,
    head_sha       TEXT,               -- the commit the review approved; the merge is pinned to it
    base_ref       TEXT,               -- the branch it was reviewed against; retargeting re-reviews
    owner_approved INTEGER NOT NULL DEFAULT 0,
    source         TEXT,
    detail         TEXT,
    created_at     REAL    NOT NULL,
    updated_at     REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS reviewer_quota (
    agent TEXT NOT NULL, blocked_until REAL NOT NULL, evidence_task INTEGER,
    detail TEXT, observed_at REAL NOT NULL, probe_task INTEGER,
    probe_until REAL, window TEXT NOT NULL DEFAULT 'legacy', PRIMARY KEY(agent, window)
);
CREATE TABLE IF NOT EXISTS reviewer_observations (task_id INTEGER PRIMARY KEY, quota TEXT);
CREATE TABLE IF NOT EXISTS review_attempts (
    task_id INTEGER PRIMARY KEY, merge_id INTEGER NOT NULL, policy TEXT NOT NULL,
    author_agent TEXT, author_task INTEGER, author_sessions TEXT NOT NULL,
    reviewer_agent TEXT NOT NULL, reviewer_session TEXT, selection_reason TEXT NOT NULL,
    quota_evidence TEXT NOT NULL, base_sha TEXT NOT NULL, head_sha TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'reviewing', created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS review_findings (
    pr INTEGER NOT NULL, finding_id TEXT NOT NULL, first_task INTEGER NOT NULL,
    last_task INTEGER NOT NULL, detail TEXT NOT NULL, state TEXT NOT NULL,
    resolved_head TEXT, evidence TEXT,
    PRIMARY KEY(pr, finding_id)
);
CREATE TABLE IF NOT EXISTS approvals (    -- owner approvals for gated actions (approvals.py)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER NOT NULL REFERENCES tasks(id),   -- the step that asked
    category   TEXT    NOT NULL,
    action     TEXT    NOT NULL,
    detail     TEXT,                                     -- the agent's request, JSON
    status     TEXT    NOT NULL,   -- pending | approved | in_use | used | denied | expired
    decided_by TEXT,               -- cli | voice | mac-dialog
    reason     TEXT,
    step_task  INTEGER,            -- the one resumed step allowed to use it
    dialog_pid INTEGER,            -- the Mac dialog showing it, if any
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS claims (       -- paths an Echo workstream is editing (approvals.py)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    root_task  INTEGER NOT NULL,
    task_id    INTEGER NOT NULL,
    workspace  TEXT    NOT NULL,
    path       TEXT    NOT NULL,
    created_at REAL    NOT NULL,
    released_at REAL                 -- set when the workstream ends; it must claim again to resume
);
CREATE TABLE IF NOT EXISTS claim_handoffs (   -- claims given back or handed on (coordination.py)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id    INTEGER NOT NULL,
    from_root   INTEGER NOT NULL,
    to_root     INTEGER,                      -- NULL: back to the pool
    path        TEXT    NOT NULL,
    by          TEXT    NOT NULL,             -- task #N (its own release) | cli | voice
    fingerprint TEXT,                         -- the file's sha256 prefix at the handoff
    created_at  REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS notices (          -- told to a workstream on its next step, once
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    root_task      INTEGER NOT NULL,
    text           TEXT    NOT NULL,
    detail         TEXT,
    created_at     REAL    NOT NULL,
    delivered_task INTEGER,
    delivered_at   REAL
);
CREATE TABLE IF NOT EXISTS doc_updates (      -- staged shared-doc changes (coordination.py)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    root_task  INTEGER NOT NULL,
    task_id    INTEGER NOT NULL,              -- the step that staged it
    workspace  TEXT    NOT NULL,
    doc        TEXT    NOT NULL,              -- absolute path
    mode       TEXT    NOT NULL,              -- edit (three-way merge) | entry (new entry)
    base       TEXT,                          -- edit: the doc when the draft began
    proposed   TEXT,                          -- edit: the staged draft; entry: the entry
    draft      TEXT,                          -- edit: the draft file the agent edits
    status     TEXT    NOT NULL,              -- drafting | staged | ready | applied | conflict | superseded | dropped
    detail     TEXT,
    before     TEXT,                          -- the doc just before the merge (rollback)
    after      TEXT,
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS doc_writes (       -- each attempt to write a shared doc, recorded first
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    update_id  INTEGER NOT NULL,
    doc        TEXT    NOT NULL,
    before     TEXT,                          -- exact content before (NULL: there was no doc)
    before_sha TEXT,
    new_sha    TEXT    NOT NULL,
    backup     TEXT,                          -- where the previous file is kept (never deleted by Echo)
    state      TEXT    NOT NULL,              -- prepared | applied | aborted | needs_owner
    detail     TEXT,
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS research_links (   -- research-first: the edit waits for its research
    edit_task     INTEGER PRIMARY KEY,
    research_task INTEGER NOT NULL,
    attached_at   REAL                        -- when the findings went into the edit's objective
);
CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id INTEGER NOT NULL REFERENCES tasks(id), dependency_id INTEGER NOT NULL REFERENCES tasks(id),
    condition TEXT NOT NULL, outcome_id TEXT,
    PRIMARY KEY(task_id, dependency_id)
);
CREATE TABLE IF NOT EXISTS execution_observations (
    task_id INTEGER NOT NULL, log_path TEXT NOT NULL, observed_at REAL NOT NULL,
    quota TEXT, PRIMARY KEY(task_id, log_path)
);
CREATE TABLE IF NOT EXISTS provider_windows (
    provider TEXT NOT NULL, window TEXT NOT NULL, detail TEXT NOT NULL,
    task_id INTEGER NOT NULL, observed_at REAL NOT NULL,
    PRIMARY KEY(provider, window)
);
CREATE TABLE IF NOT EXISTS live_quota_events (
    task_id INTEGER NOT NULL, log_path TEXT NOT NULL, signature TEXT NOT NULL,
    PRIMARY KEY(task_id, log_path, signature)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    task_id INTEGER PRIMARY KEY, updated_at REAL NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS progress_reports (
    task_id INTEGER NOT NULL, interval_number INTEGER NOT NULL, created_at REAL NOT NULL,
    detail TEXT NOT NULL, PRIMARY KEY(task_id, interval_number)
);
CREATE TABLE IF NOT EXISTS writer_workstreams (
    root_task INTEGER PRIMARY KEY, workspace TEXT NOT NULL, mode TEXT NOT NULL,
    staging TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_leases (
    id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, root_task INTEGER NOT NULL,
    scope TEXT NOT NULL, resource TEXT NOT NULL, created_at REAL NOT NULL, released_at REAL
);
CREATE TABLE IF NOT EXISTS asset_integrations (
    id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, root_task INTEGER NOT NULL,
    manifest TEXT NOT NULL, state TEXT NOT NULL, detail TEXT, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY, task_id INTEGER, kind TEXT NOT NULL,
    state TEXT NOT NULL, started_at REAL NOT NULL, updated_at REAL NOT NULL,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS staging_manifests (
    operation TEXT PRIMARY KEY REFERENCES operations(id), inventory BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS process_inventory (
    task_id INTEGER NOT NULL, log_path TEXT NOT NULL, pid INTEGER NOT NULL,
    identity TEXT NOT NULL, parent_pid INTEGER, group_id INTEGER,
    first_seen REAL NOT NULL, last_seen REAL NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY(task_id, log_path, pid, identity)
);
CREATE TABLE IF NOT EXISTS child_reservations (
    child_id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL,
    turns INTEGER NOT NULL, seconds REAL NOT NULL,
    returned_turns INTEGER, returned_seconds REAL, settled_at REAL, attached_at REAL
);
CREATE TABLE IF NOT EXISTS doc_access_blocks (
    doc TEXT PRIMARY KEY, detail TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS voice_confirmations (   -- one-time confirmations (voice_auth.py)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT    NOT NULL,   -- approval | merge | restart
    target      TEXT    NOT NULL,   -- approval:12 | pr:81 | restart
    fingerprint TEXT    NOT NULL,   -- the action exactly as it was read to the owner
    payload     TEXT    NOT NULL,   -- what confirming does (JSON)
    readback    TEXT    NOT NULL,
    code_hash   TEXT    NOT NULL,
    status      TEXT    NOT NULL,   -- pending | used | refused | expired | superseded
    owner_words TEXT,
    detail      TEXT,
    created_at  REAL    NOT NULL,
    expires_at  REAL    NOT NULL,
    decided_at  REAL
);
CREATE TABLE IF NOT EXISTS restarts (              -- owner-authorized daemon restarts (activation.py)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT    NOT NULL,   -- voice | cli
    from_sha   TEXT,               -- the checkout when it was authorized
    to_sha     TEXT,               -- the commit of main to update to first; NULL = restart only
    allow_uncommitted INTEGER NOT NULL DEFAULT 0,   -- the owner at the Mac restarts on local edits
    state      TEXT    NOT NULL,   -- pending | restarting | done | failed
    detail     TEXT,
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS steering (              -- owner clarifications for work already asked for (steering.py)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER NOT NULL,   -- the task the owner addressed
    target_id  INTEGER,            -- the step that carries it: pending/delivered on it, or the deferred step
    text       TEXT    NOT NULL,
    source     TEXT    NOT NULL,   -- voice-steer | cli-steer
    state      TEXT    NOT NULL,   -- pending | delivered | deferred | rejected | uncertain
    route      TEXT,               -- launch (first prompt) | live (running session) | followup (next step)
    detail     TEXT,
    written_at REAL,               -- live: claimed for writing, not proof of delivery
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_steering_target ON steering(target_id, state);
CREATE TABLE IF NOT EXISTS steering_channels (     -- live stdin channels by launch
    task_id    INTEGER NOT NULL,
    log_path   TEXT    NOT NULL,
    opened_at  REAL    NOT NULL,
    closed_at  REAL,
    PRIMARY KEY(task_id, log_path)
);
-- A cancelled task never runs again. Once a cancellation is accepted (cancel_requested) or
-- done (cancelled), no writer can put the row back in the queue or mark it running: the
-- update is skipped (its rowcount is 0). Writers check for cancellation themselves; this is
-- the backstop for any path that doesn't.
CREATE TRIGGER IF NOT EXISTS cancelled_tasks_never_resume
BEFORE UPDATE OF status ON tasks
WHEN OLD.status IN ('cancel_requested', 'cancelled') AND NEW.status IN ('queued', 'waiting_quota', 'running')
BEGIN
    SELECT RAISE(IGNORE);
END;
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id);
"""


def _add_column(conn, table: str, col: str, kind: str) -> None:
    """Additive migration that tolerates another connection adding the same column first
    (daemon, CLI and MCP server can all open the store right after an update)."""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e):
            raise


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
    for col, kind in (("workdir", "TEXT"), ("result_text", "TEXT"), ("branch", "TEXT"),
                      ("model", "TEXT"), ("effort", "TEXT"), ("model_used", "TEXT"),
                      ("approval_id", "INTEGER"), ("hold", "TEXT"),
                      # Task budgets (budget.py). The row is the ledger: retries, extensions and
                      # report recovery relaunch it and are charged to the same totals. With a
                      # budget, max_turns is the first run's allowance and timeout_seconds the
                      # total active time; NULL budget = the old per-run limits.
                      ("budget", "TEXT"), ("total_turns", "INTEGER"),
                      ("turns_used", "INTEGER DEFAULT 0"), ("active_seconds", "REAL DEFAULT 0"),
                      ("extensions", "INTEGER DEFAULT 0"),
                      ("phase", "TEXT"),           # NULL | extension | recovery: what the next/current launch is
                      ("next_turns", "INTEGER"),   # allowance for the next launch (NULL = max_turns)
                      ("continuation", "TEXT"),    # what a resumed continuation is told instead of the objective
                      ("deadline", "REAL"),        # this launch's wall-clock end (re-adoption after a restart)
                      ("progress", "TEXT"),        # live activity of the current/last launch (JSON)
                      ("cost_usd", "REAL DEFAULT 0"),   # provider-reported cost, incremental, observation only
                      ("session_cost", "REAL")):   # the session's cumulative reported cost at the last launch
        # additive migrations
        if col not in cols:
            _add_column(conn, "tasks", col, kind)
    for col, kind in (("resume_after", "REAL"), ("quota_reason", "TEXT"),
                      ("quota_retries", "INTEGER DEFAULT 0"), ('outcome_plan', 'TEXT'),
                      ('outcome_evidence', 'TEXT'), ('accounted_log', 'TEXT'), ('operations_used', 'INTEGER DEFAULT 0'),
                      # The owner closed this step's workstream (echoctl close): no longer waiting on them.
                      # Status and history stay as they were.
                      ('closed_at', 'REAL'), ('closed_reason', 'TEXT')):
        if col not in cols:
            _add_column(conn, "tasks", col, kind)
    if "task_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(notes)")}:
        _add_column(conn, "notes", "task_id", "INTEGER")       # the Echo step that wrote it
    # A note with what currently holds for it: its newest decision that wasn't revoked. state NULL is
    # live; documented | historical is retired: stored, searchable and shown to its own
    # workstream, not offered to others. rev tells two states of a note apart.
    conn.execute("""CREATE VIEW IF NOT EXISTS note_view AS SELECT n.id, n.created_at, n.source, n.text, n.pinned, n.task_id,
        COALESCE(d.id, 0) AS rev, d.decision AS state, d.doc, d.reason
        FROM notes n LEFT JOIN note_decisions d ON d.id = (SELECT MAX(x.id) FROM note_decisions x
            WHERE x.note_id = n.id AND x.decision NOT IN ('keep', 'revoke')
            AND NOT EXISTS (SELECT 1 FROM note_decisions r WHERE r.revokes = x.id))""")
    if "base_ref" not in {r["name"] for r in conn.execute("PRAGMA table_info(merges)")}:
        conn.execute("ALTER TABLE merges ADD COLUMN base_ref TEXT")
    merge_cols = {r['name'] for r in conn.execute('PRAGMA table_info(merges)')}
    for col, kind in (('checks_json', 'TEXT'), ('checks_at', 'REAL'),
                      ('checks_wait_started', 'REAL'), ('checks_alerted', 'TEXT'),
                      # The one commit, and the branch it merges into, that an owner
                      # authorization given after the review covers (voice). NULL with
                      # owner_approved = the Mac's flag, given in advance.
                      ('authorized_head', 'TEXT'), ('authorized_base', 'TEXT'),
                      ('authorized_base_sha', 'TEXT'),   # ... and the base commit it was checked against
                      # What Echo was about to merge, written before the merge is sent: the
                      # checked commit, branch and base. Whatever happens next (a crash, a lost
                      # reply), the outcome is compared with this before it is called a merge.
                      ('merging', 'TEXT'),
                      # A security notification that still has to reach the owner (title and
                      # text): stored with the event itself, cleared once it has been sent.
                      ('alert_pending', 'TEXT')):
        if col not in merge_cols:
            conn.execute(f'ALTER TABLE merges ADD COLUMN {col} {kind}')
    # Preserve old aggregate holds conservatively until native evidence can split
    # them. Atomic schema migration also supports another process opening the DB.
    conn.execute('BEGIN IMMEDIATE')
    try:
        quota_cols = {r['name'] for r in conn.execute('PRAGMA table_info(reviewer_quota)')}
        if 'probe_until' not in quota_cols:
            conn.execute('ALTER TABLE reviewer_quota ADD COLUMN probe_until REAL')
        if 'window' not in quota_cols:
            conn.execute('ALTER TABLE reviewer_quota RENAME TO reviewer_quota_legacy')
            conn.execute("""CREATE TABLE reviewer_quota (
                agent TEXT NOT NULL, blocked_until REAL NOT NULL, evidence_task INTEGER,
                detail TEXT, observed_at REAL NOT NULL, probe_task INTEGER, probe_until REAL,
                window TEXT NOT NULL DEFAULT 'legacy', PRIMARY KEY(agent, window))""")
            conn.execute("INSERT INTO reviewer_quota SELECT *, 'legacy' FROM reviewer_quota_legacy")
            conn.execute('DROP TABLE reviewer_quota_legacy')
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise
    return conn


def event(conn: sqlite3.Connection, task_id: int, kind: str, detail=None) -> None:
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail)
    conn.execute(
        "INSERT INTO events(task_id, ts, kind, detail) VALUES (?,?,?,?)",
        (task_id, time.time(), kind, detail),
    )


# A requested outcome may declare that the correct result is a security refusal
# (a negative test) and the exact shell command that probes it. Only the requester
# declares this, at creation; an agent's report can never turn an ordinary outcome
# into an expected refusal or choose the command that proves it.
OUTCOME_EXPECTATIONS = ('refused',)


def outcome_plan(outcomes) -> list | None:
    """Validate a requested checklist: strings, or
    {"requirement", "expect": "refused", "command": exact probe command}."""
    if outcomes is None:
        return None
    error = ('outcomes must be 1–30 nonempty requirements of at most 1000 characters, each a string '
             'or {"requirement": ..., "expect": "refused", "command": ...} with a distinct command '
             'of at most 2000 characters')
    if not isinstance(outcomes, list) or not 1 <= len(outcomes) <= 30:
        raise ValueError(error)
    plan, commands = [], set()
    for i, item in enumerate(outcomes):
        extra = {}
        if isinstance(item, dict):
            if (set(item) - {'requirement', 'expect', 'command'} or item.get('expect') not in OUTCOME_EXPECTATIONS):
                raise ValueError(error)
            command = item.get('command')
            if command is not None:
                # Identity is the exact text minus surrounding whitespace (execution.probe_identity):
                # quoted spaces and newlines name different targets or commands.
                identity = command.strip() if isinstance(command, str) else ''
                if not identity or len(command) > 2000 or identity in commands:
                    raise ValueError(error)
                commands.add(identity)
                extra['command'] = command
            item, extra = item.get('requirement'), {'expect': item['expect'], **extra}
        if not isinstance(item, str) or not item.strip() or len(item) > 1000:
            raise ValueError(error)
        plan.append({'id': str(i + 1), 'requirement': item, **extra})
    return plan


def create_task(conn, *, objective, agent, workspace, profile, skill=None, parent_id=None,
                depends_on=None, max_attempts, timeout_seconds, max_turns=None,
                resume_session=None, source="cli", model=None, effort=None, approval_id=None,
                budget=None, total_turns=None, outcomes=None, dependencies=None, image_ids=None) -> int:
    from . import images
    image_rows = images.selected_rows(conn, [] if image_ids is None else image_ids)
    plan = outcome_plan(outcomes)
    dependencies = [] if dependencies is None else dependencies
    if not isinstance(dependencies, list) or len(dependencies) > 30:
        raise ValueError('dependencies must be a list of at most 30 existing tasks')
    seen = set()
    for dependency in dependencies:
        if not isinstance(dependency, dict):
            raise ValueError('a dependency requires task and condition')
        parent = dependency.get('task')
        if type(parent) is not int or parent in seen or not get(conn, parent):
            raise ValueError('dependency must name a distinct existing task')
        seen.add(parent)
        if dependency.get('condition', 'done') not in ('done', 'terminal', 'outcome'):
            raise ValueError('dependency condition must be done, terminal or outcome')
        if dependency.get('outcome') is not None and not isinstance(dependency['outcome'], str):
            raise ValueError('dependency outcome id must be a string')
        if dependency.get('condition') == 'outcome' and not dependency.get('outcome'):
            raise ValueError('outcome dependency requires an outcome id')
    conn.execute("SAVEPOINT create_task")
    try:
        cur = conn.execute(
            """INSERT INTO tasks(objective, agent, workspace, profile, skill, parent_id, depends_on,
                   max_attempts, timeout_seconds, max_turns, resume_session, created_at, source,
                   model, effort, approval_id, budget, total_turns)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (objective, agent, workspace, profile, skill, parent_id, depends_on, max_attempts,
             timeout_seconds, max_turns, resume_session, time.time(), source, model, effort, approval_id,
             budget, total_turns),
        )
        task_id = cur.lastrowid
        for position, image in enumerate(image_rows):
            conn.execute('INSERT INTO task_images VALUES (?,?,?)', (task_id, image['image_id'], position))
        for dependency in dependencies:
            conn.execute('INSERT INTO task_dependencies VALUES (?,?,?,?)',
                         (task_id, dependency['task'], dependency.get('condition', 'done'), dependency.get('outcome')))
        if plan:
            update(conn, task_id, outcome_plan=json.dumps(plan))
        event(conn, task_id, "created", {"agent": agent, "workspace": workspace, "profile": profile,
                                         "skill": skill, "source": source, "model": model,
                                         "effort": effort,
                                         **({"budget": budget, "max_turns": max_turns, "total_turns": total_turns,
                                             "timeout_seconds": timeout_seconds} if budget else {})})
        conn.execute("RELEASE create_task")
        return task_id

    except BaseException:
        conn.execute("ROLLBACK TO create_task")
        conn.execute("RELEASE create_task")
        raise


def get(conn, task_id: int):
    return conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()


def update(conn, task_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))


def add_hold(conn, task_id: int, *flags: str) -> str | None:
    """Add flags to a step's hold, keeping every flag already there.

    A hold can carry a security tripwire, a model mismatch or an interrupted integration;
    process reconciliation lifts only cleanup flags, so a cleanup flag written over one of
    those would let reconciliation erase it (review #495, R1). Existing flags come first, so
    the 2,000-character cut can only shorten the new ones.
    """
    current = get(conn, task_id)['hold'] or ''
    added = [flag for flag in flags if flag and flag not in current]
    hold = '; '.join(([current] if current else []) + added)[:2000] or None
    if hold != (current or None):
        update(conn, task_id, hold=hold)
    return hold


def events_for(conn, task_id: int):
    return conn.execute("SELECT * FROM events WHERE task_id=? ORDER BY id", (task_id,)).fetchall()


def create_followup(conn, parent, text: str, *, source: str, max_turns=None,
                    timeout_seconds=None, objective: str | None = None,
                    model=None, effort=None, approval_id=None, limits: dict | None = None, image_ids=None) -> int:
    """Queue a task that resumes `parent`'s agent session with the owner's reply.
    `objective` replaces the default follow-up wording. If the parent is still
    queued or running, the follow-up waits for it (depends_on) and picks up its
    session when it ends: a workstream takes new instructions in order instead
    of refusing them. Model and effort carry over unless overridden.

    A follow-up is a new objective, so it gets a fresh budget: `limits` (from
    budget.resolve) or the parent's budget class and sizes."""
    from . import images
    # Omission inherits a snapshot; an explicit list (including []) replaces it.
    if image_ids is None:
        image_ids = images.task_ids(conn, parent['id'])
    if limits:
        max_turns, timeout_seconds = limits["max_turns"], limits["timeout_seconds"]
        budget, total_turns = limits["budget"], limits["total_turns"]
    else:
        budget, total_turns = parent["budget"], parent["total_turns"]
    pending = parent["status"] not in TERMINAL
    # A setup failure (for example initial fetch authentication) has no provider
    # session to resume. An explicit follow-up can start fresh in the same root
    # after the owner repairs it. A launched task with a lost session still fails.
    if (not pending and not parent["session_id"]
            and (parent['started_at'] is not None or parent['log_path'])):
        raise ValueError(f"task #{parent['id']} has no resumable session")
    objective = objective or (f"Follow-up on your earlier task #{parent['id']}:\n\n{text}\n\n"
                              "Continue from where you left off, within the same limits.")
    return create_task(
        conn, objective=objective, agent=parent["agent"], workspace=parent["workspace"],
        profile=parent["profile"], skill=parent["skill"], parent_id=parent["id"],
        depends_on=parent["id"] if pending else None,
        max_attempts=parent["max_attempts"],
        timeout_seconds=timeout_seconds or parent["timeout_seconds"],
        max_turns=max_turns or parent["max_turns"],
        resume_session=None if pending else parent["session_id"], source=source,
        model=model or parent["model"], effort=effort or parent["effort"], approval_id=approval_id,
        budget=budget, total_turns=total_turns, image_ids=image_ids)


def root_of(conn, task):
    while task["parent_id"]:
        task = get(conn, task["parent_id"])
    return task


def workstream(conn, task_id: int) -> list:
    """Every task in a task's tree (its root and all follow-ups), oldest first."""
    ids, frontier = set(), [root_of(conn, get(conn, task_id))["id"]]
    while frontier:
        ids.update(frontier)
        marks = ",".join("?" * len(frontier))
        frontier = [r["id"] for r in conn.execute(f"SELECT id FROM tasks WHERE parent_id IN ({marks})",
                                                    frontier).fetchall() if r["id"] not in ids]
    marks = ",".join("?" * len(ids))
    return conn.execute(f"SELECT * FROM tasks WHERE id IN ({marks}) ORDER BY id", tuple(ids)).fetchall()


# Follow-ups in these states don't carry the step they continue: it still needs the owner.
UNRESOLVED_FOLLOWUP = ("failed", "timed_out", "cancelled")


def attention(conn, t) -> str | None:
    """Why a step still needs the owner, or None when it doesn't (one rule for every view).

    A safety stop or a pending approval always counts. Otherwise a stopped step counts
    while it waits on the owner (needs_decision, needs_approval, blocked) unless the owner
    closed its workstream, a follow-up continued it (and didn't fail, time out or get
    cancelled: the follow-up then carries whatever is still open), or the approval it
    asked for has been decided (used or denied).
    """
    if t["hold"]:
        return f"safety stop: {t['hold']}"
    pending = conn.execute("SELECT id FROM approvals WHERE task_id=? AND status='pending' ORDER BY id DESC",
                           (t["id"],)).fetchone()
    if pending:
        return f"approval #{pending['id']} pending"
    if t["status"] not in WAITING_ON_OWNER or t["closed_at"]:
        return None
    marks = ",".join("?" * len(UNRESOLVED_FOLLOWUP))
    # Any later step continuing this one, directly or through a failed attempt (a failed
    # answer, then a successful retry of it), that didn't itself fail: it carries what's open.
    if conn.execute(f"WITH RECURSIVE later(id) AS (SELECT id FROM tasks WHERE parent_id=? "
                    f"UNION SELECT t.id FROM tasks t JOIN later l ON t.parent_id=l.id) "
                    f"SELECT 1 FROM tasks WHERE id IN (SELECT id FROM later) AND status NOT IN ({marks})",
                    (t["id"], *UNRESOLVED_FOLLOWUP)).fetchone():
        return None
    if t["status"] == "needs_approval":
        last = conn.execute("SELECT status FROM approvals WHERE task_id=? ORDER BY id DESC LIMIT 1",
                            (t["id"],)).fetchone()
        if last and last["status"] in ("used", "denied"):
            return None
    return t["status"]


def waiting_on_owner(conn, since: float | None = None) -> list[tuple]:
    """(task, reason) for every step that still needs the owner, newest first. `since`
    limits ordinary questions to recent ones; safety stops and pending approvals always show."""
    rows = conn.execute("SELECT * FROM tasks WHERE hold IS NOT NULL OR status IN (?,?,?) "
                        "OR id IN (SELECT task_id FROM approvals WHERE status='pending') ORDER BY id DESC",
                        WAITING_ON_OWNER).fetchall()
    out = []
    for t in rows:
        why = attention(conn, t)
        if why and (since is None or t["hold"] or why.startswith("approval #") or (t["finished_at"] or 0) > since):
            out.append((t, why))
    return out


def close_workstream(conn, task_id: int, reason: str, ready_docs: bool = False) -> tuple[list[int], list[int], bool]:
    """Owner: stop treating a workstream as waiting. Refuses while a step is live, a safety
    stop holds or an approval is pending: those are answered on their own terms first.
    Call inside the caller's write transaction. Returns (closed steps, the workstream's staged
    doc updates, whether they were marked ready). Only those rows change: never another
    workstream's update, and never a document's permission block (review #564)."""
    reason = " ".join((reason or "").split())
    if not reason:
        raise ValueError("say why it is closed")
    tree = workstream(conn, task_id)
    live = [t for t in tree if t["status"] not in TERMINAL]
    if live:
        raise ValueError(f"step #{live[0]['id']} is {live[0]['status']}; wait for it or cancel it first")
    held = [t for t in tree if t["hold"]]
    if held:
        raise ValueError(f"step #{held[0]['id']} has a safety stop; check it and release it "
                         f"(echoctl release {held[0]['id']}) before closing")
    ids = [t["id"] for t in tree]
    pending = conn.execute(f"SELECT id FROM approvals WHERE status='pending' AND task_id IN "
                           f"({','.join('?' * len(ids))})", ids).fetchone()
    if pending:
        raise ValueError(f"approval #{pending['id']} is pending; approve or deny it first")
    now, closed = time.time(), []
    for t in tree:
        if t["status"] in WAITING_ON_OWNER and not t["closed_at"]:
            update(conn, t["id"], closed_at=now, closed_reason=reason[:500])
            event(conn, t["id"], "owner_closed", {"reason": reason[:500], "status": t["status"]})
            closed.append(t["id"])
    staged = [r["id"] for r in conn.execute("SELECT id FROM doc_updates WHERE root_task=? AND status='staged' "
                                            "ORDER BY id", (tree[0]["id"],))]
    if ready_docs and staged:
        conn.execute(f"UPDATE doc_updates SET status='ready', detail='released by the owner (workstream closed)', "
                     f"updated_at=? WHERE status='staged' AND id IN ({','.join('?' * len(staged))})",
                     (now, *staged))
    return closed, staged, bool(ready_docs and staged)


def refuse_from_agent(what: str) -> None:
    """Owner-only CLI actions (approvals, clearing a safety stop) never come from an Echo task."""
    import os
    if os.environ.get("ECHO_TASK_ID"):
        raise ValueError(f"{what} can't be done from inside an Echo task (task #{os.environ['ECHO_TASK_ID']})")


def clear_holds(conn, task_id: int) -> int:
    """The owner has responded to a workstream: let steps queued behind a safety stop run."""
    held = [t["id"] for t in workstream(conn, task_id) if t["hold"]]
    for tid in held:
        update(conn, tid, hold=None)
        event(conn, tid, "hold_cleared", None)
    return len(held)


def live_continuation(conn, task):
    """Following automatic continuations from an ended step: the one still queued or running,
    or None. (A task that hasn't ended is returned as it is.)"""
    marks = ",".join("?" * len(AUTO_SOURCES))
    while task is not None and task["status"] in TERMINAL:
        task = conn.execute(f"SELECT * FROM tasks WHERE parent_id=? AND source IN ({marks}) "
                            "ORDER BY id DESC LIMIT 1", (task["id"], *AUTO_SOURCES)).fetchone()
    return task


def request_cancel(conn, task_id: int, source: str = "cli") -> None:
    """Stop a task and every instruction queued behind it ("stop that" means the lot). If the
    step has already ended and Echo continued it automatically, the continuation is what is
    still running under that name: it is cancelled instead."""
    t = get(conn, task_id)
    if not t:
        raise ValueError(f"task #{task_id} is not active")
    # Conditional: a step that ended (and possibly queued its automatic continuation) after
    # the read above must keep its terminal status, never become cancel_requested again.
    marks = ",".join("?" * len(TERMINAL))
    if not conn.execute(f"UPDATE tasks SET status='cancel_requested' WHERE id=? AND status NOT IN ({marks}) "
                        "AND status != 'cancel_requested'", (task_id, *TERMINAL)).rowcount:
        following = live_continuation(conn, get(conn, task_id))
        if following is None or following["id"] == task_id or following["status"] == "cancel_requested":
            raise ValueError(f"task #{task_id} is not active")
        return request_cancel(conn, following["id"], source=f"{source} (automatic continuation of #{task_id})")
    event(conn, task_id, "cancel_requested", {"source": source})
    queued = conn.execute("SELECT id FROM tasks WHERE depends_on=? AND parent_id=? AND status IN ('queued','waiting_quota')",
                          (task_id, task_id)).fetchall()
    for q in queued:
        request_cancel(conn, q["id"], source=f"{source} (queued behind #{task_id})")
    for q in conn.execute('SELECT t.id,t.status FROM tasks t JOIN child_reservations c ON c.child_id=t.id '
                          'WHERE c.parent_id=?', (task_id,)).fetchall():
        if q['status'] not in TERMINAL and q['status'] != 'cancel_requested':
            request_cancel(conn, q['id'], source=f'{source} (reserved child of #{task_id})')


def add_note(conn, text: str, source: str, pinned: bool = False, task_id: int | None = None) -> int:
    text = " ".join(text.split())
    if not text:
        raise ValueError("note is empty")
    if source == "echo" and not pinned:
        # Echo's own automatic notices (alerts, merge refusals) repeat verbatim; one per day
        # is enough for working memory. Owner, Claude and Codex notes are always kept.
        same = conn.execute("SELECT id FROM notes WHERE source='echo' AND pinned=0 AND text=? AND created_at>? "
                            "ORDER BY id DESC LIMIT 1", (text[:2000], time.time() - 86400)).fetchone()
        if same:
            return same[0]
    return conn.execute("INSERT INTO notes(created_at, source, text, pinned, task_id) VALUES (?,?,?,?,?)",
                        (time.time(), source, text[:2000], int(pinned), task_id)).lastrowid


def recent_notes(conn, limit: int = 30):
    """The newest live notes. Older ones are found by relevance (working_notes), not by age."""
    return conn.execute("SELECT * FROM note_view WHERE state IS NULL ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def latest_in_chain(conn, task_id: int):
    """The newest follow-up descending from task_id (or the task itself)."""
    t = get(conn, task_id)
    while t is not None:
        child = conn.execute("SELECT * FROM tasks WHERE parent_id=? ORDER BY id DESC LIMIT 1",
                             (t["id"],)).fetchone()
        if child is None:
            return t
        t = child
    return None


def reply_target(conn, task_id: int):
    """Where a new instruction for task_id's conversation should attach: the newest
    step that is still active or left a resumable session (skips steps cancelled
    before they ever ran)."""
    t = latest_in_chain(conn, task_id)
    while t is not None and t["status"] in TERMINAL and not t["session_id"] and t["parent_id"]:
        t = get(conn, t["parent_id"])
    return t
