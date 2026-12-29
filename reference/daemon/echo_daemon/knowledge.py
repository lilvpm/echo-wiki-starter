"""Skill catalogs, and the report on what agents are given (echoctl context-stats).

Skills are discovered from each workspace's skill folders and offered as a compact
catalog (name, when to use it, path); agents read only the skills they need. Working notes
live in working_notes (choice), note_context (delivery) and note_digest (retirement).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# ------------------------------------------------------------------ skills
def _frontmatter(text: str, key: str) -> str:
    match = re.search(rf'^{key}:\s*(.+)$', text, re.M)
    return match.group(1).strip().strip('"\'') if match else ''


def skill_catalog(ws: dict) -> list[dict]:
    """[{name, use, path}] for the workspace's skills; bodies are not loaded."""
    out, seen = [], set()
    for rel in ws.get('skill_dirs', []):
        root = Path(ws['path']) / rel
        if not root.is_dir():
            continue
        for skill_md in sorted(root.glob('*/SKILL.md')):
            try:
                head = skill_md.read_text(encoding='utf-8', errors='replace')[:4000]
            except OSError:
                continue
            name = _frontmatter(head, 'name') or skill_md.parent.name
            if name in seen:
                continue
            seen.add(name)
            use = _frontmatter(head, 'description')
            use = re.split(r'(?<=[.!?])\s', use, maxsplit=1)[0][:180]
            out.append({'name': name, 'use': use, 'path': str(skill_md)})
    return out


def catalog_lines(ws: dict, chosen: str | None = None) -> list[str]:
    skills = [s for s in skill_catalog(ws) if s['name'] != chosen]
    if not skills:
        return []
    return ['', '## Skills available (read one only when your task needs its procedure)',
            *[f"- {s['name']}: {s['use']} ({s['path']})" for s in skills],
            'If you find a skill wrong or missing a step, or repeat a procedure a skill should hold, '
            'say so in your report under "skill_feedback" (skill, problem, proposed change); '
            'improve an existing skill rather than adding an overlapping one.']


# ------------------------------------------------------------------ upkeep report
_WORDS = re.compile(r'[a-z][a-z0-9-]{3,}')
_COMMON = frozenset('when with that this your from into skill skills use used using task tasks echo force '
                    'work working before after only also must should'.split())


def _median(values):
    values = sorted(values)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def skill_overlaps(skills: list[dict], threshold: float = 0.45) -> list[dict]:
    """Pairs of skills whose one-line uses share most of their words: candidates to merge."""
    words = {s['name']: set(_WORDS.findall(s['use'].casefold())) - _COMMON for s in skills}
    out = []
    for i, a in enumerate(skills):
        for b in skills[i + 1:]:
            wa, wb = words[a['name']], words[b['name']]
            if wa and wb:
                score = len(wa & wb) / len(wa | wb)
                if score >= threshold:
                    out.append({'skills': [a['name'], b['name']], 'similarity': round(score, 2)})
    return out


def note_report(cfg, conn, now: float) -> dict:
    """The state of working memory: how much is live, what keeps it from shrinking, and
    whether the notes agents cite had been given to them."""
    from . import note_digest, working_notes
    notes = [dict(n) for n in conn.execute('SELECT * FROM note_view ORDER BY id')]
    live = [n for n in notes if not n['state']]
    bodies = {}
    for n in live:
        bodies.setdefault(' '.join(n['text'].split()).casefold(), []).append(n['id'])
    week = now - 7 * 86400
    why, _ = note_digest.due(cfg, conn, now)
    last = conn.execute('SELECT path, applied_at, result FROM note_digests ORDER BY applied_at DESC LIMIT 1').fetchone()
    return {
        'stored': len(notes), 'live': len(live), 'live_chars': sum(len(n['text']) for n in live),
        'retired': {s: sum(n['state'] == s for n in notes) for s in note_digest.DECISIONS},
        'added_7d': sum(n['created_at'] > week for n in notes),
        'retired_7d': conn.execute("SELECT COUNT(DISTINCT note_id) FROM note_decisions WHERE ts>? AND decision IN "
                                   "('documented','historical')", (week,)).fetchone()[0],
        'standing_rules': [n['id'] for n in live if working_notes.standing(n)],
        'ready_for_digest': len(note_digest.candidates(conn)), 'next_digest': why or 'due now',
        'last_digest': dict(path=last['path'], at=last['applied_at'], **json.loads(last['result'])) if last else None,
        'duplicates': [ids for ids in bodies.values() if len(ids) > 1]}


