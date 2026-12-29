"""echoctl: the command-line front door. It only reads and writes the task
store; the daemon does all launching. (Named echoctl because `echo` is a shell
built-in.)"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import subprocess
import sys
import textwrap
import time

from . import approvals as approvals_mod
from . import budget, capacity, force_resources
from . import config as config_mod
from . import db, images
from .context import discover_skills, wiki_hits


def _ago(ts) -> str:
    if not ts:
        return "-"
    return dt.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


class _RefusalOutcome(argparse.Action):
    """--expect-refused OUTCOME COMMAND, kept in order with --outcome."""

    def __call__(self, parser, namespace, values, option_string=None):
        items = list(getattr(namespace, self.dest, None) or [])
        items.append({"requirement": values[0], "expect": "refused", "command": values[1]})
        setattr(namespace, self.dest, items)


def cmd_submit(cfg, conn, a) -> None:
    if capacity.enabled(cfg) or force_resources.configured(cfg):
        db.refuse_from_agent("submitting owner tasks; use managed research reservations")
    cfg.validate_task(a.agent, a.workspace, a.profile)
    cfg.validate_model(a.agent, a.model, a.effort)
    limits = cfg.limits(a.profile)
    if a.skill and a.skill not in discover_skills(cfg.workspace(a.workspace)):
        raise SystemExit(f"skill '{a.skill}' not found in workspace '{a.workspace}'")
    objective = a.objective if a.objective != "-" else sys.stdin.read()
    try:
        db.outcome_plan(getattr(a, "outcomes", None))
    except ValueError as e:
        raise SystemExit(str(e))
    # With [budgets]: the budget class sizes the task (--max-turns / --timeout override it,
    # within the hard limits). Without it: the profile's per-run limits, as before.
    sized = budget.resolve(cfg, a.profile, a.budget, a.max_turns, a.timeout)
    if a.budget and not sized:
        raise SystemExit("--budget needs [budgets] in echo.toml")
    for row in images.selected_rows(conn, getattr(a, 'image_ids', None) or []):
        images.verify_original(cfg, row)
    conn.execute('SAVEPOINT cli_submit')
    try:
        task_id = db.create_task(
            conn, objective=objective, agent=a.agent, workspace=a.workspace, profile=a.profile,
            skill=a.skill, depends_on=a.after,
            max_attempts=a.attempts or cfg.daemon.get("default_max_attempts", 2),
            timeout_seconds=sized.get("timeout_seconds") or a.timeout or limits.get("timeout_seconds")
            or cfg.daemon.get("default_timeout_seconds", 1800),
            max_turns=sized.get("max_turns") or a.max_turns or limits.get("max_turns"), source="cli",
            model=a.model, effort=a.effort, budget=sized.get("budget"), total_turns=sized.get("total_turns"),
            outcomes=getattr(a, "outcomes", None), image_ids=getattr(a, "image_ids", None))
        image_receipts = images.task_receipts(cfg, conn, task_id)
        conn.execute('RELEASE cli_submit')
    except BaseException:
        conn.execute('ROLLBACK TO cli_submit')
        conn.execute('RELEASE cli_submit')
        raise
    print(f"queued task #{task_id}" + (f" (budget {sized['budget']}: {sized['max_turns']} turns, up to "
                                       f"{sized['total_turns']} turns / {sized['timeout_seconds'] // 60} min "
                                       "in total)" if sized else ""))
    print(json.dumps({'images': image_receipts}))


def cmd_import_image(cfg, conn, a) -> None:
    db.refuse_from_agent('importing owner-selected images')
    print(json.dumps(images.import_selected(cfg, conn, a.filename, a.label), indent=2))


def cmd_image(cfg, conn, a) -> None:
    row = images.selected_rows(conn, [a.image_id])[0]
    images.verify_original(cfg, row)
    print(json.dumps(dict(images.receipt(row), stored=True), indent=2))


def cmd_list(cfg, conn, a) -> None:
    if a.waiting:
        rows = db.waiting_on_owner(conn)
        if not rows:
            print("nothing is waiting on the owner")
        for t, why in rows[:a.limit]:
            obj = " ".join(t["objective"].split())[:50]
            print(f"#{t['id']:<4} {t['status']:<15} {_ago(t['finished_at'] or t['created_at'])}  {obj}\n"
                  f"      {' '.join(why.split())[:160]}")
        return
    q = "SELECT * FROM tasks" + ("" if a.all else
        " WHERE status NOT IN ('done','cancelled') OR finished_at > strftime('%s','now') - 86400")
    rows = conn.execute(q + " ORDER BY id DESC LIMIT ?", (a.limit,)).fetchall()
    if not rows:
        print("no tasks")
        return
    for t in rows:
        obj = " ".join(t["objective"].split())[:60]
        if t["status"] in db.WAITING_ON_OWNER and not db.attention(conn, t):
            # Still recorded as stopped, but nothing waits on the owner here any more.
            obj = "(closed) " + obj if t["closed_at"] else "(resolved) " + obj
        print(f"#{t['id']:<4} {t['status']:<15} {t['agent']:<7} {t['workspace']:<15} "
              f"{_ago(t['created_at'])}  {obj}")


def cmd_show(cfg, conn, a) -> None:
    t = db.get(conn, a.id)
    if not t:
        raise SystemExit(f"no task #{a.id}")
    print(f"Task #{t['id']}  [{t['status']}]  {t['agent']} in {t['workspace']} ({t['profile']})"
          + (f", skill {t['skill']}" if t["skill"] else ""))
    print(f"created {_ago(t['created_at'])}  started {_ago(t['started_at'])}  "
          f"finished {_ago(t['finished_at'])}  attempts {t['attempts']}/{t['max_attempts']}")
    if t["model"] or t["effort"] or t["model_used"]:
        print(f"model: {t['model'] or 'default'}   effort: {t['effort'] or 'default'}"
              + (f"   ran: {t['model_used']}" if t["model_used"] else ""))
    if t["approval_id"]:
        ap = approvals_mod.get(conn, t["approval_id"])
        print(f"unlocked by approval #{ap['id']} ({ap['category']}, {ap['status']})")
    if t["cli_version"]:
        print(f"cli: {t['cli_version']}   session: {t['session_id'] or '-'}"
              + (f"   branch: {t['branch']}" if t["branch"] else ""))
    b = budget.describe(t)
    if b:
        print(f"budget: {b['budget']}   turns {b['turns_used']}/{b['turns_total'] or '-'}   "
              f"active {b['active_minutes']}/{b['minutes_total']} min   extensions {b['extensions']}"
              + (f"   reported cost ${b['reported_cost_usd']} (observation)" if b.get("reported_cost_usd") else ""))
        run = b.get("last_run", {})
        if run:
            print(f"{'now' if t['status'] == 'running' else 'last run'}: {run.get('phase', 'run')}, "
                  f"turn {run.get('turns', 0)}/{run.get('allowance', '?')}, {run.get('tool_calls', 0)} tool calls "
                  f"({run.get('batched_turns', 0)} batched turns), {run.get('errors', 0)} errors, "
                  f"{run.get('denials', 0)} denials")
            if run.get("last_tool"):
                print(f"  last tool: {run['last_tool']}")
            if run.get("last_text"):
                print(f"  last note: {run['last_text'][-200:]}")
            for s in run.get("signals", []):
                print(f"  signal: {s}")
    if t["status"] in ("queued", "waiting_quota"):
        wait = conn.execute("SELECT ts, detail FROM events WHERE task_id=? AND kind='queue_wait' "
                            "ORDER BY id DESC LIMIT 1", (t["id"],)).fetchone()
        if wait:
            w = json.loads(wait["detail"])
            print(f"waiting since {_ago(wait['ts'])}: {w['kind']}: {w['detail']}")
    print("\nObjective:\n" + textwrap.indent(t["objective"].strip(), "  "))
    if t["result_summary"]:
        print("\nResult:\n" + textwrap.indent(t["result_summary"].strip(), "  "))
    if t["result_text"] and t["result_text"].strip() != (t["result_summary"] or "").strip():
        print("\nAgent's final message:\n" + textwrap.indent(t["result_text"].strip(), "  "))
    if t["result_json"]:
        r = json.loads(t["result_json"])
        for key in ("questions", "changed"):
            if r.get(key):
                print(f"\n{key.capitalize()}:")
                for item in r[key]:
                    print(f"  - {item}")
        if r.get("verification"):
            print("\nVerification:\n" + textwrap.indent(str(r["verification"]), "  "))
    image_receipts = images.task_receipts(cfg, conn, t['id'], inspection=True)
    if image_receipts:
        print("\nImages: " + json.dumps(image_receipts))
    if t["error"]:
        print(f"\nError: {t['error']}")
    if t["hold"]:
        print(f"\nSafety stop (steps queued behind it wait; echoctl release {t['id']}):\n  {t['hold']}")
    from . import steering
    steered = steering.describe(conn, t["id"])
    if steered:
        print("\nSteering:")
        for item in steered:
            where = {"launch": "first prompt", "live": "running session", "followup": "next step"}.get(item["route"], "-")
            print(f"  #{item['id']} {item['sent']} {item['state']} ({where}; addressed to #{item['addressed_to']}, "
                  f"carried by #{item['carried_by']}): {item['text'][:160]}")
    if a.events:
        print("\nEvents:")
        for e in db.events_for(conn, t["id"]):
            print(f"  {_ago(e['ts'])} {e['kind']:<10} {(e['detail'] or '')[:160]}")
    if t["log_path"]:
        print(f"\nLog: {t['log_path']}")


def cmd_steer(cfg, conn, a) -> None:
    """A clarification for work already asked for: into its first prompt, its running session or
    its next step (steering.py). Owner-only; never clears a safety stop."""
    from . import steering
    db.refuse_from_agent("steering another task")
    conn.execute("BEGIN IMMEDIATE")
    try:
        receipt = steering.steer(cfg, conn, a.id, a.text, source="cli-steer")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    print(f"{receipt['state']}: {receipt['note']}")
    if receipt["state"] == "rejected":
        raise SystemExit(1)


def cmd_cancel(cfg, conn, a) -> None:
    db.request_cancel(conn, a.id)
    print(f"cancel requested for #{a.id}")


def cmd_answer(cfg, conn, a) -> None:
    """Reply to a task that stopped for a decision: queues a follow-up that
    resumes the same agent session with the owner's answer."""
    if capacity.enabled(cfg) or force_resources.configured(cfg):
        db.refuse_from_agent("submitting owner follow-ups")
    t = db.get(conn, a.id)
    if not t:
        raise SystemExit(f"no task #{a.id}")
    if any(x["hold"] for x in db.workstream(conn, t["id"])):
        db.refuse_from_agent("answering a workstream under a safety stop")  # the answer clears it
    # Target selection and insertion are one write transaction, serialized with the daemon's
    # automatic continuations: an answer never becomes a sibling of one.
    conn.execute("BEGIN IMMEDIATE")
    try:
        latest = db.reply_target(conn, t["id"])
        task_id = db.create_followup(conn, latest, a.text, source="cli-answer",
                                     image_ids=getattr(a, 'image_ids', None))
        image_receipts = images.task_receipts(cfg, conn, task_id)
        # Only the owner's answer clears a safety stop; an agent's never does, even one
        # recorded between the check above and here.
        cleared = not os.environ.get("ECHO_TASK_ID") and db.clear_holds(conn, t["id"])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if cleared:
        print("safety stop cleared: steps queued behind it will run")
    waits = " after it finishes" if latest["status"] not in db.TERMINAL else ""
    print(f"queued follow-up task #{task_id} (continues #{latest['id']}{waits})")
    print(json.dumps({"images": image_receipts}))


