"""Owner approvals for agents that otherwise work with full access.

Profiles with `approvals = true` (Force game work) give Claude and Codex the
same reach as the owner's interactive sessions. A few categories of action
(see [approvals.categories] in echo.toml) still need the owner's OK first:
Unity VC check-ins, servers, publishing, live player data, remote hosts,
destructive changes, spending, messages, and Echo's own code and security.

How a category is held back until approved, per step:
  - instructions in the prompt (every category);
  - Claude deny rules (`claude_deny`, plus Edit/Write denies for `paths`);
  - a command wrapper on the agent's PATH (`programs`, except `open` commands);
  - a before/after check of `watch` paths: a change nobody approved turns the
    step into needs_decision and notifies the owner.
None of this is a hard wall: an agent with a full shell could step around it
on purpose. It is the same trust as the owner's own sessions, plus a tripwire.

An approval is requested with report status "needs_approval", granted by the
owner (echoctl approve, the voice tool, or the Mac dialog), and unlocks its
category for exactly one resumed step of the same agent session. By voice, the
categories in voice_confirm_categories also need a one-time confirmation of that
exact request (voice_auth.py)."""

from __future__ import annotations

import fnmatch
import functools
import hashlib
import secrets
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import db
from .config import Config, expand

log = logging.getLogger("echo-approvals")
GUARD_SCRIPT = Path(__file__).resolve().parent.parent / "guard" / "echo-guard"


# ------------------------------------------------------------------ policy
def categories(cfg: Config) -> dict[str, dict]:
    return cfg.raw.get("approvals", {}).get("categories", {})


def gated(cfg: Config, profile: str) -> bool:
    return bool(cfg.profile(profile).get("approvals"))


def _paths(cat: dict, key: str) -> list[str]:
    return [str(expand(p)) for p in cat.get(key, [])]


def claude_denies(cfg: Config, unlocked=()) -> list[str]:
    """Deny rules for every category that is not unlocked for this step."""
    rules = []
    for name, cat in categories(cfg).items():
        if name in unlocked:
            continue
        for r in cat.get("claude_deny", []):
            rules.append(r)
            if r.startswith("Bash(") and not r.startswith("Bash(*"):
                rules.append("Bash(*/" + r[5:])          # the same program called by full path
        for p in _paths(cat, "paths"):
            rules += [f"Edit(/{p})", f"Write(/{p})"]       # "//abs" = absolute path in Claude rules
    return rules


def guard_policy(cfg: Config, unlocked=()) -> dict:
    """What the command wrapper enforces (passed in ECHO_GUARD_POLICY)."""
    gates = [{"category": n, "programs": c.get("programs", []), "open": c.get("open", [])}
             for n, c in categories(cfg).items() if c.get("programs")]
    return {"gates": gates, "unlocked": sorted(unlocked)}


ZSH_FILES = ("zshenv", "zprofile", "zshrc", "zlogin")


def zdotdir(cfg: Config) -> Path:
    """zsh startup files that load the owner's own, then put the wrapper back first.
    Login shells (zsh -lc, what Codex and many scripts use) run macOS path_helper,
    which would otherwise move the wrapper behind /bin and /usr/bin."""
    d = cfg.state_dir / "guard" / "zdot"
    d.mkdir(parents=True, exist_ok=True)
    for f in ZSH_FILES:
        text = (f"# Echo approvals: load the owner's ~/.{f}, then keep the wrapper first on PATH.\n"
                f'[ -f "$HOME/.{f}" ] && source "$HOME/.{f}"\n'
                '[ -n "$ECHO_GUARD_BIN" ] && path=("$ECHO_GUARD_BIN" ${path:#$ECHO_GUARD_BIN})\n')
        target = d / f".{f}"
        if not target.exists() or target.read_text() != text:
            target.write_text(text)
    return d


def guard_bin(cfg: Config) -> Path:
    """A folder of links to the wrapper, one per gated program, put first on PATH."""
    d = cfg.state_dir / "guard" / "bin"
    d.mkdir(parents=True, exist_ok=True)
    wanted = {p for c in categories(cfg).values() for p in c.get("programs", [])}
    for f in d.iterdir():
        if f.name not in wanted:
            f.unlink()
    for prog in wanted:
        link = d / prog
        if not (link.is_symlink() and os.readlink(link) == str(GUARD_SCRIPT)):
            link.unlink(missing_ok=True)
            link.symlink_to(GUARD_SCRIPT)
    return d


