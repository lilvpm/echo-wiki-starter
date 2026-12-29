"""Voice authorization of sensitive actions: a specific request, then a clear yes.

Three things the owner can do at the Mac are too consequential for one voice tool
call to count as their decision: approving an agent's request in a
[approvals].voice_confirm_categories category (Echo's own code and security),
authorizing the merge of a reviewed pull request that changes more than the wiki,
and restarting or updating the daemon. For these the voice tool first returns a
*request*: the exact action, taken from Echo's own records, and a one-time
confirmation code. The assistant reads the action to the owner and, only after an
unambiguous yes in the owner's own words, calls confirm_echo_authorization with the
code and those words. No fixed phrase and no password.

What the server enforces (what counts as a clear yes is the assistant's judgment,
stated in the tool text):
  - authentication is the connector token, as for every voice call;
  - a code is random, stored hashed, expires (confirm_seconds) and is spent by the
    first confirm that names it, whatever the outcome: a replayed call finds nothing;
  - it is bound to a fingerprint of the action as it was read out (the approval
    request; the pull request's reviewed commit, base and review; the commits a
    restart would bring in). The caller compares it again at confirm time, so a
    material change means a new request;
  - a confirm sooner than confirm_min_seconds after the request is refused: nobody
    was asked in that time, and earlier general intent isn't approval;
  - the owner's words are required and kept with the decision (Echo note, Mac
    notification), so a wrong "yes" is visible afterwards;
  - a new request for the same action replaces the previous one, and requests per
    action are limited (confirm_requests in confirm_window_seconds).

A stolen connector token can still do all of this, as it can already start agents
with the owner's access; the token is the credential (see daemon/README.md)."""

from __future__ import annotations

import hashlib
import json
import secrets
import time

from . import db
from .config import Config

DEFAULTS = {"confirm_seconds": 300, "confirm_min_seconds": 4,
            "confirm_requests": 5, "confirm_window_seconds": 600}
NEXT = ("Read 'read_to_owner' to the owner and ask whether they approve exactly that. Only if they "
        "clearly say yes to it, in their own words, call confirm_echo_authorization with this "
        "confirmation and what they said. Silence, an unclear or unrelated answer, or something "
        "they said earlier is not approval: then do nothing, and it expires.")


def conf(cfg: Config, key: str):
    return cfg.raw.get("mcp", {}).get("voice", {}).get(key, DEFAULTS[key])


def fingerprint(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def _hash(code) -> str:
    return hashlib.sha256(str(code or "").strip().encode()).hexdigest()


def request(cfg: Config, conn, kind: str, target: str, fp: str, payload: dict, readback: str) -> dict:
    """Record a request for the owner's confirmation and return what the assistant needs:
    the text to read out and the one-time code."""
    now, window = time.time(), conf(cfg, "confirm_window_seconds")
    code = secrets.token_urlsafe(9)
    conn.execute("BEGIN IMMEDIATE")
    try:
        recent = conn.execute("SELECT COUNT(*) FROM voice_confirmations WHERE target=? AND created_at > ?",
                              (target, now - window)).fetchone()[0]
        if recent >= conf(cfg, "confirm_requests"):
            raise ValueError(f"{recent} confirmation requests for this in the last {window // 60} minutes; "
                             "wait a few minutes, or authorize it at the Mac")
        conn.execute("UPDATE voice_confirmations SET status='superseded', decided_at=? "
                     "WHERE target=? AND status='pending'", (now, target))
        conn.execute("INSERT INTO voice_confirmations(kind, target, fingerprint, payload, readback, "
                     "code_hash, status, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (kind, target, fp, json.dumps(payload), readback, _hash(code), "pending",
                      now, now + conf(cfg, "confirm_seconds")))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"confirmation_required": True, "confirmation": code, "read_to_owner": readback,
            "expires_in_seconds": conf(cfg, "confirm_seconds"), "next": NEXT}


def redeem(cfg: Config, conn, code, owner_words) -> dict:
    """Spend a confirmation code and return its request (payload decoded). A code works at
    most once, whatever the outcome: a refused confirm needs a new request."""
    words = " ".join(str(owner_words or "").split())[:500]
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM voice_confirmations WHERE code_hash=? AND status='pending'",
                           (_hash(code),)).fetchone()
        problem = None
        if not row:
            problem = "that confirmation is unknown, already used, or replaced by a newer request"
        else:
            waited = now - row["created_at"]
            if now >= row["expires_at"]:
                status, problem = "expired", "that confirmation expired"
            elif waited < conf(cfg, "confirm_min_seconds"):
                status = "refused"
                problem = (f"the confirmation came {waited:.0f} seconds after the request, too soon for "
                           "the owner to have heard it and answered")
            elif not words:
                status, problem = "refused", "the owner's words are missing"
            else:
                status = "used"
            conn.execute("UPDATE voice_confirmations SET status=?, owner_words=?, detail=?, decided_at=? "
                         "WHERE id=?", (status, words or None, problem, now, row["id"]))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if problem:
        raise ValueError(f"{problem}; nothing was authorized. Ask for it again, read it to the owner "
                         "and wait for their answer")
    return dict(row, status="used", owner_words=words, payload=json.loads(row["payload"]))


def refuse(conn, request_row: dict, why: str) -> None:
    """The action changed between the request and the confirmation: record it and stop."""
    conn.execute("UPDATE voice_confirmations SET status='refused', detail=? WHERE id=?",
                 (why[:1000], request_row["id"]))
    raise ValueError(f"{why}; nothing was authorized. Ask for it again and read the new request to the owner")


def record(cfg: Config, conn, request_row: dict, what: str) -> None:
    """Keep what was authorized and the words taken as the owner's yes where the owner sees
    them: an Echo note and a Mac notification."""
    conn.execute("UPDATE voice_confirmations SET detail=? WHERE id=?", (what[:1000], request_row["id"]))
    db.add_note(conn, f"Authorized by voice: {what} The owner's words: \"{request_row['owner_words'][:200]}\"",
                source="echo")
    from .runner import notify  # late import: runner imports the modules this one serves
    notify(cfg, "Echo: authorized by voice", what)
