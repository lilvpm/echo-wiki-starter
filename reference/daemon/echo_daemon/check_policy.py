"""Select deployment checks from the complete pinned Git diff, never PR file lists.

The dashboard ships wiki and skill files as well as web/. Unknown paths require
a deployment; only known unrelated inputs can exempt one. Review/owner policy
is deliberately separate from this selection.
"""

from __future__ import annotations

import json
from pathlib import Path

INPUTS = Path(__file__).resolve().parents[2] / 'web' / 'deployment-inputs.json'


def web_required(files: list[str]) -> bool:
    policy = json.loads(INPUTS.read_text())
    # Missing/malformed policy must not quietly exempt changes.
    for key in ('required_prefixes', 'unrelated_prefixes', 'unrelated_files'):
        if not isinstance(policy[key], list) or not all(isinstance(p, str) and p for p in policy[key]):
            raise ValueError(f'invalid deployment input policy: {key}')
    if not files:
        return True
    for path in files:
        if (not isinstance(path, str) or not path or path.startswith('/')
                or any(part in ('', '.', '..') for part in path.split('/'))):
            return True
        # A directory can itself become a tracked symlink/submodule. In
        # particular .claude/skills must not fall into the unrelated .claude/ rule.
        if any(path == prefix.rstrip('/') or path.startswith(prefix)
               for prefix in policy['required_prefixes']):
            return True
        if (path not in policy['unrelated_files']
                and not path.startswith(tuple(policy['unrelated_prefixes']))):
            return True
    return False


def select(conf: dict, files: list[str] | None = None) -> dict:
    required = set(conf.get('required_checks', []))
    ignored = set(conf.get('retired_checks', []))
    web_checks = set(conf.get('web_checks', []))
    web_optional = set(conf.get('web_optional_checks', []))
    relevant = None
    if web_checks or web_optional:
        # None means scope has not been established, never an empty exemption.
        relevant = files is None or web_required(files)
        if relevant:
            required |= web_checks
        else:
            ignored |= web_checks | web_optional
    # Explicit unconditional requirements always win, including during rollback.
    ignored -= required
    return {'required': sorted(required), 'ignored': sorted(ignored), 'web_required': relevant}