def cmd_approvals(cfg, conn, a) -> None:
    rows = approvals_mod.pending(conn) if not a.all else \
        conn.execute("SELECT * FROM approvals ORDER BY id DESC LIMIT 20").fetchall()
    if not rows:
        print("no approvals waiting" if not a.all else "no approvals yet")
    for r in rows:
        d = approvals_mod.detail(r)
        print(f"#{r['id']:<4} {r['status']:<9} {r['category']:<13} task #{r['task_id']:<5} {_ago(r['created_at'])}")
        print(textwrap.indent(r["action"], "      "))
        for key in ("commands", "paths"):
            if d.get(key):
                print(f"      {key}: " + "; ".join(map(str, d[key]))[:300])
        if "reversible" in d:
            print(f"      reversible: {'yes' if d['reversible'] else 'NO'}"
                  + (f"   rollback: {d['rollback']}" if d.get("rollback") else ""))


def cmd_approve(cfg, conn, a) -> None:
    tid = approvals_mod.decide(cfg, conn, a.id, True, source="cli")
    print(f"approved #{a.id}; step #{tid} resumes the agent with that category unlocked for one step")


def cmd_deny(cfg, conn, a) -> None:
    approvals_mod.decide(cfg, conn, a.id, False, source="cli", reason=a.reason or "")
    print(f"denied #{a.id}" + ("" if a.reason else "; answer the task with echoctl answer to redirect it"))


