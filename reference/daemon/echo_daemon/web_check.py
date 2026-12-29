"""Always-emitted GitHub gate: require Vercel only for deployment inputs.

Run by web-check.yml, with read-only GitHub permissions. The daemon separately
checks its current pinned diff and Vercel result before merging. This job gives
GitHub branch protection one stable name even when no deployment is needed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .check_policy import web_required


def changed_paths(base: str, head: str) -> list[str]:
    if not all(re.fullmatch(r'[0-9a-f]{40}', sha) for sha in (base, head)):
        raise ValueError('both pinned commits must be full Git SHAs')
    result = subprocess.run(['git', 'diff', '--name-only', '--no-renames', '-z', f'{base}...{head}'],
                            capture_output=True, check=True, timeout=60)
    return [p.decode('utf-8', errors='surrogateescape') for p in result.stdout.split(b'\0') if p]


def vercel_state(repo: str, head: str, token: str) -> str | None:
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
        raise ValueError('invalid GitHub repository')
    if not re.fullmatch(r'[0-9a-f]{40}', head) or not token:
        raise ValueError('a pinned head and read-only GitHub token are required')
    # The status API returns newest first; never let an older success mask a
    # rerun's pending/failing status. Pagination avoids a crowded head hiding it.
    for page in range(1, 11):
        url = f'https://api.github.com/repos/{repo}/commits/{head}/statuses?per_page=100&page={page}'
        request = Request(url, headers={'Authorization': f'Bearer {token}',
                                       'Accept': 'application/vnd.github+json',
                                       'X-GitHub-Api-Version': '2022-11-28'})
        with urlopen(request, timeout=30) as response:
            statuses = json.load(response)
        if not isinstance(statuses, list):
            raise ValueError('GitHub returned an invalid status list')
        for status in statuses:
            if status.get('context') == 'Vercel':
                return status.get('state') or 'unknown'
        if len(statuses) < 100:
            return None
    raise ValueError('GitHub status pagination limit reached; cannot establish Vercel result')


def run(base: str, head: str, repo: str, token: str, *, timeout=600, interval=15) -> int:
    if not web_required(changed_paths(base, head)):
        print('PASS: only known non-web inputs changed; Vercel is not required.')
        return 0
    print('Web/bundled/unknown inputs changed; waiting for Vercel SUCCESS on the pinned head.', flush=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            state = vercel_state(repo, head, token)
        except HTTPError as error:
            if error.code != 429 and error.code < 500:
                raise
            state = None  # bounded retry for a transient read failure only
        except (URLError, TimeoutError):
            state = None
        if state == 'success':
            print('PASS: Vercel reported SUCCESS.')
            return 0
        if state not in (None, 'pending'):
            print(f'FAIL: Vercel reported {state}; rerun this check after deployment recovery.')
            return 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print('FAIL: Vercel is missing or pending (or GitHub could not be read); no success established.')
            return 1
        time.sleep(min(interval, remaining))


def main() -> int:
    try:
        return run(os.environ.get('ECHO_CHECK_BASE', ''), os.environ.get('ECHO_CHECK_HEAD', ''),
                   os.environ.get('GITHUB_REPOSITORY', ''), os.environ.get('GITHUB_TOKEN', ''))
    except Exception as error:
        # No response bodies or credentials in job logs. Unknown inputs fail shut.
        print(f'FAIL: cannot establish web check ({type(error).__name__}).')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