@functools.lru_cache(maxsize=1)
def login_path() -> str:
    """The owner's login-shell PATH (Homebrew, Unity, Blender, ...): parity with an
    interactive session, where launchd's minimal PATH would otherwise apply."""
    try:
        out = subprocess.run([os.environ.get("SHELL", "/bin/zsh"), "-lc", 'printf %s "$PATH"'],
                             capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def agent_path(cfg: Config) -> str:
    """Wrapper first, then Echo's extra_path, the login PATH and the daemon's own (deduplicated)."""
    parts = [str(guard_bin(cfg)), *cfg.child_env()["PATH"].split(os.pathsep), *login_path().split(os.pathsep)]
    seen, out = set(), []
    for d in parts:
        if d and d not in seen:
            seen.add(d)
            out.append(d)
    return os.pathsep.join(out)


def agent_env(cfg: Config, task, unlocked=(), log_path: Path | None = None) -> dict:
    """Environment for a gated step: wrapper first on PATH, its policy, and a log."""
    env = cfg.child_env()
    env["PATH"] = agent_path(cfg)
    env["ECHO_GUARD_BIN"] = str(guard_bin(cfg))
    env["ZDOTDIR"] = str(zdotdir(cfg))  # bash login shells are not covered (see README)
    env["ECHO_GUARD_POLICY"] = json.dumps(guard_policy(cfg, unlocked))
    if log_path:
        env["ECHO_GUARD_LOG"] = str(log_path)
    return env


# ----------------------------------------------------------------- tripwire
def _iter_watch(pattern: str):
    if pattern.endswith("/**"):
        root = Path(pattern[:-3])
        if root.is_dir():
            for dirpath, _, files in os.walk(root):
                for f in files:
                    yield Path(dirpath) / f
    elif any(ch in pattern for ch in "*?["):
        root = Path(pattern).parent
        if root.is_dir():
            yield from (p for p in root.iterdir() if fnmatch.fnmatch(str(p), pattern))
    else:
        p = Path(pattern)
        if p.exists():
            yield p


def snapshot(cfg: Config, only=None) -> dict[str, dict[str, list]]:
    """category -> {path: [size, mtime_ns]} for every watched file (stat only, no reads).
    `only`: just these categories."""
    snap = {}
    for name, cat in categories(cfg).items():
        if only is not None and name not in only:
            continue
        exclude = _paths(cat, "watch_exclude")
        files = {}
        for pattern in _paths(cat, "watch"):
            for p in _iter_watch(pattern):
                s = str(p)
                if any(fnmatch.fnmatch(s, x) for x in exclude):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                files[s] = [st.st_size, st.st_mtime_ns]
        if files or cat.get("watch"):
            snap[name] = files
    return snap


def changes(cfg: Config, before: dict, after: dict, unlocked=()) -> dict[str, list[str]]:
    """Watched changes in categories that were not unlocked: category -> descriptions."""
    out = {}
    for name, cat in categories(cfg).items():
        if name in unlocked or name not in before:
            continue
        old, new = before.get(name, {}), after.get(name, {})
        deletions_only = cat.get("watch_mode") == "deletions"
        found = [f"deleted {p}" for p in old if p not in new]
        if not deletions_only:
            found += [f"added {p}" for p in new if p not in old]
            found += [f"changed {p}" for p in new if p in old and new[p] != old[p]]
        if found:
            out[name] = sorted(found)
    return out


def _stat(m) -> bool:
    return (isinstance(m, list) and len(m) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in m))


def write_watch(cfg, log_path, unlocked):
    """Return a digest of the exact bytes prepared before spawning, never of a later read."""
    raw = json.dumps(dict(launch=secrets.token_hex(16), unlocked=unlocked,
                          files=snapshot(cfg))).encode()
    Path(log_path).with_suffix('.watch.json').write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _verified_watch(conn, task):
    """Extensions can share attempt numbers. Require this launch and its entire inventory.
    An interrupted rebaseline (new file without a matching event) fails closed too."""
    row = conn.execute("SELECT detail FROM events WHERE task_id=? "
                       "AND kind IN ('started','watch_rebaselined') ORDER BY id DESC LIMIT 1",
                       (task['id'],)).fetchone()
    try:
        record = json.loads(row[0]) if row else {}
        if (not task['started_at'] or record.get('started_at') != task['started_at']
                or record.get('log_path') != task['log_path']):
            return None
        raw = Path(task['log_path']).with_suffix('.watch.json').read_bytes()
        if hashlib.sha256(raw).hexdigest() != record.get('watch_sha256'):
            return None
        before = json.loads(raw)
        files, unlocked = before['files'], before['unlocked']
    except (OSError, ValueError, AttributeError, TypeError, KeyError, IndexError):
        return None
    if (not isinstance(files, dict) or not all(isinstance(v, dict) for v in files.values())
            or not all(_stat(m) for v in files.values() for m in v.values())
            or not isinstance(unlocked, list) or not all(isinstance(u, str) for u in unlocked)
            or record.get('unlocked') != unlocked):
        return None
    return before