def cmd_claim(cfg, conn, a) -> None:
    tid = a.task or os.environ.get("ECHO_TASK_ID")
    if not tid:
        raise SystemExit("claim needs --task (agents get $ECHO_TASK_ID)")
    t = db.get(conn, int(tid))
    if not t:
        raise SystemExit(f"no task #{tid}")
    for p in approvals_mod.claim(cfg, conn, t, a.paths):
        print(f"claimed {p}")


def cmd_claims(cfg, conn, a) -> None:
    rows = [c for w in cfg.raw["workspaces"] for c in approvals_mod.active_claims(conn, w)]
    if not rows:
        print("no active claims")
    for c in rows:
        print(f"task #{c['root_task']:<5} {c['workspace']:<15} {c['path']}")


def cmd_staging(cfg, conn, a) -> None:
    from . import staging_inventory
    lines = []
    rows = staging_inventory.report(cfg, conn, measure=a.measure,
                                    out=lines.append if a.json else print)
    if a.json:
        print(json.dumps(rows, indent=1))


def cmd_release(cfg, conn, a) -> None:
    if not db.get(conn, a.id):
        raise SystemExit(f"no task #{a.id}")
    db.refuse_from_agent("releasing a safety stop")
    n = db.clear_holds(conn, a.id)
    print(f"released {n} safety stop(s) in task #{a.id}'s workstream" if n else "nothing was held")


