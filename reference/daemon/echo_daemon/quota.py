"""Native quota window identity and applicability; no model or billing selection."""
from __future__ import annotations

import math
import re

FABLE_WINDOW = 'seven_day_overage_included'


def timestamp(value):
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def claude_windows(info):
    """Keep the top-level rejection even when unifiedWindows omits its window.

    An unlabelled top-level status is an aggregate of rejected nested windows when
    present. Otherwise it is an unknown shared rejection, never an inferred model.
    overageStatus describes billing availability, not subscription exhaustion.
    """
    if not isinstance(info, dict):
        return {}
    windows = {name: dict(window) for name, window in (info.get('unifiedWindows') or {}).items()
               if isinstance(window, dict)}
    name = info.get('rateLimitType')
    if name or not windows or (info.get('status') == 'rejected'
                              and not any(w.get('status') == 'rejected' for w in windows.values())):
        name = name or 'unknown'
        top = {k: info.get(k) for k in ('status', 'resetsAt', 'utilization')}
        old = windows.get(name, {})
        if old.get('status') == 'rejected' or top.get('status') == 'rejected':
            top['status'] = 'rejected'
            top['resetsAt'] = max(timestamp(w.get('resetsAt')) or 0 for w in (old, top)) or None
        windows[name] = {**old, **top}
    return windows


def model_family(model, agent=None):
    if not isinstance(model, str):
        return None
    model = model.lower().split('[')[0]
    model = (agent or {}).get('model_ids', {}).get(model, model).lower()
    match = re.fullmatch(r'(?:claude-)?(fable|opus|sonnet|haiku)(?:-\d[\w.-]*)?', model)
    return match.group(1) if match else None


def applies(window, kind, model, agent=None):
    # Only the verified Claude Fable bucket is narrowed. Unknown windows and
    # unresolved model choices remain shared, including future provider formats.
    if kind == 'claude' and window == FABLE_WINDOW:
        return model_family(model, agent) in (None, 'fable')
    return True


def from_windows(windows, now, *, detail='provider rate_limit_event: rejected', expired_backoff=False):
    holds = []
    for name, window in windows.items():
        if window.get('status') not in ('rejected', 'exhausted'):
            continue
        reset = timestamp(window.get('resetsAt'))
        if reset is not None and reset <= now and not expired_backoff:
            continue
        holds.append({'window': name, 'until': reset if reset and reset > now else now + 300,
                      'detail': f'{detail} ({name})', 'rejected': window.get('status') == 'rejected',
                      'explicit_reset': reset if reset and reset > now else None})
    return holds


def combine(holds):
    by_window = {}
    for hold in holds:
        name = hold.get('window', 'unknown')
        prior = by_window.get(name)
        if not prior or hold['until'] > prior['until']:
            by_window[name] = dict(hold, window=name)
        if prior:
            by_window[name]['rejected'] = prior.get('rejected', False) or hold.get('rejected', False)
    if not by_window:
        return None
    values = list(by_window.values())
    strongest = max(values, key=lambda h: h['until'])
    return {**strongest, 'rejected': any(h.get('rejected') for h in values), 'windows': values}


def holds(observation):
    if not observation:
        return []
    return observation.get('windows', [dict(observation, window='unknown')])
