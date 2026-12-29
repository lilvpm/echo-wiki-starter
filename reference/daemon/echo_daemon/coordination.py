"""Coordination between Echo workstreams that share a project (Force's main
folder, where one Claude and one Codex writer may run at once).

Three pieces, all on the task store (tables in db.SCHEMA):

- Claim handoffs. A workstream may give back its own claims (`echoctl unclaim`).
  The owner may hand the claims of a workstream that is *not running* (no step
  running or queued) to another one, or back to the pool (`echoctl handoff`).
  Live claims are never taken. Both workstreams are told on their next step,
  including whether the files changed since the handoff.
- Shared docs ([workspaces.X].shared_docs). Files nearly every task updates
  (Force's ECHO_* docs, SCRIPT_OVERVIEW) are not claimed: agents stage changes
  (`echoctl docs begin/stage/entry`) and the daemon merges staged updates into
  the real file one at a time, once a step of the staging workstream has ended
  `done`: a three-way merge (git merge-file) and a compare-and-swap write.
  A doc another workstream still claims waits; a conflict waits for a re-draft.
  Every update keeps its base, its content and the doc before and after it.
- Research first ([workspaces.X].research). A writing request can start with a
  read-only investigation that runs now, beside other work and without the
  writer lock; the editing step waits for it and gets its findings.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import db, operations
from .config import Config

log = logging.getLogger("echod")
DEFAULT_DRAFTS = "Temp/EchoDocDrafts"
DEFAULT_FINDINGS_CHARS = 12000
OPEN_DOC_STATES = ("drafting", "staged", "ready", "conflict", "blocked")


# ------------------------------------------------------------------ helpers
@contextmanager
def _tx(conn):
    conn.execute("BEGIN IMMEDIATE")  # check and write as one: two callers can't both win
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _norm(cfg: Config, workspace: str, path: str) -> str:
    from .approvals import _norm as norm
    return norm(path, cfg.workspace(workspace)["path"])


def _overlap(a: str, b: str) -> bool:
    from .approvals import _overlap as overlap
    return overlap(a, b)


def _fingerprint(path: str) -> str | None:
    p = Path(path)
    try:
        if p.is_dir():
            return "dir"
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable"


def _read(path: Path) -> str | None:
    """A file's text without newline translation (CRLF docs stay CRLF), or None if absent."""
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def _conf(cfg: Config) -> dict:
    return cfg.raw.get("coordination", {})


def _root(conn, task):
    return db.root_of(conn, task)


def _when(ts: float) -> str:
    return time.strftime("%b %d %H:%M", time.localtime(ts))


# ------------------------------------------------------------------ notices
def add_notice(conn, root_id: int, text: str, detail: dict | None = None) -> None:
    """Something a workstream should be told on its next step (delivered once)."""
    conn.execute("INSERT INTO notices(root_task, text, detail, created_at) VALUES (?,?,?,?)",
                  (root_id, text, json.dumps(detail) if detail else None, time.time()))


def _take_notices(conn, root_id: int, task_id: int) -> list[str]:
    rows = conn.execute("SELECT * FROM notices WHERE root_task=? AND delivered_at IS NULL ORDER BY id",
                        (root_id,)).fetchall()
    out = []
    for n in rows:
        text = n["text"]
        detail = json.loads(n["detail"]) if n["detail"] else {}
        changed = [p for p, fp in detail.get("fingerprints", {}).items() if _fingerprint(p) != fp]
        if detail.get("fingerprints"):
            text += (" Changed since then: " + ", ".join(changed) + "." if changed
                     else " None of them changed since then.")
        out.append(f"- {text}")
        conn.execute("UPDATE notices SET delivered_at=?, delivered_task=? WHERE id=?",
                     (time.time(), task_id, n["id"]))
    return out


# ------------------------------------------------------------------- claims
def _live_steps(conn, root_id: int) -> list:
    return [s for s in db.workstream(conn, root_id) if s["status"] not in db.TERMINAL]


def _held(conn, root_id: int) -> dict[str, list]:
    """A workstream's active claims by path. A workstream may claim the same path more
    than once (approvals.claim doesn't refuse its own overlaps), so one path can have
    several rows; releasing a path must release all of them."""
    held: dict[str, list] = {}
    for c in conn.execute("SELECT * FROM claims WHERE root_task=? AND released_at IS NULL ORDER BY id",
                          (root_id,)):
        held.setdefault(c["path"], []).append(c)
    return held


def _release(conn, rows, from_root: int, to_root: int | None, path: str, by: str,
             fingerprint: str | None, now: float) -> None:
    for c in rows:
        conn.execute("UPDATE claims SET released_at=? WHERE id=?", (now, c["id"]))
        conn.execute("INSERT INTO claim_handoffs(claim_id, from_root, to_root, path, by, fingerprint, "
                     "created_at) VALUES (?,?,?,?,?,?,?)",
                     (c["id"], from_root, to_root, path, by, fingerprint, now))


def unclaim(cfg: Config, conn, task, paths: list[str]) -> list[str]:
    """A workstream gives back some of its own claims (a voluntary handoff)."""
    root = _root(conn, task)
    wanted = list(dict.fromkeys(_norm(cfg, task["workspace"], p) for p in paths))
    from . import force_resources
    wanted = force_resources.claim_paths(cfg, conn, task, wanted)
    with _tx(conn):
        if conn.execute("SELECT 1 FROM asset_integrations WHERE root_task=? AND state IN ('applying','needs_reconciliation')",
                        (root['id'],)).fetchone():
            raise ValueError('claims stay reserved until asset integration is resolved')
        from . import scheduling
        reserved = [p for step in db.workstream(conn, root['id']) if step['status'] not in db.TERMINAL
                    for p in scheduling.held_paths(conn, step)]
        if any(_overlap(w, p) for w in wanted for p in reserved):
            raise ValueError('approved action resources stay claimed until its step ends')
        mine = _held(conn, root["id"])
        missing = [w for w in wanted if w not in mine]
        if missing:
            raise ValueError("not claimed by this workstream: " + ", ".join(missing)
                             + ("; its claims: " + ", ".join(mine) if mine else "; it holds no claims"))
        now = time.time()
        for w in wanted:
            _release(conn, mine[w], root["id"], None, w, f"task #{task['id']}", _fingerprint(w), now)
        db.event(conn, task["id"], "claims_released", wanted)
    return wanted