def cmd_close(cfg, conn, a) -> None:
    """Owner: a workstream nobody will pursue (or already settled) stops showing as waiting."""
    db.refuse_from_agent("closing a workstream")
    if not db.get(conn, a.id):
        raise SystemExit(f"no task #{a.id}")
    root = db.root_of(conn, db.get(conn, a.id))["id"]
    conn.execute("BEGIN IMMEDIATE")   # checks, close and doc selection see one state; no follow-up slips in
    try:
        closed, staged, readied = db.close_workstream(conn, a.id, a.reason, ready_docs=a.ready_docs)
        conn.execute("COMMIT")
    except ValueError as e:
        conn.execute("ROLLBACK")
        raise SystemExit(f"not closed: {e}")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    approvals_mod.release_if_finished(conn, db.get(conn, root), by="owner closed")
    print(f"closed workstream #{root}: " + (", ".join(f"#{i}" for i in closed) if closed
                                             else "nothing was waiting"))
    if staged:
        ids = ", ".join(f"#{u}" for u in staged)
        print(f"staged doc updates {ids}: " + ("marked ready; the daemon merges them" if readied else
              "still staged (echoctl docs ready N to merge, docs drop N to withdraw, or close --ready-docs)"))
        if readied:
            held = sorted({r[0] for r in conn.execute(
                "SELECT u.doc FROM doc_updates u JOIN doc_access_blocks b ON b.doc=u.doc "
                f"WHERE u.id IN ({','.join('?' * len(staged))})", staged)})
            if held:
                print("  waiting on a permission block (unchanged; echoctl docs ready N reconciles): "
                      + ", ".join(held))


def cmd_note(cfg, conn, a) -> None:
    step = os.environ.get("ECHO_TASK_ID", "")
    nid = db.add_note(conn, a.text, source=a.source, pinned=a.pin,
                      task_id=int(step) if step.isdigit() and db.get(conn, int(step)) else None)
    print(f"saved note {nid}")