def watched_changes(cfg, task, conn):
    """Both immediate and deferred finalization hold the step if evidence is unavailable."""
    before = _verified_watch(conn, task)
    if before is None:
        return None
    files, unlocked = before['files'], before['unlocked']
    now = snapshot(cfg)
    if set(now) - set(files):
        return None
    return changes(cfg, files, now, unlocked)


def flag_changes(conn, task, found):
    flags = []
    for cat, items in found.items():
        db.event(conn, task['id'], 'unapproved_change', {'category': cat, 'files': items[:50]})
        flags.append(f"'{cat}' files changed during this step without approval (by this "
                     f"task or someone else): " + ", ".join(items[:5])
                     + (f" and {len(items) - 5} more" if len(items) > 5 else ""))
    return flags


def watching(cfg: Config, root) -> list[str]:
    """The categories whose tripwire watches something under `root`."""
    prefix = os.path.realpath(root).rstrip("/") + "/"
    return [name for name, cat in categories(cfg).items()
            if any((os.path.realpath(p.removesuffix("/**")) + "/").startswith(prefix)
                   for p in _paths(cat, "watch"))]


def rebaseline(cfg: Config, conn, before: dict, after: dict, paths) -> list[int]:
    """Echo itself changed watched files on the owner's authority (activation.py updates its
    own checkout): move that change into the before-state of every running gated step, so
    their tripwire doesn't blame them for it. `before` and `after` are snapshots taken
    immediately around the change, `paths` the files Echo changed. Nothing else is moved,
    and of those only a file whose recorded state still equalled `before`: anything changed
    earlier in the step, or beside the update, by the agent or anyone else, stays flagged.
    Returns the tasks whose before-state was updated."""
    mine = {os.path.realpath(p) for p in paths}
    moved = {cat: [p for p in sorted(set(old) | set(after.get(cat, {})))
                   if old.get(p) != after.get(cat, {}).get(p) and os.path.realpath(p) in mine]
             for cat, old in before.items()}
    if not any(moved.values()):
        return []
    from .operations import pending_success
    updated = []
    # A success deferred for process cleanup still compares its watch file when the
    # processes exit (operations), so it is moved like a running step's.
    for t in conn.execute("SELECT * FROM tasks WHERE (status IN ('running','cancel_requested') "
                          "OR status='blocked') AND log_path IS NOT NULL").fetchall():
        if t["status"] == "blocked" and not pending_success(t):
            continue
        if not cfg.raw.get("profiles", {}).get(t["profile"], {}).get("approvals"):
            continue
        path = Path(t["log_path"]).with_suffix(".watch.json")
        state = _verified_watch(conn, t)
        if state is None:
            continue  # Never bless incomplete or substituted evidence during an update.
        files = state["files"]
        count = 0
        for cat, changed in moved.items():
            recorded = files.get(cat)
            if recorded is None:
                continue
            for p in changed:
                if recorded.get(p) != before[cat].get(p):
                    continue
                if p in after.get(cat, {}):
                    recorded[p] = after[cat][p]
                else:
                    recorded.pop(p, None)
                count += 1
        if count:
            tmp = path.with_name(path.name + ".tmp")
            raw = json.dumps(state).encode()
            tmp.write_bytes(raw)
            os.replace(tmp, path)
            db.event(conn, t["id"], "watch_rebaselined", {
                "files": count, "why": "authorized Echo update", "started_at": t["started_at"],
                "log_path": t["log_path"], "unlocked": state["unlocked"],
                "watch_sha256": hashlib.sha256(raw).hexdigest()})
            updated.append(t["id"])
    return updated


# ---------------------------------------------------------------- approvals
VOICE_DENIED = "only the owner at the Mac can approve this category (echoctl approve or the Mac dialog)"