def handoff(cfg: Config, conn, from_task: int, paths: list[str], to_task: int | None = None,
            by: str = "cli") -> dict:
    """The owner moves claims from a workstream that isn't running to another one (or
    back to the pool). Refused while any step of the holder is running or queued: those
    claims are live. Only whole claims move (exactly as claimed), never part of a folder."""
    db.refuse_from_agent("handing off claims")
    t = db.get(conn, int(from_task))
    if not t:
        raise ValueError(f"no task #{from_task}")
    holder = _root(conn, t)
    target = None
    if to_task is not None:
        tt = db.get(conn, int(to_task))
        if not tt:
            raise ValueError(f"no task #{to_task}")
        target = _root(conn, tt)
        if target["id"] == holder["id"]:
            raise ValueError("that is the same workstream")
        if target["workspace"] != holder["workspace"]:
            raise ValueError(f"task #{target['id']} works in '{target['workspace']}', "
                             f"not '{holder['workspace']}'")
    wanted = list(dict.fromkeys(_norm(cfg, holder["workspace"], p) for p in paths))
    from . import force_resources
    wanted = force_resources.claim_paths(cfg, conn, t, wanted)
    with _tx(conn):
        if conn.execute("SELECT 1 FROM asset_integrations WHERE root_task=? AND state IN ('applying','needs_reconciliation')",
                        (holder['id'],)).fetchone():
            raise ValueError('resolve asset integration before handing off its claims')
        live = _live_steps(conn, holder["id"])
        if live:
            raise ValueError(
                f"task #{holder['id']}'s workstream has step #{live[0]['id']} {live[0]['status']}, so its "
                "claims are live and can't be handed off. Wait until it stops, or ask it to give them "
                "back itself (echoctl unclaim).")
        mine = _held(conn, holder["id"])
        missing = [w for w in wanted if w not in mine]
        if missing:
            raise ValueError(f"task #{holder['id']} holds no claim on exactly " + ", ".join(missing)
                             + ("; its claims: " + ", ".join(mine) if mine else "; it holds no claims"))
        if target is not None:
            tree = db.workstream(conn, target["id"])
            last = max((s for s in tree if s["finished_at"]), key=lambda s: s["finished_at"], default=None)
            ended = all(s["status"] in db.TERMINAL for s in tree) and not (
                last is not None and last["status"] in ("needs_decision", "needs_approval"))
            if ended:
                raise ValueError(f"task #{target['id']}'s workstream has ended; claims given to it would "
                                 "never be released. Hand them back to the pool instead (no target).")
            from .approvals import active_claims
            clashes = [f"{w} (task #{c['root_task']} claimed {c['path']})"
                       for c in active_claims(conn, holder["workspace"])
                       if c["root_task"] not in (holder["id"], target["id"])
                       for w in wanted if _overlap(w, c["path"])]
            if clashes:
                raise ValueError("already claimed by another Echo task: " + "; ".join(clashes[:5]))
        now = time.time()
        prints = {w: _fingerprint(w) for w in wanted}
        for w in wanted:
            _release(conn, mine[w], holder["id"], target and target["id"], w, by, prints[w], now)
            if target is not None:   # one row for the recipient, however many the holder had
                conn.execute("INSERT INTO claims(root_task, task_id, workspace, path, created_at) "
                             "VALUES (?,?,?,?,?)", (target["id"], int(to_task), holder["workspace"], w, now))
        listed = ", ".join(wanted)
        dest = f"task #{target['id']}" if target is not None else "the pool (anyone may claim them)"
        add_notice(conn, holder["id"],
                   f"On {_when(now)} the owner handed your claim(s) on {listed} to {dest} while your "
                   "workstream was stopped. Don't edit them unless you claim them again (refused while "
                   "another task holds them), and re-read them first.", {"fingerprints": prints})
        if target is not None:
            add_notice(conn, target["id"],
                       f"On {_when(now)} the owner handed you task #{holder['id']}'s claim(s) on {listed}. "
                       f"Task #{holder['id']} may have unfinished edits in them: re-read them, keep its "
                       "changes, and never overwrite work you did not make.", {"fingerprints": prints})
        db.event(conn, t["id"], "claims_handed_off", {"paths": wanted, "to": target and target["id"], "by": by})
    return {"from": holder["id"], "to": target and target["id"], "paths": wanted}


# -------------------------------------------------------------- shared docs
def shared_docs(cfg: Config, workspace: str) -> list[str]:
    ws = cfg.raw.get("workspaces", {}).get(workspace, {})
    return [_norm(cfg, workspace, p) for p in ws.get("shared_docs", [])]


def check_claim(cfg: Config, conn, task, wanted: list[str], root_id: int) -> None:
    """Called by approvals.claim: shared docs are staged, not claimed. A workstream that
    already holds such a claim (from before shared docs existed) keeps it."""
    docs = shared_docs(cfg, task["workspace"])
    if not docs:
        return
    held = {c["path"] for c in conn.execute(
        "SELECT path FROM claims WHERE root_task=? AND released_at IS NULL", (root_id,))}
    bad = sorted({w for w in wanted for d in docs if _overlap(w, d) and w not in held})
    if bad:
        raise ValueError(
            "shared docs are never claimed (every task updates them): " + ", ".join(bad)
            + ". Stage the change instead: echoctl docs begin --task $ECHO_TASK_ID <doc>, edit the "
            "draft it prints, then echoctl docs stage --task $ECHO_TASK_ID <doc> (or echoctl docs "
            "entry --task $ECHO_TASK_ID <doc> <file> for a new changelog entry). Claim narrower "
            "paths that leave the shared docs out.")


def _doc(cfg: Config, workspace: str, doc: str) -> str:
    d = _norm(cfg, workspace, doc)
    docs = shared_docs(cfg, workspace)
    if d not in docs:
        raise ValueError(f"'{doc}' is not a shared doc of '{workspace}'"
                         + (" (shared docs: " + ", ".join(docs) + ")" if docs else " (it has none)"))
    return d


def draft_path(cfg: Config, workspace: str, root_id: int, doc: str) -> Path:
    ws = cfg.workspace(workspace)
    base = ws["path"].resolve()
    rel = Path(doc).relative_to(base) if Path(doc).is_relative_to(base) else Path(Path(doc).name)
    return base / ws.get("doc_drafts", DEFAULT_DRAFTS) / f"task-{root_id}" / rel