def cmd_notes(cfg, conn, a) -> None:
    """Recent notes by default; search, show, digest, restore and undo for the rest."""
    from . import note_digest, working_notes
    from .knowledge import note_report
    words = a.words[1:]
    command = a.words[0] if a.words else "recent"
    if command in ("restore", "undo", "digest"):
        db.refuse_from_agent("changing the note lifecycle")
    if command == "search":
        if not words:
            raise SystemExit("usage: echoctl notes search WORDS")
        for _, n in working_notes.search(conn, " ".join(words), limit=a.limit):
            print(f"{working_notes.label(n)}: {n['text']}")
    elif command == "show":
        for i in words:
            n = conn.execute("SELECT * FROM note_view WHERE id=?", (int(i.lstrip('#')),)).fetchone()
            print(f"{working_notes.label(dict(n))}: {n['text']}" if n else f"#{i}: no such note")
            for e in conn.execute("SELECT * FROM note_decisions WHERE note_id=? ORDER BY id", (n["id"],) if n else (0,)):
                more = {k: e[k] for k in ("doc", "reason", "revokes") if e[k]}
                print(f"  {_ago(e['ts'])} decision {e['id']} by {e['actor']}: {e['decision']}"
                      + (f" {json.dumps(more, ensure_ascii=False)}" if more else ""))
    elif command == "restore":
        print("live again: " + (", ".join(f"#{i}" for i in note_digest.restore(
            conn, [int(w.lstrip('#')) for w in words])) or "none"))
    elif command == "undo":
        if len(words) != 1:
            raise SystemExit("usage: echoctl notes undo wiki/_meta/note-digests/NAME.json")
        print("returned to their earlier state: "
              + (", ".join(f"#{i}" for i in note_digest.undo(conn, words[0])) or "none"))
    elif command == "digest":
        tid, why = note_digest.queue(cfg, conn, asked=True, source=note_digest.approved(cfg))
        if not tid:
            raise SystemExit(f"not started: {why}")
        print(f"task #{tid} will work through the next batch")
    elif command == "recent":
        r = note_report(cfg, conn, time.time())
        for n in (conn.execute("SELECT * FROM note_view ORDER BY id DESC").fetchall() if a.all
                  else db.recent_notes(conn, limit=a.limit)):
            print(f"{_ago(n['created_at'])}  {working_notes.label(dict(n))}: {n['text']}")
        if not a.all:
            print(f"\n{r['live']} live notes of {r['stored']} stored. Find others: echoctl notes search WORDS, "
                  f"notes show ID, or grep {working_notes.export(cfg, conn)}")
    else:
        raise SystemExit("usage: echoctl notes [search WORDS | show ID... | digest | restore ID... | undo PATH]")


def cmd_context_stats(cfg, conn, a) -> None:
    from . import knowledge
    r = knowledge.report(cfg, conn, days=a.days)
    if a.json:
        print(json.dumps(r, indent=1))
        return
    n = r['notes']
    print(f"notes: {n['live']} live ({n['live_chars']:,} chars) of {n['stored']} stored; last 7 days "
          f"+{n['added_7d']} saved, {n['retired_7d']} retired")
    print(f"  ready for a digest: {n['ready_for_digest']}; next digest: {n['next_digest']}")
    if n['last_digest']:
        d = n['last_digest']
        print(f"  last digest {d['path']} ({_ago(d['at'])}): {len(d['retired'])} retired, {len(d['kept'])} kept, "
              f"{len(d['refused'])} refused" + (f"; INVALID: {d['invalid'][0]}" if 'invalid' in d else ''))
        for refused in d['refused'][:5]:
            print(f"    #{refused['id']}: {refused['why']}")
    if n['standing_rules']:
        print("  standing rules still only in notes (move to context.PRINCIPLES or the workspace's rules): "
              + ", ".join(f"#{i}" for i in n['standing_rules']))
    for ids in n['duplicates']:
        print(f"  identical notes: {', '.join('#' + str(i) for i in ids)}")
    for s in r['sessions']:
        print(f"session of #{s['task']}: {s['first']:,} tokens at its first response, {s['last']:,} at its last"
              f" ({s['responses']} responses)")
    for ws, s in r['skills'].items():
        overlaps = '; '.join(f"{'/'.join(o['skills'])} ({o['similarity']})" for o in s['overlaps'])
        print(f"skills {ws}: {s['count']}" + (f"; possible overlap: {overlaps}" if overlaps else ""))
    for ws, p in r['prompts'].items():
        print(f"prompt {ws}: median {p['median_total']:,.0f} chars over {p['launches']} launches"
              + (f"; {p['recent_median']:,.0f} in the last 3 days" if p['recent_median'] else ""))
    for f in r['growth_flags']:
        print(f"  GROWTH {f['workspace']} {f['section']}: {f['was']:,} -> {f['now']:,} chars (explain or consolidate)")
    for k, v in r['preparation'].items():
        print(f"prep {k}: median {v['median']:,.1f}, max {v['max']:,.1f} ({v['runs']} runs)")


def cmd_wiki_refresh(cfg, conn, a) -> None:
    from .wiki_mirror import refresh
    moved = refresh(cfg, force_reindex=a.reindex)
    print(f"mirror updated to {moved[:7]}" if moved else "mirror already current"
          + (" (re-indexed)" if a.reindex else ""))


def cmd_automerge(cfg, conn, a) -> None:
    from types import SimpleNamespace
    from .automerge import AutoMerge
    am = AutoMerge(SimpleNamespace(cfg=cfg, conn=conn))
    if not am.enabled:
        raise SystemExit("automerge is turned off in echo.toml [automerge]")
    mid = am.request(a.pr, owner_approved=a.owner_approved, source="cli", author_agent=a.author,
                     extra_round=a.extra_round)
    m = conn.execute("SELECT * FROM merges WHERE id=?", (mid,)).fetchone()
    print(f"PR #{m['pr']}: {m['state']}" + (f" (review task #{m['review_task']})" if m["review_task"] else "")
          + (f" - {m['detail']}" if m["state"] == "needs_owner" else ""))