def session_report(conn, since: float) -> list[dict]:
    """The largest conversations resumed recently: tokens the provider re-read per response.
    Long sessions, not opening prompts, are where most input tokens go."""
    rows = conn.execute("SELECT e.task_id, e.detail FROM events e WHERE e.kind='session_context' AND e.ts>?",
                        (since,)).fetchall()
    out = [dict(json.loads(r['detail']), task=r['task_id']) for r in rows]
    return sorted(out, key=lambda x: -x['last'])[:8]


def report(cfg, conn, days: int = 30, recent_days: int = 3, now: float | None = None) -> dict:
    """What agents are given, and how it is changing. Flags growth for the librarian (each
    digest task carries the flags) or a person to explain; it never caps anything."""
    import time
    now = now or time.time()
    out = {'notes': note_report(cfg, conn, now), 'sessions': session_report(conn, now - days * 86400)}

    skills = {}
    for name in cfg.raw.get('workspaces', {}):
        try:
            catalog = skill_catalog(cfg.workspace(name))
        except Exception:   # noqa: BLE001 - a missing workspace is reported, not fatal
            continue
        skills[name] = {'count': len(catalog), 'overlaps': skill_overlaps(catalog)}
    out['skills'] = skills

    rows = conn.execute(
        "SELECT e.ts, e.detail, t.workspace FROM events e JOIN tasks t ON t.id=e.task_id "
        "WHERE e.kind='prompt_composition' AND e.ts>?", (now - days * 86400,)).fetchall()
    prompts, flags = {}, []
    for ws in sorted({r['workspace'] for r in rows}):
        recent, base = [], []
        for r in rows:
            if r['workspace'] == ws:
                (recent if r['ts'] > now - recent_days * 86400 else base).append(json.loads(r['detail']))
        entry = {'launches': len(recent) + len(base),
                 'median_total': _median([d['total'] for d in recent + base]),
                 'recent_median': _median([d['total'] for d in recent])}
        if recent and base:
            names = {k for d in recent + base for k in d['sections']}
            for section in sorted(names) + ['total']:
                pick = (lambda d: d['total']) if section == 'total' else (lambda d: d['sections'].get(section, 0))
                now_m, was_m = _median([pick(d) for d in recent]), _median([pick(d) for d in base])
                if now_m - was_m >= 2000 and now_m >= 1.25 * max(was_m, 1):
                    flags.append({'workspace': ws, 'section': section, 'was': round(was_m), 'now': round(now_m)})
        prompts[ws] = entry
    out['prompts'] = prompts
    out['growth_flags'] = flags

    prep = {}
    for r in conn.execute("SELECT detail FROM events WHERE kind='started' AND ts>?", (now - days * 86400,)):
        try:
            for key, value in (json.loads(r['detail']).get('prep') or {}).items():
                prep.setdefault(key, []).append(value)
        except (ValueError, AttributeError):
            continue
    first = [json.loads(r['detail'])['seconds'] for r in conn.execute(
        "SELECT detail FROM events WHERE kind='first_response' AND ts>?", (now - days * 86400,))]
    if first:
        prep['first_response_s'] = first
    out['preparation'] = {k: {'median': _median(v), 'max': max(v), 'runs': len(v)} for k, v in prep.items()}
    return out