def begin(cfg: Config, conn, task, doc: str, restart: bool = False) -> Path:
    """Start a draft of a shared doc: Echo records the doc as it is now (the base of the
    later merge) and copies it to a draft file the agent edits."""
    d = _doc(cfg, task["workspace"], doc)
    root = _root(conn, task)
    with _tx(conn):
        old = conn.execute("SELECT * FROM doc_updates WHERE root_task=? AND doc=? AND status='drafting'",
                           (root["id"], d)).fetchone()
        if old and not restart:
            raise ValueError(f"already drafting {d} at {old['draft']}: stage it (echoctl docs stage) "
                             "or start over with --restart (the old draft is kept in Echo's records)")
        if old:
            conn.execute("UPDATE doc_updates SET status='superseded', proposed=?, detail=?, updated_at=? "
                         "WHERE id=?", (_read(Path(old["draft"])), "draft restarted", time.time(), old["id"]))
        base = _read(Path(d)) or ""
        path = draft_path(cfg, task["workspace"], root["id"], d)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base.encode("utf-8"))
        now = time.time()
        conn.execute("INSERT INTO doc_updates(root_task, task_id, workspace, doc, mode, base, draft, status, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (root["id"], task["id"], task["workspace"], d, "edit", base, str(path), "drafting", now, now))
    return path


def stage(cfg: Config, conn, task, doc: str) -> int:
    """Hand the draft to Echo. It is merged once a step of this workstream ends `done`."""
    d = _doc(cfg, task["workspace"], doc)
    root = _root(conn, task)
    with _tx(conn):
        row = conn.execute("SELECT * FROM doc_updates WHERE root_task=? AND doc=? AND status='drafting'",
                           (root["id"], d)).fetchone()
        if not row:
            raise ValueError(f"no draft of {d}: run echoctl docs begin --task $ECHO_TASK_ID {doc} first")
        proposed = _read(Path(row["draft"]))
        if proposed is None:
            raise ValueError(f"the draft {row['draft']} is missing")
        if proposed == row["base"]:
            raise ValueError(f"the draft {row['draft']} is unchanged")
        conn.execute("UPDATE doc_updates SET proposed=?, task_id=?, status='staged', updated_at=? WHERE id=?",
                     (proposed, task["id"], time.time(), row["id"]))
        db.event(conn, task["id"], "doc_staged", {"update": row["id"], "doc": d})
    return row["id"]


def entry(cfg: Config, conn, task, doc: str, text: str) -> int:
    """Stage a new entry for a shared doc (a changelog entry, say). It goes where the doc
    keeps new entries ([workspaces.X].doc_entries: "top" = before the first "## "
    heading, newest first; otherwise at the end)."""
    d = _doc(cfg, task["workspace"], doc)
    if not text.strip():
        raise ValueError("the entry is empty")
    root = _root(conn, task)
    now = time.time()
    uid = conn.execute("INSERT INTO doc_updates(root_task, task_id, workspace, doc, mode, proposed, status, "
                       "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                       (root["id"], task["id"], task["workspace"], d, "entry", text, "staged", now, now)).lastrowid
    db.event(conn, task["id"], "doc_staged", {"update": uid, "doc": d, "mode": "entry"})
    return uid


def entry_place(cfg: Config, workspace: str, doc: str) -> str:
    places = cfg.raw.get("workspaces", {}).get(workspace, {}).get("doc_entries", {})
    return next((v for k, v in places.items() if _norm(cfg, workspace, k) == doc), "end")


def insert_entry(current: str, text: str, place: str) -> str:
    """The doc with the entry added, separated from its neighbours by one blank line."""
    body = text.strip("\n") + "\n"
    if place == "top":
        lines = current.splitlines(True)
        at = next((i for i, line in enumerate(lines) if line.startswith("## ")), None)
        if at is None:
            at = len(lines)
        head, tail = "".join(lines[:at]), "".join(lines[at:])
        if head and not head.endswith("\n\n"):
            head += "\n" if head.endswith("\n") else "\n\n"
        return head + body + ("\n" + tail if tail else "")
    if not current:
        return body
    return current + ("\n" if current.endswith("\n") else "\n\n") + body


def _get_update(conn, uid: int):
    u = conn.execute("SELECT * FROM doc_updates WHERE id=?", (int(uid),)).fetchone()
    if not u:
        raise ValueError(f"no doc update #{uid}")
    return u


def drop(conn, uid: int, by_task: int | None = None) -> None:
    """Withdraw an unapplied update. Its content stays in Echo's records."""
    u = _get_update(conn, uid)
    if u["status"] not in OPEN_DOC_STATES:
        raise ValueError(f"doc update #{uid} is {u['status']}")
    if by_task is not None and _root(conn, db.get(conn, by_task))["id"] != u["root_task"]:
        raise ValueError(f"doc update #{uid} belongs to task #{u['root_task']}'s workstream")
    unfinished = conn.execute("SELECT id FROM doc_writes WHERE update_id=? AND state='prepared'", (uid,)).fetchone()
    if unfinished:
        raise ValueError(f"doc update #{uid} has an unfinished write (#{unfinished['id']}); Echo settles it "
                         "on its next pass (restoring the doc if needed). Drop it after that.")
    conn.execute("UPDATE doc_updates SET status='dropped', detail=?, updated_at=? WHERE id=?",
                 (f"dropped by {'task #' + str(by_task) if by_task else 'the owner'}", time.time(), uid))


def mark_ready(conn, uid: int) -> None:
    """Owner: merge a staged update although no step of its workstream has ended done."""
    db.refuse_from_agent("releasing a doc update")
    with _tx(conn):
        u = _get_update(conn, uid)
        blocked = conn.execute('SELECT 1 FROM doc_access_blocks WHERE doc=?', (u['doc'],)).fetchone()
        if u['status'] not in ('staged', 'blocked') and not blocked:
            raise ValueError(f"doc update #{uid} is {u['status']}, not staged or permission-blocked")
        conn.execute('DELETE FROM doc_access_blocks WHERE doc=?', (u['doc'],))
        if u['status'] in ('staged', 'blocked'):
            conn.execute("UPDATE doc_updates SET status='ready', detail='released by the owner', updated_at=? "
                         "WHERE id=?", (time.time(), uid))
        # For an already terminal update, release only reconciliation of its
        # interrupted write. Never revive an applied/dropped proposal.


def updates(conn, include_closed: bool = False, limit: int = 30) -> list:
    q = "SELECT * FROM doc_updates"
    if not include_closed:
        q += f" WHERE status IN ({','.join('?' * len(OPEN_DOC_STATES))})"
    return conn.execute(q + " ORDER BY id DESC LIMIT ?",
                        ((*OPEN_DOC_STATES, limit) if not include_closed else (limit,))).fetchall()


def diff(u) -> str:
    """What the update changes, as a unified diff of its base and its content."""
    if u["mode"] == "entry":
        return "\n".join("+" + line for line in (u["proposed"] or "").splitlines())
    return "".join(difflib.unified_diff((u["base"] or "").splitlines(True), (u["proposed"] or "").splitlines(True),
                                        "base", "staged"))


def merge3(current: str, base: str, proposed: str) -> tuple[str, int]:
    """git merge-file (no repository needed): the merged text and the number of conflicts."""
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for name, text in (("current", current), ("base", base), ("proposed", proposed)):
            p = Path(tmp) / name
            p.write_bytes(text.encode("utf-8"))
            paths.append(str(p))
        r = subprocess.run(["git", "merge-file", "-p", "-L", "doc now", "-L", "draft base",
                            "-L", "staged update", *paths], capture_output=True, timeout=60, cwd=tmp)
    if not 0 <= r.returncode <= 127:
        raise RuntimeError(f"git merge-file failed: {r.stderr.decode(errors='replace').strip()[:300]}")
    return r.stdout.decode("utf-8"), r.returncode


# ------------------------------------------------ the doc write (recoverable)
# macOS has no compare-and-swap for file contents, so the write is built to lose
# nothing rather than to be race-free:
# 1. the operation is recorded first (doc_writes: the exact bytes before, their hash,
#    the new hash, where the original will be kept), committed before the doc is touched;
# 2. the doc is renamed into a backup (atomic) that Echo never deletes;
# 3. the new version is hard-linked into place, which fails if anyone created the doc
#    in between (their file stays);
# 4. the update is marked applied, with `before` taken from the record, not re-read.
# A crash or error at any point leaves the record, so the next attempt reconciles it
# (reconcile_doc), whatever its update's status, before any update reads that doc again,
# instead of starting over from whatever the doc holds then. An update can't be dropped
# while its write is unfinished.

def _sha(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def backup_path(cfg: Config, doc: Path, uid: int, wid: int) -> Path:
    """Where a write keeps the doc's previous file: Echo's state dir
    (doc-backups/update-N/write-M-<doc>) when it is on the doc's volume, since a
    rename can't cross volumes; otherwise a hidden file beside the doc."""
    root = cfg.state_dir / "doc-backups" / f"update-{uid}"
    try:
        root.mkdir(parents=True, exist_ok=True)
        if os.stat(root).st_dev == os.stat(doc.parent).st_dev:
            return root / f"write-{wid}-{doc.name}"
    except OSError:
        pass
    return doc.with_name(f".{doc.name}.echo-update-{uid}-write-{wid}.bak")


def _place(path: Path, text: str, mode: int | None) -> bool:
    """Create `path` holding `text`, only if nothing is there (a hard link of Echo's own
    temp file); False if someone created it first."""
    tmp = path.with_name(f".{path.name}.echo-{os.getpid()}-{time.time_ns()}.tmp")
    tmp.write_bytes(text.encode("utf-8"))
    try:
        if mode is not None:
            os.chmod(tmp, mode)
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)   # Echo's temp copy; the doc and the backup are other names


def _restore(doc: Path, backup: Path) -> bool:
    """Put a copy of the backup where the doc was (the backup itself stays)."""
    return _place(doc, _read(backup) or "", os.stat(backup).st_mode & 0o7777)


def _write_state(conn, wid: int, **fields) -> None:
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE doc_writes SET {cols}, updated_at=? WHERE id=?", (*fields.values(), time.time(), wid))


def _finish(conn, u, wid: int, after: str, notify=None) -> None:
    """The write landed: mark it and the update applied in one transaction, with the
    before-snapshot from the record."""
    w = conn.execute("SELECT * FROM doc_writes WHERE id=?", (wid,)).fetchone()
    late = None
    if w["backup"] and Path(w["backup"]).exists() and _sha(_read(Path(w["backup"]))) != w["before_sha"]:
        late = w["backup"]   # written through a handle still open on the old file
    detail = f"merged {_when(time.time())}" + (
        f"; a write made during the merge went into the kept backup {late}: merge it by hand" if late else "")
    with _tx(conn):
        _write_state(conn, wid, state="applied")
        conn.execute("UPDATE doc_updates SET status='applied', before=?, after=?, detail=?, updated_at=? "
                     "WHERE id=?", (w["before"] or "", after, detail, time.time(), u["id"]))
        db.event(conn, u["task_id"], "doc_applied", {"update": u["id"], "doc": u["doc"], "backup": w["backup"]})
    if late and notify:
        notify(f"Echo doc update #{u['id']}: check {Path(u['doc']).name}",
               f"someone wrote it while Echo replaced it; their version is in {late}")


def _write(cfg: Config, conn, u, current: str | None, new: str, notify=None) -> str:
    doc = Path(u["doc"])
    mode = doc.stat().st_mode & 0o7777 if current is not None else None
    now = time.time()
    wid = conn.execute("INSERT INTO doc_writes(update_id, doc, before, before_sha, new_sha, state, created_at, "
                       "updated_at) VALUES (?,?,?,?,?,'prepared',?,?)",
                       (u["id"], u["doc"], current, _sha(current), _sha(new), now, now)).lastrowid
    backup = None
    if current is not None:
        backup = backup_path(cfg, doc, u["id"], wid)
        _write_state(conn, wid, backup=str(backup))        # recorded before the rename
        try:
            os.rename(doc, backup)
        except FileNotFoundError:
            _write_state(conn, wid, state="aborted", detail="the doc disappeared before the write")
            _set(conn, u, detail="the doc disappeared while merging; trying again")
            return "retry"
        if _sha(_read(backup)) != _sha(current):           # saved after the merge read it
            _restore(doc, backup)
            _write_state(conn, wid, state="aborted", detail="the doc changed before the write")
            _set(conn, u, detail=f"the doc changed while merging; trying again (that version is also in {backup})")
            return "retry"
    try:
        placed = _place(doc, new, mode)
    except BaseException:
        if backup is not None and not doc.exists():
            try:
                _restore(doc, backup)
                _write_state(conn, wid, state="aborted", detail="the write failed; the original was restored")
            except OSError:
                log.exception("couldn't restore %s; the next attempt reconciles it", doc)
        raise
    if not placed:                                          # saved during the write: theirs stays
        _write_state(conn, wid, state="aborted", detail="someone saved the doc during the write; theirs stays")
        _set(conn, u, detail="the doc was saved during the merge; trying again")
        return "retry"
    _finish(conn, u, wid, new, notify)
    return "applied"


def reconcile_doc(conn, doc: str, notify=None) -> dict[int, str]:
    """Settle every write to this doc that was recorded but never finished (a crash or an
    error mid-write), whatever its update's status now (ready, conflict, dropped...).
    Runs before any update touches the doc. Returns {update id: "applied" | "conflict"}
    for updates this settled."""
    out = {}
    for w in conn.execute("SELECT * FROM doc_writes WHERE doc=? AND state='prepared' ORDER BY id",
                          (doc,)).fetchall():
        u = _get_update(conn, w["update_id"])
        path = Path(w["doc"])
        now = _read(path)
        backup = Path(w["backup"]) if w["backup"] else None
        if now is not None and _sha(now) == w["new_sha"]:   # it landed; only the record was missing
            _finish(conn, u, w["id"], now, notify)
            out[u["id"]] = "applied"
            continue
        if now is None and backup is not None and backup.exists():
            if _restore(path, backup):
                _write_state(conn, w["id"], state="aborted",
                             detail="interrupted; the original was restored from the backup")
            continue                                        # someone recreated it meanwhile: look again next pass
        if (now is None and w["before"] is None) or (now is not None and _sha(now) == w["before_sha"]):
            _write_state(conn, w["id"], state="aborted", detail="interrupted before the doc was replaced")
            continue
        why = (f"an interrupted Echo write to {path.name} (write #{w['id']}) can't be settled: the doc now "
               "holds something else" if now is not None else f"{path.name} is missing and its backup too")
        why += "; nothing was changed. Its previous content is in Echo's records" + (
            f" and in {backup}" if backup is not None and backup.exists() else "") + "."
        _write_state(conn, w["id"], state="needs_owner", detail=why)
        if u["status"] in OPEN_DOC_STATES:
            _set(conn, u, status="conflict", detail=why[:500])
            out[u["id"]] = "conflict"
        db.event(conn, u["task_id"], "doc_write_needs_owner", {"update": u["id"], "write": w["id"]})
        if notify:
            notify(f"Echo doc update #{u['id']} needs a look", why[:200])
    return out


def _doc_missing_unsettled(conn, doc: str) -> int | None:
    """A write the owner must settle while the doc is missing: nothing may recreate the
    doc from scratch until they do (its history is in that write's record)."""
    if Path(doc).exists():
        return None
    w = conn.execute("SELECT id FROM doc_writes WHERE doc=? AND state='needs_owner' AND before IS NOT NULL "
                     "ORDER BY id DESC LIMIT 1", (doc,)).fetchone()
    return w["id"] if w else None


def _set(conn, u, **fields) -> None:
    if all(u[k] == v for k, v in fields.items()):
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE doc_updates SET {cols}, updated_at=? WHERE id=?", (*fields.values(), time.time(), u["id"]))


def _promote(conn) -> None:
    """staged -> ready once a step of the same workstream, at or after the staging step,
    has ended done (a failed or cancelled step's docs wait for the owner)."""
    for u in conn.execute("SELECT * FROM doc_updates WHERE status='staged'").fetchall():
        if any(s["id"] >= u["task_id"] and s["status"] == "done" for s in db.workstream(conn, u["root_task"])):
            _set(conn, u, status="ready", detail="its workstream finished a step")


def integrate(cfg: Config, conn, notify=None) -> list[tuple[int, str]]:
    """Merge ready shared-doc updates into their docs, one at a time, oldest first.
    Called from the daemon loop, so integration is serialized by construction."""
    if not _conf(cfg).get("integrate_docs", True):
        return []
    _promote(conn)
    out = []
    # Unfinished writes first, for every doc and whatever their update's status, so a
    # dropped or held update's interrupted write is settled too.
    for (doc,) in conn.execute("SELECT DISTINCT doc FROM doc_writes WHERE state='prepared' AND doc NOT IN "
                              "(SELECT doc FROM doc_access_blocks)").fetchall():
        try:
            out += sorted(reconcile_doc(conn, doc, notify).items())
        except PermissionError as error:
            conn.execute('INSERT OR IGNORE INTO doc_access_blocks VALUES (?,?,?)',
                         (doc, f'permission denied during reconciliation: {error}'[:500], time.time()))
            if notify:
                notify('Echo reconciliation blocked', f'Permission denied for {doc}; interrupted snapshots retained')
        except (OSError, RuntimeError, ValueError, UnicodeDecodeError) as e:
            log.warning("settling unfinished writes to %s failed: %s", doc, e)
    for u in conn.execute("SELECT * FROM doc_updates WHERE status='ready' AND doc NOT IN "
                          "(SELECT doc FROM doc_access_blocks) ORDER BY id").fetchall():
        if conn.execute('SELECT 1 FROM doc_access_blocks WHERE doc=?', (u['doc'],)).fetchone():
            continue
        try:
            result = _apply(cfg, conn, u, notify)
        except PermissionError as error:
            conn.execute('INSERT OR IGNORE INTO doc_access_blocks VALUES (?,?,?)',
                         (u['doc'], f'permission denied: {error}'[:500], time.time()))
            _set(conn, u, status='blocked', detail=f'permission denied: {error}; owner must resolve and release'[:500])
            db.event(conn, u['task_id'], 'doc_permission_blocked', {'update': u['id'], 'doc': u['doc']})
            if notify:
                notify('Echo shared document blocked', f"Update #{u['id']}: permission denied; retained for reconciliation")
            result = 'blocked'
        except (OSError, RuntimeError, ValueError, UnicodeDecodeError, subprocess.TimeoutExpired) as e:
            _set(conn, u, detail=f"couldn't merge yet: {e}"[:500])
            result = "error"
        out.append((u["id"], result))
    return out


def _apply(cfg: Config, conn, u, notify=None) -> str:
    from .approvals import active_claims
    doc = Path(u["doc"])
    if u["doc"] not in shared_docs(cfg, u["workspace"]):   # checked again: the config may have changed
        _set(conn, u, detail="held: no longer a shared doc in the config")
        return "waiting"
    holders = [c for c in active_claims(conn, u["workspace"], exclude_root=u["root_task"])
               if _overlap(c["path"], u["doc"])]
    if holders:
        _set(conn, u, detail=f"waiting: task #{holders[0]['root_task']} still claims {holders[0]['path']}")
        return "waiting"
    # Any unfinished write to this doc (this update's or another's, e.g. one that failed
    # earlier in this same pass) is settled before the doc is read: never a fresh "before".
    settled = reconcile_doc(conn, u["doc"], notify)
    if u["id"] in settled:
        return settled[u["id"]]
    stuck = _doc_missing_unsettled(conn, u["doc"])
    if stuck:
        _set(conn, u, detail=f"waiting: {doc.name} is missing and write #{stuck} needs the owner "
                             "(its history is in Echo's records; echoctl docs show)")
        return "waiting"
    current = _read(doc)
    cur = current or ""
    if u["mode"] == "entry":
        if u["proposed"].strip() in cur:
            _set(conn, u, status="applied", before=cur, after=cur, detail="already in the doc")
            return "applied"
        new = insert_entry(cur, u["proposed"], entry_place(cfg, u["workspace"], u["doc"]))
    elif cur == u["base"]:
        new = u["proposed"]
    elif cur == u["proposed"]:
        _set(conn, u, status="applied", before=cur, after=cur, detail="already in the doc")
        return "applied"
    else:
        new, conflicts = merge3(cur, u["base"] or "", u["proposed"])
        if conflicts:
            why = (f"{conflicts} conflict(s) with changes made to the doc since the draft began; "
                   "nothing was written")
            _set(conn, u, status="conflict", detail=why)
            add_notice(conn, u["root_task"],
                       f"Your staged update #{u['id']} to {u['doc']} conflicts with changes made since your "
                       "draft began and was not merged. Start a new draft (echoctl docs begin --restart), "
                       f"bring your change into it, stage it, then drop #{u['id']} (echoctl docs drop).")
            db.event(conn, u["task_id"], "doc_conflict", {"update": u["id"], "doc": u["doc"]})
            if notify:
                notify(f"Echo doc update #{u['id']} needs a re-draft", f"{doc.name}: {why}")
            return "conflict"
    return _write(cfg, conn, u, current, new, notify)


# ----------------------------------------------------------- research first
RESEARCH_BRIEF = (
    "(Research first: this is the read-only investigation for an editing request. Change "
    "nothing. An editing step in {workspace} runs after you finish and gets your findings. "
    "Find the files, current behaviour and constraints involved; list the exact files or "
    "folders it will need to edit and claim, and any shared docs it should stage; note "
    "risks, dependencies on other work in progress (other Echo tasks' claims, the owner's "
    "open sessions) and questions for the owner. Do not launch Unity or other heavy "
    "processes. Put a short summary in the echo-report summary and the full findings in "
    "your final message.)\n\nThe editing request:\n")


def research_pair(cfg: Config, workspace: str) -> tuple[str, str]:
    """[workspaces.X].research = "workspace:profile": a read-only, non-exclusive pair on
    the same project. Anything else is refused: research must not take a writer's lock
    or be able to edit."""
    spec = cfg.raw.get("workspaces", {}).get(workspace, {}).get("research")
    if not spec or ":" not in spec:
        raise ValueError(f"workspace '{workspace}' has no research step configured "
                         f"([workspaces.{workspace}].research = \"workspace:profile\")")
    rws, rprof = spec.split(":", 1)
    prof = cfg.profile(rprof)
    problems = []
    if prof.get("exclusive", True):
        problems.append("its profile takes a workspace lock (set exclusive = false)")
    if prof.get("approvals") or prof.get("claude_permission_mode", "dontAsk") != "dontAsk":
        problems.append("its profile has owner-level access")
    if any(r.split("(")[0] in ("Edit", "Write", "NotebookEdit") for r in prof.get("claude_allowed", [])):
        problems.append("its profile may edit files")
    if prof.get("codex_sandbox", "read-only") != "read-only":
        problems.append("its Codex sandbox isn't read-only")
    if cfg.workspace(rws)["path"].resolve() != cfg.workspace(workspace)["path"].resolve():
        problems.append(f"'{rws}' is a different project")
    if problems:
        raise ValueError(f"research step {spec} for '{workspace}' refused: " + "; ".join(problems))
    return rws, rprof


def research_first(cfg: Config, conn, *, objective: str, agent: str, workspace: str, profile: str,
                   source: str, research_limits: dict, edit_limits: dict, model=None, effort=None,
                   max_attempts: int = 1, continue_task: int | None = None, check=None,
                   research_budget=None, edit_budget=None) -> tuple[int, int]:
    """Queue a read-only research step (runs now) and the editing step that waits for it.
    With continue_task, the editing step is the next instruction of that workstream
    instead of a new one. `check(conn)` runs inside the transaction after the research
    step exists (voice caps); raising there queues nothing."""
    rws, rprof = research_pair(cfg, workspace)
    from . import budget
    research_limits = {**research_limits, **budget.resolve(cfg, rprof, research_budget)}
    edit_limits = {**edit_limits, **budget.resolve(cfg, profile, edit_budget)}
    if (research_budget or edit_budget) and not budget.conf(cfg):
        raise ValueError('budgets are not configured')
    cfg.validate_task(agent, rws, rprof)
    cfg.validate_task(agent, workspace, profile)
    cfg.validate_model(agent, model, effort)
    with _tx(conn):
        rid = db.create_task(
            conn, objective=RESEARCH_BRIEF.format(workspace=workspace) + objective.strip(), agent=agent,
            workspace=rws, profile=rprof, max_attempts=max_attempts,
            timeout_seconds=research_limits["timeout_seconds"], max_turns=research_limits.get("max_turns"),
            source=source, model=model, effort=effort,
            budget=research_limits.get('budget'), total_turns=research_limits.get('total_turns'))
        if check:
            check(conn)
        note = (f"\n\n(Research first: read-only task #{rid} investigates this before you start; "
                "its findings are added below when it finishes.)")
        if continue_task is not None:
            first = db.get(conn, int(continue_task))
            if not first:
                raise ValueError(f"no task #{continue_task}")
            parent = db.reply_target(conn, first["id"])
            if (parent["workspace"], parent["profile"], parent["agent"]) != (workspace, profile, agent):
                raise ValueError(f"task #{continue_task} is a {parent['agent']} {parent['profile']} task in "
                                 f"'{parent['workspace']}', not {agent} {profile} in '{workspace}'")
            eid = db.create_followup(conn, parent, objective.strip() + note, source=source,
                                     max_turns=edit_limits.get("max_turns"),
                                     timeout_seconds=edit_limits.get("timeout_seconds"),
                                     objective=None, model=model, effort=effort,
                                     limits=edit_limits if edit_limits.get('budget') else None)
        else:
            eid = db.create_task(
                conn, objective=objective.strip() + note, agent=agent, workspace=workspace, profile=profile,
                max_attempts=max_attempts, timeout_seconds=edit_limits["timeout_seconds"],
                max_turns=edit_limits.get("max_turns"), source=source, model=model, effort=effort,
                budget=edit_limits.get('budget'), total_turns=edit_limits.get('total_turns'))
        conn.execute("INSERT INTO research_links(edit_task, research_task) VALUES (?,?)", (eid, rid))
        db.event(conn, eid, "research_first", {"research_task": rid})
    return rid, eid


def launch_gate(conn, t) -> str | None:
    """None: may launch. "wait": its research step is still going. Anything else: why
    the editing step can't run (its research didn't finish done)."""
    for edge in conn.execute('SELECT * FROM task_dependencies WHERE task_id=?', (t['id'],)).fetchall():
        dependency = db.get(conn, edge['dependency_id'])
        if dependency['hold'] or dependency['status'] not in db.TERMINAL:
            return 'wait'
        if edge['condition'] == 'done' and dependency['status'] != 'done':
            return f"dependency #{dependency['id']} ended {dependency['status']}"
        if edge['condition'] == 'outcome':
            coverage = json.loads(dependency['outcome_evidence'] or '[]')
            if not any(row.get('id') == edge['outcome_id'] and row.get('status') == 'done'
                       and row.get('evidence') for row in coverage):
                return f"dependency #{dependency['id']} has no completed evidence for outcome {edge['outcome_id']}"
    link = conn.execute("SELECT research_task FROM research_links WHERE edit_task=?", (t["id"],)).fetchone()
    if not link:
        return None
    r = db.get(conn, link["research_task"])
    if r["status"] not in db.TERMINAL or operations.pending_success(r):
        return "wait"
    if r["status"] != "done":
        return (f"its read-only research step #{r['id']} ended '{r['status']}', so nothing was edited; "
                "answer or rerun the research, then ask for the edit again")
    return None


def before_launch(cfg: Config, conn, t):
    """Add what the step should know to its objective, once: findings of its research
    step and notices for its workstream (claim handoffs, doc conflicts)."""
    extra = []
    link = conn.execute("SELECT * FROM research_links WHERE edit_task=? AND attached_at IS NULL",
                        (t["id"],)).fetchone()
    if link:
        r = db.get(conn, link["research_task"])
        cap = int(_conf(cfg).get("research_findings_chars", DEFAULT_FINDINGS_CHARS))
        found = "\n\n".join(x.strip() for x in (r["result_summary"] or "", r["result_text"] or "") if x and x.strip())
        if len(found) > cap:
            found = found[:cap].rstrip() + f"\n[... cut at {cap} characters; the full text: echoctl show {r['id']}]"
        extra.append(f"## Research findings (read-only task #{r['id']})\n{found or '(no findings text)'}\n"
                     "They were gathered before this step: re-read files before editing, others may "
                     "have changed them since.")
        conn.execute("UPDATE research_links SET attached_at=? WHERE edit_task=?", (time.time(), t["id"]))
    notices = _take_notices(conn, _root(conn, t)["id"], t["id"])
    if notices:
        extra.append("## Echo coordination notices\n" + "\n".join(notices))
    if not extra:
        return t
    db.update(conn, t["id"], objective=t["objective"].rstrip() + "\n\n" + "\n\n".join(extra))
    db.event(conn, t["id"], "coordination_context", {"research": bool(link), "notices": len(notices)})
    return db.get(conn, t["id"])


# ------------------------------------------------------------------ the CLI
def add_cli(sub) -> None:
    """echoctl unclaim / handoff / docs / research-first."""
    s = sub.add_parser("unclaim", help="give back some of a task's own claims (agents use this)")
    s.add_argument("paths", nargs="+")
    s.add_argument("--task", type=int, help="defaults to $ECHO_TASK_ID")
    s.set_defaults(fn=_cmd_unclaim)

    s = sub.add_parser("handoff", help="owner: move claims of a stopped workstream to another (or the pool)")
    s.add_argument("from_task", type=int)
    s.add_argument("paths", nargs="+", help="exactly as claimed (see echoctl claims)")
    s.add_argument("--to", type=int, help="the task that gets them (default: nobody)")
    s.set_defaults(fn=_cmd_handoff)

    s = sub.add_parser("docs", help="staged shared-doc updates")
    dsub = s.add_subparsers(dest="docs_cmd", required=True)
    d = dsub.add_parser("list", help="open updates (--all: also applied and dropped)")
    d.add_argument("--all", action="store_true")
    d.set_defaults(fn=_cmd_docs_list)
    d = dsub.add_parser("show", help="one update and its diff")
    d.add_argument("id", type=int)
    d.add_argument("--before", action="store_true", help="print the doc as it was before the merge")
    d.set_defaults(fn=_cmd_docs_show)
    for name, fn, hlp in (("begin", _cmd_docs_begin, "start a draft of a shared doc (prints its path)"),
                          ("stage", _cmd_docs_stage, "hand the draft to Echo for merging")):
        d = dsub.add_parser(name, help=hlp)
        d.add_argument("doc")
        d.add_argument("--task", type=int, help="defaults to $ECHO_TASK_ID")
        if name == "begin":
            d.add_argument("--restart", action="store_true", help="discard the open draft (kept in Echo's records)")
        d.set_defaults(fn=fn)
    d = dsub.add_parser("entry", help="stage a new entry (e.g. a changelog entry) for a shared doc")
    d.add_argument("doc")
    d.add_argument("file", help="file with the entry, or - for stdin")
    d.add_argument("--task", type=int, help="defaults to $ECHO_TASK_ID")
    d.set_defaults(fn=_cmd_docs_entry)
    d = dsub.add_parser("drop", help="withdraw an unapplied update (its content is kept)")
    d.add_argument("id", type=int)
    d.add_argument("--task", type=int, help="defaults to $ECHO_TASK_ID")
    d.set_defaults(fn=_cmd_docs_drop)
    d = dsub.add_parser("ready", help="owner: merge a staged update without waiting for its workstream")
    d.add_argument("id", type=int)
    d.set_defaults(fn=_cmd_docs_ready)

    s = sub.add_parser("research-first", help="read-only research now, then the editing step with its findings")
    s.add_argument("objective")
    s.add_argument("--agent", "-a", default="claude")
    s.add_argument("--workspace", "-w", default="force_dev")
    s.add_argument("--profile", "-p", help="editing profile (default: the workspace's only one)")
    s.add_argument("--continue", dest="continue_task", type=int,
                   help="make the edit the next instruction of this task's workstream")
    s.add_argument("--model")
    s.add_argument("--effort")
    s.add_argument('--research-budget')
    s.add_argument('--budget', dest='edit_budget')
    s.set_defaults(fn=_cmd_research_first)


def _task_arg(conn, a):
    tid = a.task or os.environ.get("ECHO_TASK_ID")
    if not tid:
        raise SystemExit("needs --task (agents get $ECHO_TASK_ID)")
    t = db.get(conn, int(tid))
    if not t:
        raise SystemExit(f"no task #{tid}")
    return t


def _cmd_unclaim(cfg, conn, a) -> None:
    for p in unclaim(cfg, conn, _task_arg(conn, a), a.paths):
        print(f"released {p}")


def _cmd_handoff(cfg, conn, a) -> None:
    r = handoff(cfg, conn, a.from_task, a.paths, a.to)
    print(f"handed {len(r['paths'])} claim(s) of task #{r['from']} to "
          + (f"task #{r['to']}" if r["to"] else "the pool"))


def _cmd_docs_list(cfg, conn, a) -> None:
    rows = updates(conn, include_closed=a.all)
    if not rows:
        print("no doc updates")
    for u in rows:
        print(f"#{u['id']:<4} {u['status']:<10} task #{u['root_task']:<5} {u['mode']:<6} "
              f"{Path(u['doc']).name}  {u['detail'] or ''}")


def _cmd_docs_show(cfg, conn, a) -> None:
    u = _get_update(conn, a.id)
    print(f"doc update #{u['id']}: {u['status']} ({u['mode']}) by task #{u['task_id']} "
          f"(workstream #{u['root_task']})\n{u['doc']}\n{u['detail'] or ''}")
    if u["draft"]:
        print(f"draft: {u['draft']}")
    for w in conn.execute("SELECT * FROM doc_writes WHERE update_id=? ORDER BY id", (u["id"],)):
        print(f"write #{w['id']}: {w['state']}" + (f", previous file kept at {w['backup']}" if w["backup"] else "")
              + (f" ({w['detail']})" if w["detail"] else ""))
    if a.before:   # the update's own snapshot, or else the one its latest write recorded
        last = conn.execute("SELECT before FROM doc_writes WHERE update_id=? AND before IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1", (u["id"],)).fetchone()
        print(u["before"] if u["before"] is not None else (last["before"] if last else "(no snapshot)"))
    else:
        print(diff(u))


def _cmd_docs_begin(cfg, conn, a) -> None:
    print(begin(cfg, conn, _task_arg(conn, a), a.doc, restart=a.restart))


def _cmd_docs_stage(cfg, conn, a) -> None:
    print(f"staged doc update #{stage(cfg, conn, _task_arg(conn, a), a.doc)}; Echo merges it after "
          "a step of this workstream ends done")


def _cmd_docs_entry(cfg, conn, a) -> None:
    import sys
    text = sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8")
    print(f"staged doc update #{entry(cfg, conn, _task_arg(conn, a), a.doc, text)}; Echo adds it after "
          "a step of this workstream ends done")


def _cmd_docs_drop(cfg, conn, a) -> None:
    tid = a.task or os.environ.get("ECHO_TASK_ID")
    drop(conn, a.id, by_task=int(tid) if tid else None)
    print(f"dropped doc update #{a.id} (content kept: echoctl docs show {a.id})")


def _cmd_docs_ready(cfg, conn, a) -> None:
    mark_ready(conn, a.id)
    print(f"doc update #{a.id} will be merged by the daemon")


def default_profile(cfg: Config, workspace: str) -> str:
    allowed = cfg.workspace(workspace).get("allowed_profiles", [])
    if len(allowed) != 1:
        raise ValueError(f"name the editing profile for '{workspace}' ({', '.join(allowed)})")
    return allowed[0]


def _cmd_research_first(cfg, conn, a) -> None:
    profile = a.profile or default_profile(cfg, a.workspace)
    timeout = cfg.daemon.get("default_timeout_seconds", 1800)
    research = cfg.limits(research_pair(cfg, a.workspace)[1])
    edit = cfg.limits(profile)
    rid, eid = research_first(
        cfg, conn, objective=a.objective, agent=a.agent, workspace=a.workspace, profile=profile, source="cli",
        research_limits={"timeout_seconds": research.get("timeout_seconds", timeout),
                         "max_turns": research.get("max_turns")},
        edit_limits={"timeout_seconds": edit.get("timeout_seconds", timeout), "max_turns": edit.get("max_turns")},
        model=a.model, effort=a.effort, max_attempts=cfg.daemon.get("default_max_attempts", 2),
        continue_task=a.continue_task, research_budget=a.research_budget, edit_budget=a.edit_budget)
    print(f"queued research #{rid} (read-only, starts now) and editing step #{eid} (after it)")