def cmd_restart(cfg, conn, a) -> None:
    """Ask the daemon to restart itself (launchd starts it again), with --update after
    fast-forwarding its checkout to main. The owner's command: never from an Echo task."""
    from . import activation
    if a.status:
        for key, value in activation.status(cfg, conn).items():
            print(f"{key}: {value}")
        return
    db.refuse_from_agent("restarting Echo")
    if a.update and a.allow_uncommitted:
        raise SystemExit("--allow-uncommitted is for a restart without --update")
    plan = activation.plan(cfg, update=a.update, allow_uncommitted=a.allow_uncommitted)
    if a.update and not plan["target"]:
        print(f"the checkout is already at main ({plan['head'][:7]}); restarting on it")
    rid = activation.request(cfg, conn, "cli", plan)
    print(f"restart requested (#{rid}): {activation.describe(plan)}\n"
          "the daemon acts on it within seconds; check with: echoctl restart --status")


def cmd_merges(cfg, conn, a) -> None:
    rows = conn.execute("SELECT * FROM merges ORDER BY id DESC LIMIT ?", (a.limit,)).fetchall()
    if not rows:
        print("no review-then-merge runs yet")
    for m in rows:
        print(f"PR #{m['pr']:<4} {m['state']:<12} round {m['round']}  {_ago(m['updated_at'])}  {m['title']}")
        if m["state"] == "authorization":
            print(f"      reviewed at {(m['head_sha'] or '')[:7]}; authorize: echoctl automerge {m['pr']} "
                  "--owner-approved (or by voice)")
        if m["state"] == "needs_owner" and m["detail"]:
            print(textwrap.indent(m["detail"], "      "))


def cmd_wiki(cfg, conn, a) -> None:
    for h in wiki_hits(cfg, a.query, fast=a.fast):
        print(f"{h['score']}\t{h['slug']}\t{h['title']}")