def request(cfg: Config, conn, task, report: dict) -> int | None:
    """Record a needs_approval report. Returns the approval id, or None if the
    request is unusable (the task is then treated as needs_decision)."""
    req = report.get("approval") or {}
    cat = req.get("category") if isinstance(req, dict) else None
    if cat not in categories(cfg) or not req.get("action"):
        return None
    if 'parallel_paths' in req:
        from . import scheduling
        try:
            paths = scheduling.validate_paths(cfg, task, req['parallel_paths'])
            writes = scheduling.validate_paths(cfg, task, req.get('paths'), allow_empty=True)
            if any(not any(w == p or w.startswith(p + '/') for p in paths) for w in writes):
                return None
        except (ValueError, OSError):
            return None
        req = dict(req, parallel_paths=paths, paths=writes)
    now = time.time()
    aid = conn.execute(
        "INSERT INTO approvals(task_id, category, action, detail, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (task["id"], cat, str(req["action"])[:2000], json.dumps(bounded(req)), "pending", now, now)).lastrowid
    db.event(conn, task["id"], "approval_requested", {"approval": aid, "category": cat})
    return aid


def bounded(req: dict) -> dict:
    """The request's fields, each cut to size, so the stored JSON is always valid and small."""
    def items(v, n=40, width=300):
        v = v if isinstance(v, list) else [v]
        out = [str(x)[:width] for x in v[:n]]
        return out + ([f"... and {len(v) - n} more"] if len(v) > n else [])
    out = {"category": str(req.get("category"))[:60], "action": str(req.get("action"))[:2000]}
    for key in ("commands", "paths"):
        if req.get(key):
            out[key] = items(req[key])
    if 'parallel_paths' in req:
        out['parallel_paths'] = req['parallel_paths']  # validated complete; never truncate resources
        out['paths'] = req['paths']
    if "reversible" in req:
        out["reversible"] = bool(req["reversible"])
    if req.get("rollback"):
        out["rollback"] = str(req["rollback"])[:1000]
    return out


def detail(a) -> dict:
    """A request's stored detail; {} if an older row isn't valid JSON."""
    try:
        d = json.loads(a["detail"] or "{}")
        return d if isinstance(d, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def get(conn, aid: int):
    return conn.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()


def pending(conn):
    return conn.execute("SELECT * FROM approvals WHERE status='pending' ORDER BY id").fetchall()


VOICE_UNCONFIRMED = ("this category needs the owner's confirmation of this exact request first "
                     "(approve_echo_action returns it; then confirm_echo_authorization)")


def needs_confirmation(cfg: Config, category: str) -> bool:
    """Approving this category by voice takes a one-time confirmation (voice_auth.py)."""
    return category in cfg.raw.get("approvals", {}).get("voice_confirm_categories", [])


def decide(cfg: Config, conn, aid: int, approve: bool, *, source: str, category: str | None = None,
           reason: str = "", confirmed: bool = False) -> int | None:
    """Approve or deny a pending request. Approving queues the one step that may use it
    (resuming the same agent session) and returns that task id. `confirmed`: a voice
    confirmation of this request was just spent (only mcp_server passes it)."""
    a = get(conn, aid)
    if not a:
        raise ValueError(f"no approval request #{aid}")
    if a["status"] != "pending":
        raise ValueError(f"approval #{aid} is already {a['status']}")
    if os.environ.get("ECHO_TASK_ID") and source.startswith("cli"):
        db.event(conn, a["task_id"], "self_approval_refused", {"approval": aid,
                                                               "from_task": os.environ["ECHO_TASK_ID"]})
        db.refuse_from_agent("approving or denying")
    if category is not None and category != a["category"]:
        raise ValueError(f"approval #{aid} is for '{a['category']}', not '{category}'; "
                         "read the request back and try again")
    voice_ok = cfg.raw.get("approvals", {}).get("voice_categories", [])
    if approve and source == "voice" and a["category"] not in voice_ok:
        raise ValueError(VOICE_DENIED)
    if approve and source == "voice" and needs_confirmation(cfg, a["category"]) and not confirmed:
        raise ValueError(VOICE_UNCONFIRMED)
    # One write transaction: only one decision can win, and the daemon never sees the
    # approved step before it is bound to its approval.
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = time.time()
        claimed = conn.execute("UPDATE approvals SET status=?, decided_by=?, reason=?, updated_at=? "
                               "WHERE id=? AND status='pending'",
                               ("approved" if approve else "denied", source, reason[:500], now, aid)).rowcount
        if not claimed:
            raise ValueError(f"approval #{aid} was decided meanwhile")
        task = db.get(conn, a["task_id"])
        tid = None
        if approve:
            latest = db.latest_in_chain(conn, task["id"])
            follow_on = ("then stop; this step is only the approved path-only action" if
                         detail(a).get('parallel_paths') else "then continue the original work")
            objective = (f"The owner APPROVED request #{aid} (category: {a['category']}): {a['action']}\n\n"
                         f"For this step only, '{a['category']}' is unlocked. Do exactly that action now, "
                         f"check it worked, {follow_on}. Anything beyond what you "
                         "asked for still needs a new request. The approval ends when this step ends.")
            tid = db.create_followup(conn, latest, "", source=f"approval-{source}", objective=objective,
                                     approval_id=aid)
            conn.execute("UPDATE approvals SET step_task=? WHERE id=?", (tid, aid))
            # Approving is the owner responding to this workstream: any safety stop in it,
            # also one that happened after the request, would otherwise keep the step waiting.
            db.clear_holds(conn, task["id"])
        db.event(conn, task["id"], "approval_granted" if approve else "approval_denied",
                 {"approval": aid, "by": source, "step": tid})
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return tid


def unlocked_for(conn, task) -> list[str]:
    """Categories this step may use: its approval, once, while still unused."""
    if not task["approval_id"]:
        return []
    a = get(conn, task["approval_id"])
    # "used" too: an infra retry of the same step keeps it; any other step can't.
    if not a or a["step_task"] != task["id"] or a["status"] not in ("approved", "in_use", "used"):
        return []
    return [a["category"]]


def mark(conn, task, status: str) -> None:
    if task["approval_id"]:
        conn.execute("UPDATE approvals SET status=?, updated_at=? WHERE id=? AND step_task=?",
                     (status, time.time(), task["approval_id"], task["id"]))


# ------------------------------------------------------------- Mac dialog
def dialog_script(a, task) -> str:
    d = detail(a)
    lines = [f"Echo task #{task['id']} ({task['agent']}) asks to:", a["action"], "",
             f"Category: {a['category']}"]
    for key, label in (("commands", "Commands"), ("paths", "Paths"),
                       ("parallel_paths", "Path-only action; complete resources")):
        if d.get(key):
            lines.append(f"{label}: " + "; ".join(map(str, d[key]))[:400])
    if "reversible" in d:
        lines.append("Reversible: " + ("yes" if d["reversible"] else "NO"))
    if d.get("rollback"):
        lines.append(f"Rollback: {d['rollback']}"[:300])
    text = "\n".join(lines)[:1500]
    return (f"display dialog {json.dumps(text)} with title {json.dumps(f'Echo approval #{a['id']}')} "
            'buttons {"Deny", "Later", "Approve"} default button "Later" cancel button "Later" '
            "with icon caution giving up after {timeout}")


def parse_dialog(stdout: str) -> str | None:
    """'approve' | 'deny' | None (Later, timed out, or dismissed)."""
    if "gave up:true" in stdout:
        return None
    if "button returned:Approve" in stdout:
        return "approve"
    if "button returned:Deny" in stdout:
        return "deny"
    return None


class Dialogs:
    """Optional Approve/Deny dialog on the Mac for each new request ([approvals].mac_dialog)."""

    def __init__(self, cfg: Config, conn):
        self.cfg, self.conn = cfg, conn
        self.conf = cfg.raw.get("approvals", {})
        self.open: dict[int, subprocess.Popen] = {}

    def show(self, aid: int) -> None:
        if not self.conf.get("mac_dialog"):
            return
        a, timeout = get(self.conn, aid), int(self.conf.get("dialog_timeout_seconds", 900))
        script = dialog_script(a, db.get(self.conn, a["task_id"])).replace("{timeout}", str(timeout))
        try:
            proc = subprocess.Popen(["osascript", "-e", script], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True)
        except OSError as e:
            log.warning("approval #%s: dialog failed: %s", aid, e)
            return
        self.open[aid] = proc
        self.conn.execute("UPDATE approvals SET dialog_pid=? WHERE id=?", (proc.pid, aid))

    def recover(self) -> None:
        """At daemon start: close dialogs a previous daemon left open (nobody would hear
        their buttons any more) and show the still-pending requests again."""
        for a in pending(self.conn):
            pid = a["dialog_pid"]
            if pid:
                try:
                    out = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=2)
                    if "osascript" in out.stdout:
                        os.kill(pid, 15)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self.show(a["id"])

    def close_all(self) -> None:
        for proc in self.open.values():
            proc.terminate()
        self.open.clear()

    def poll(self) -> None:
        for aid, proc in list(self.open.items()):
            a = get(self.conn, aid)
            if a["status"] != "pending":      # decided elsewhere: close the dialog
                proc.terminate()
                del self.open[aid]
                continue
            if proc.poll() is None:
                continue
            del self.open[aid]
            choice = parse_dialog(proc.stdout.read() if proc.stdout else "")
            if choice:
                try:
                    decide(self.cfg, self.conn, aid, choice == "approve", source="mac-dialog")
                    log.info("approval #%s: %s from the Mac dialog", aid, choice)
                except ValueError as e:
                    log.warning("approval #%s: %s", aid, e)


# ------------------------------------------------------------------- claims
def _norm(path: str, root: Path) -> str:
    p = path.strip().rstrip("*").rstrip("/")
    full = Path(p) if p.startswith("/") else root / p
    return str(full.resolve(strict=False))


def _overlap(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def active_claims(conn, workspace: str, exclude_root: int | None = None):
    """Claims not yet released. A workstream's claims are released when it ends (see
    release_if_finished); one that resumes later has to claim again."""
    return [c for c in conn.execute("SELECT * FROM claims WHERE workspace=? AND released_at IS NULL "
                                    "ORDER BY id", (workspace,)).fetchall()
            if c["root_task"] != exclude_root]


UNRESOLVED_INTEGRATIONS = ('prepared', 'applying', 'needs_reconciliation')


def retained_claim_paths(conn, tree):
    """Why a stopped workstream keeps claims: (reason, exact paths or None = all), or None.

    Claims protect unfinished work, not finished history (audit #481, Dec 10, 2026):
    a safety hold (security or unverified cleanup) or a pending owner approval keeps
    every claim; an unresolved asset integration keeps exactly its files. Elapsed time
    never releases anything, and a resumed step must claim again before editing.
    """
    held = [t['id'] for t in tree if t['hold']]
    if held:
        return f"safety hold on #{held[0]}", None
    ids = [t['id'] for t in tree]
    marks = ','.join('?' * len(ids))
    pending = conn.execute(f"SELECT id FROM approvals WHERE status IN ('pending','approved','in_use') "
                           f"AND task_id IN ({marks})", ids).fetchone()
    if pending:
        return f"owner approval #{pending['id']} unresolved", None
    deferred = conn.execute(f"SELECT e.task_id FROM events e WHERE e.kind='auto_continue_deferred' AND e.task_id IN ({marks}) "
                            "AND NOT EXISTS (SELECT 1 FROM events x WHERE x.task_id=e.task_id AND x.id>e.id "
                            "AND x.kind='auto_continue_resumed')", ids).fetchone()
    if deferred:
        return f"#{deferred['task_id']} continues once cleanup is verified", None
    root = tree[0]['id']
    paths = []
    integrated = {}     # path -> the latest batch of this workstream that did reach the project
    for row in conn.execute(f"SELECT id, state, manifest FROM asset_integrations WHERE root_task=? AND state IN "
                            f"('done',{','.join('?' * len(UNRESOLVED_INTEGRATIONS))}) ORDER BY id DESC",
                            (root, *UNRESOLVED_INTEGRATIONS)):
        try:
            entries = [entry['path'] for entry in json.loads(row['manifest']) if isinstance(entry, dict)]
        except (ValueError, TypeError):
            if row['state'] == 'done':
                continue      # it can settle nothing, and needs no protection itself
            return 'unreadable asset integration record', None
        if row['state'] == 'done':
            for path in entries:
                integrated.setdefault(path, row['id'])
        elif row['state'] == 'prepared':
            # A prepared batch changed nothing yet. Once a later batch of the same workstream
            # delivered the file, the earlier preparation is history, not unfinished work.
            paths += [path for path in entries if path not in integrated]
        else:                 # applying / needs_reconciliation: the file itself may be half-written
            paths += entries
    return ('unresolved asset integration', paths) if paths else None


def _covers_relative(claim: str, rel: str) -> bool:
    """Does an absolute claim overlap a workspace-relative manifest path (either containing the other)?"""
    parts = [x for x in rel.split('/') if x]
    if any(claim.endswith('/' + '/'.join(parts[:i])) for i in range(1, len(parts) + 1)):
        return True     # the claim is the file or one of its folders
    return ('/' + '/'.join(parts) + '/') in claim   # the claim lies inside a manifest folder


def release_if_finished(conn, task, *, by='workstream stopped') -> list[str]:
    """Release a stopped workstream's claims, keeping only what unfinished work needs.

    Nothing is released while any step is queued or running. Returns released paths.
    """
    conn.execute("BEGIN IMMEDIATE")  # no follow-up can be queued between the check and the release
    try:
        tree = db.workstream(conn, task["id"])
        released = []
        if all(t["status"] in db.TERMINAL for t in tree):
            root = tree[0]["id"]
            active = conn.execute("SELECT * FROM claims WHERE root_task=? AND released_at IS NULL",
                                  (root,)).fetchall()
            keep = retained_claim_paths(conn, tree) if active else None
            if keep and keep[1] is None:
                active = []
            elif keep:
                active = [c for c in active if not any(_covers_relative(c['path'], p) for p in keep[1])]
            now = time.time()
            for c in active:
                conn.execute("UPDATE claims SET released_at=? WHERE id=?", (now, c['id']))
                released.append(c['path'])
            if released:
                db.event(conn, tree[-1]['id'], 'claims_released',
                         {'by': by, 'root': root, 'paths': sorted(set(released))[:200],
                          'kept_because': keep[0] if keep else None,
                          'statuses': sorted({t['status'] for t in tree})})
        conn.execute("COMMIT")
        return released
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def reconcile_claims(conn) -> dict:
    """Re-evaluate every workstream holding claims (daemon monitor cadence)."""
    out = {}
    for row in conn.execute("SELECT DISTINCT root_task FROM claims WHERE released_at IS NULL").fetchall():
        root = db.get(conn, row['root_task'])
        if root:
            released = release_if_finished(conn, root, by='claim reconciliation')
            if released:
                out[row['root_task']] = released
    return out


def claim(cfg: Config, conn, task, paths: list[str]) -> list[str]:
    root = task
    while root["parent_id"]:
        root = db.get(conn, root["parent_id"])
    base = cfg.workspace(task["workspace"])["path"]
    wanted = [_norm(p, base) for p in paths]
    from . import force_resources
    wanted = force_resources.claim_paths(cfg, conn, task, wanted)
    conn.execute("BEGIN IMMEDIATE")  # check and insert as one: two agents can't both win
    try:
        from .coordination import check_claim  # shared docs are staged, never claimed
        check_claim(cfg, conn, task, wanted, root["id"])
        clashes = [f"{w} (task #{c['root_task']} claimed {c['path']})"
                   for c in conn.execute("SELECT * FROM claims WHERE released_at IS NULL AND root_task != ?",
                                         (root["id"],)).fetchall()
                   for w in wanted if _overlap(w, c["path"])]
        if clashes:
            raise ValueError("already claimed by another Echo task: " + "; ".join(clashes[:5]))
        now = time.time()
        held = {c["path"] for c in conn.execute("SELECT path FROM claims WHERE released_at IS NULL AND "
                                                "root_task=?", (root["id"],))}
        for w in dict.fromkeys(wanted):
            if w in held:
                continue      # this workstream already holds exactly this path
            conn.execute("INSERT INTO claims(root_task, task_id, workspace, path, created_at) "
                         "VALUES (?,?,?,?,?)", (root["id"], task["id"], task["workspace"], w, now))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return wanted


CLAIM_LINES = 12     # claims near this task's own files that are named one by one


def _named_in(text: str, path: str, base: str) -> bool:
    """Does the objective name this file or its folder (file name, stem or relative path)?"""
    relative = path.removeprefix(base.rstrip("/") + "/")
    name = Path(relative).name.casefold()
    stem = name.removesuffix(".meta").split(".")[0]
    return (relative.casefold() in text or
            (len(stem) >= 5 and re.search(r"(?<![\w])" + re.escape(stem) + r"(?![\w])", text) is not None))


def claims_note(conn, task, base: str = "") -> list[str]:
    """Other workstreams' claims, summarised: who holds how much, where, and exactly which
    held files this objective names. The protection is claim() itself, which refuses any
    overlap when the agent claims its paths; this list only helps it plan."""
    root = db.root_of(conn, task)
    held = {}
    for c in active_claims(conn, task["workspace"], exclude_root=root["id"]):
        held.setdefault(c["root_task"], set()).add(c["path"])
    if not held:
        return []
    text, base = task["objective"].casefold(), str(base)
    out, near = [], []
    for owner, paths in sorted(held.items()):
        tree = db.workstream(conn, owner)
        live = any(t["status"] in ("queued", "running", "cancel_requested", "waiting_quota") for t in tree)
        folders = {}
        for path in paths:
            folder = str(Path(path.removeprefix(base.rstrip("/") + "/")).parent)
            folders[folder] = folders.get(folder, 0) + 1
        top = sorted(folders.items(), key=lambda x: (-x[1], x[0]))
        shown = ", ".join(f"{f} ({n})" for f, n in top[:4])
        out.append(f"- task #{owner} ({'active' if live else 'stopped, ' + tree[-1]['status']}): "
                   f"{len(paths)} path{'s' if len(paths) != 1 else ''} in {shown}"
                   + (f" and {len(top) - 4} more folders" if len(top) > 4 else ""))
        near += [f"- task #{owner}: {p}" for p in sorted(paths) if _named_in(text, p, base)]
    if near:
        out += ["Held files your objective seems to name:", *near[:CLAIM_LINES]]
        if len(near) > CLAIM_LINES:
            out.append(f"- and {len(near) - CLAIM_LINES} more")
    out.append("Exact paths: echoctl claims. Claiming is the check: an overlap is refused with the holder's "
               "task number.")
    return out


def prompt_section(cfg: Config, unlocked=(), other_claims=()) -> list[str]:
    """What a gated agent is told about approvals and claims."""
    cats = categories(cfg)
    voice_ok = set(cfg.raw.get("approvals", {}).get("voice_categories", []))
    parts = ["", "## Owner approvals",
             "You have the same access as the owner's own sessions. These categories still need "
             "the owner's explicit OK first, whatever the objective says:"]
    for name, c in cats.items():
        parts.append(f"- {name}: {c.get('summary', '')}"
                     + (" (UNLOCKED for this step)" if name in unlocked else ""))
    parts += [
        "Commands and files in a locked category are refused or flagged; don't work around that. "
        "When you reach one, stop and finish with status \"needs_approval\" and an \"approval\" "
        "object in your report: {\"category\": one of the names above, \"action\": exactly what "
        "you will do, \"commands\": [...], \"paths\": [...], \"reversible\": true|false, "
        "\"rollback\": \"how to undo it\"}. One action per request. The owner approves it and "
        "your session resumes for one step with that category unlocked; you then do it yourself.",
        "For an independent path-only action, you may add parallel_paths: a complete list of all "
        "input and output files/folders inside this workspace. This opts into doing ONLY that "
        "action and verification, then stopping, with no shared builds/staging, VCS, services, "
        "or external mutations (read-only HTTP verification is allowed). All declared writes "
        "in paths must be covered. Echo reserves these resources and may run the action beside "
        "a writer; missing scope, conflicts and tripwire watches keep it serialized.",
        "Approvals can't come from you or another agent: never run echoctl approve/deny.",
        "Categories the owner may approve by voice: " + (", ".join(sorted(voice_ok)) or "none")
        + ("; the rest only at the Mac." if set(cats) - voice_ok else "."),
        "",
        "## Claims (concurrent Echo work)",
        "Another Echo agent may be working in this project at the same time. Before editing, claim "
        "the folders or files you will change: echoctl claim --task $ECHO_TASK_ID <paths...> "
        "(relative to the project). A claim that overlaps another task's is refused; then pick "
        "different work or stop with needs_decision. Claims are released when your workstream "
        "ends; if you are resuming later work, claim again before editing. Give back what you no "
        "longer need early (echoctl unclaim --task $ECHO_TASK_ID <paths...>) so others can start.",
        "Shared docs named in the workspace rules are never claimed: stage your change with "
        "echoctl docs (begin/stage, or entry for a new changelog entry); Echo merges it after "
        "your step ends done. Never edit them directly unless you already hold a claim on them.",
    ]
    parts += (["Currently claimed by other Echo tasks:", *other_claims] if other_claims
              else ["No other Echo task holds claims right now."])
    return parts