def cmd_doctor(cfg, conn, a) -> None:
    ok = True
    def check(label, good, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"[{'ok' if good else '!!'}] {label}{(': ' + detail) if detail else ''}")
    problems = cfg.check()
    check("config", not problems, str(cfg.path) + ("; " + "; ".join(problems) if problems else ""))
    if any(p.get("approvals") for p in cfg.raw["profiles"].values()):
        check("approval wrapper", approvals_mod.GUARD_SCRIPT.exists() and os.access(approvals_mod.GUARD_SCRIPT, os.X_OK),
              str(approvals_mod.GUARD_SCRIPT))
    check("state dir", cfg.state_dir.is_dir(), str(cfg.state_dir))
    for name, agent in cfg.raw["agents"].items():
        path = config_mod.expand(agent["command"])
        check(f"agent {name}", path.exists(), str(path))
    qmd = config_mod.expand(cfg.raw["context"]["qmd"])
    check("qmd", qmd.exists(), str(qmd))
    if cfg.wiki_mirror:
        check("wiki mirror", (cfg.wiki_mirror / ".git").exists(), str(cfg.wiki_mirror))
        out = subprocess.run([str(qmd), "collection", "show", cfg.raw["context"]["collection"]],
                             capture_output=True, text=True, env=cfg.child_env()).stdout
        wiki_dir = str(config_mod.expand(cfg.raw["context"]["wiki_dir"]))
        check("QMD indexes the mirror", wiki_dir in out,
              "" if wiki_dir in out else f"point the collection's path in ~/.config/qmd/index.yml at {wiki_dir}")
    for name, d in cfg.knowledge_dirs.items():
        check(f"knowledge {name}", (d / "MEMORY.md").exists(), str(d))
    for name in cfg.raw["workspaces"]:
        ws = cfg.workspace(name)
        check(f"workspace {name}", ws["path"].is_dir(), f"{len(discover_skills(ws))} skill entries")
        if ws.get('coordinated_writers'):
            print(f"  Fresh workstream staging (created on demand): {ws['path'] / ws['staging_root']}")
            print("  Retained contracts are not migrated; copies/backups under Temp remain at risk. "
                  "Verify candidate recovery before rebuilding any missing copy.")
        for agent, rel in ws["staging"].items():
            stage = ws["path"] / rel
            check(f"  {agent} staging copy", (stage / "Assets").is_dir(),
                  str(stage) if (stage / "Assets").is_dir() else
                  f"missing retained copy: {stage}; inspect workstream candidates/backups first" if ws.get('coordinated_writers') else
                  f"missing: APFS-clone Assets, Packages, ProjectSettings, UserSettings and Library into {stage}")
    leaked = [k for k in cfg.daemon.get("scrub_env", []) if k in os.environ]
    check("API keys scrubbed from agent env", True,
          f"present in this shell but removed for agents: {leaked}" if leaked else "none present")
    running = subprocess.run(["launchctl", "list", "com.example.echo.daemon"],
                             capture_output=True).returncode == 0
    check("daemon loaded in launchd", running, "" if running else "run daemon/bin/install-launchd")
    sys.exit(0 if ok else 1)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="echoctl", description="Talk to the Echo daemon's task store.")
    p.add_argument("--config", help="path to echo.toml")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("submit", help="queue a task")
    s.add_argument("objective", help="what to do ('-' reads stdin)")
    s.add_argument("--agent", default="claude")
    s.add_argument("--workspace", "-w", default="force_hq")
    s.add_argument("--profile", "-p", default="read_only")
    s.add_argument("--skill")
    s.add_argument("--image", dest="image_ids", action="append", help="imported image ID (repeatable)")
    s.add_argument("--after", type=int, help="only start after task N is done")
    s.add_argument("--timeout", type=int, help="seconds")
    s.add_argument("--max-turns", type=int, help="first run's turns (overrides the budget class)")
    s.add_argument("--budget", help="budget class from [budgets.classes] (default: the profile's)")
    s.add_argument("--attempts", type=int, help="max attempts for infra failures")
    s.add_argument("--model", help="agent model alias, e.g. opus, fable, sonnet")
    s.add_argument("--effort", help="reasoning effort: low, medium, high, xhigh")
    s.add_argument("--outcome", action="append", dest="outcomes",
                   help="a requested outcome needing evidence (repeatable; ids follow the order given)")
    s.add_argument("--expect-refused", action=_RefusalOutcome, dest="outcomes", nargs=2,
                   metavar=("OUTCOME", "COMMAND"),
                   help="an authorized negative security test and its exact shell probe: a sandbox "
                        "refusal of that command found in the run log is its success")
    s.set_defaults(fn=cmd_submit)

    s = sub.add_parser("list", help="recent and active tasks")
    s.add_argument("--all", action="store_true")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--waiting", action="store_true",
                   help="only what still needs the owner (safety stops, pending approvals, open questions), with why")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("show", help="one task in detail")
    s.add_argument("id", type=int)
    s.add_argument("--events", "-e", action="store_true")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("cancel", help="stop a task")
    s.add_argument("id", type=int)
    s.set_defaults(fn=cmd_cancel)

    s = sub.add_parser("answer", aliases=["followup"], help="send a follow-up / answer and resume the task's session")
    s.add_argument("id", type=int)
    s.add_argument("text")
    selection = s.add_mutually_exclusive_group()
    selection.add_argument("--image", dest="image_ids", action="append", help="replace selection with these IDs (repeatable)")
    selection.add_argument("--no-images", dest="image_ids", action="store_const", const=[], help="clear inherited image references")
    s.set_defaults(fn=cmd_answer)

    s = sub.add_parser("steer", help="send a clarification to work already asked for (before it starts, "
                                      "into a live Claude or Codex session, or its next step)")
    s.add_argument("id", type=int)
    s.add_argument("text")
    s.set_defaults(fn=cmd_steer)

    s = sub.add_parser("import-image", help="import one exact filename from the configured Files/iCloud inbox")
    s.add_argument("filename")
    s.add_argument("--label", default="")
    s.set_defaults(fn=cmd_import_image)

    s = sub.add_parser("image", help="verify an imported original by image ID")
    s.add_argument("image_id")
    s.set_defaults(fn=cmd_image)

    s = sub.add_parser("approvals", help="owner approvals waiting (or --all recent)")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_approvals)

    s = sub.add_parser("approve", help="approve a request: its category unlocks for one resumed step")
    s.add_argument("id", type=int)
    s.set_defaults(fn=cmd_approve)

    s = sub.add_parser("deny", help="refuse a request")
    s.add_argument("id", type=int)
    s.add_argument("--reason")
    s.set_defaults(fn=cmd_deny)

    s = sub.add_parser("release", help="after a safety stop, let the steps queued behind it run")
    s.add_argument("id", type=int)
    s.set_defaults(fn=cmd_release)

    s = sub.add_parser("close", help="owner: stop showing a settled or abandoned workstream as waiting "
                                     "(history kept; refused while a step runs, a safety stop holds or an "
                                     "approval is pending)")
    s.add_argument("id", type=int, help="any step of the workstream")
    s.add_argument("reason")
    s.add_argument("--ready-docs", action="store_true", help="also merge its staged doc updates")
    s.set_defaults(fn=cmd_close)

    s = sub.add_parser("claim", help="claim paths an Echo task will edit (agents use this)")
    s.add_argument("paths", nargs="+")
    s.add_argument("--task", type=int, help="defaults to $ECHO_TASK_ID")
    s.set_defaults(fn=cmd_claim)

    s = sub.add_parser("claims", help="paths claimed by live Echo workstreams")
    s.set_defaults(fn=cmd_claims)

    s = sub.add_parser("staging", help="Force staging copies, their state and reclaimable disk (report only)")
    s.add_argument("--measure", action="store_true", help="ask APFS how much deleting each copy frees (slow)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_staging)

    from . import force_resources, asset_integration
    force_resources.add_cli(sub)
    asset_integration.add_cli(sub)
    from . import coordination  # unclaim, handoff, docs, research-first
    coordination.add_cli(sub)

    s = sub.add_parser("note", help="save a note to Echo's working memory")
    s.add_argument("text")
    s.add_argument("--pin", action="store_true", help="keep beyond the usual expiry")
    s.add_argument("--source", default="cli", help="who is writing (claude, codex, cli)")
    s.set_defaults(fn=cmd_note)

    s = sub.add_parser("notes", help="recent working-memory notes; notes search WORDS, show ID, digest, restore ID, undo PATH")
    s.add_argument("words", nargs="*")
    s.add_argument("--all", action="store_true")
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(fn=cmd_notes)

    s = sub.add_parser("context-stats", help="what agents are given: working notes, skills, prompt growth, long sessions, prep latency")
    s.add_argument("--days", type=int, default=30)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_context_stats)

    s = sub.add_parser("automerge", help="review a PR independently, then merge it if approved")
    s.add_argument("pr", type=int)
    s.add_argument("--owner-approved", action="store_true",
                   help="the owner approved this PR touching files outside the wiki")
    s.add_argument("--author", help="model that wrote it (claude or codex), for PRs no Echo task wrote")
    s.add_argument("--extra-round", action="store_true",
                   help="allow one additional review after a stopped pipeline; does not authorize merging")
    s.set_defaults(fn=cmd_automerge)

    s = sub.add_parser("restart", help="restart the daemon (launchd starts it again); agents keep running")
    s.add_argument("--update", action="store_true",
                   help="first fast-forward Echo's checkout to main (GitHub merges only, after a start check)")
    s.add_argument("--allow-uncommitted", action="store_true",
                   help="restart even though the checkout has uncommitted changes (your own edits)")
    s.add_argument("--status", action="store_true", help="what runs now, what main is, the last restart")
    s.set_defaults(fn=cmd_restart)

    s = sub.add_parser("merges", help="review-then-merge runs")
    s.add_argument("--limit", type=int, default=15)
    s.set_defaults(fn=cmd_merges)

    s = sub.add_parser("wiki-refresh", help="update Echo's copy of the approved wiki now")
    s.add_argument("--reindex", action="store_true", help="re-index QMD even if nothing moved")
    s.set_defaults(fn=cmd_wiki_refresh)

    s = sub.add_parser("wiki", help="search the wiki the way agents' context is built")
    s.add_argument("query")
    s.add_argument("--fast", action="store_true", help="keyword search only")
    s.set_defaults(fn=cmd_wiki)

    s = sub.add_parser("doctor", help="check the setup")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("daemon", help="run the daemon in the foreground (launchd uses this)")
    s.set_defaults(fn=None)

    a = p.parse_args(argv)
    cfg = config_mod.load(a.config)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    if a.cmd == "daemon":
        from .runner import Daemon
        from .mcp_server import start_in_background
        from . import wiki_mirror
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        start_in_background(cfg)
        wiki_mirror.start_in_background(cfg)
        Daemon(cfg).run_forever()
        return
    conn = db.connect(cfg.db_path)
    try:
        a.fn(cfg, conn, a)
    except ValueError as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    main()
