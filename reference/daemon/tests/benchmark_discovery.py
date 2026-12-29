"""Controlled discovery-only comparison; no provider, Unity or live-state calls.

Run with python3 daemon/tests/benchmark_discovery.py. Three matched trials use
identical inputs/coverage. Underlying rg processes, not tool envelopes, are counted.
This is not an end-to-end or model-review performance claim.
"""
import hashlib
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile
import time


def compare():
    rg = shutil.which('rg')
    if not rg:
        raise RuntimeError('rg is required for the fixed discovery comparison')
    with tempfile.TemporaryDirectory(prefix='echo-discovery-') as temporary:
        root = Path(temporary)
        needles = [f'FACT_{n:03d}=' for n in range(44)]
        for n, needle in enumerate(needles):
            (root/f'page-{n:03d}.txt').write_text(('context without requested facts\n'*128) + needle + str(n*n) + '\n')
        def run(batched):
            calls = 0
            def invoke(args):
                nonlocal calls
                calls += 1
                return subprocess.run([rg, *args], cwd=root, check=True, capture_output=True,
                                      text=True, timeout=10).stdout.splitlines()
            started = time.perf_counter()
            files = sorted(invoke(['--files']))
            rows = []
            groups = [needles] if batched else [[needle] for needle in needles]
            for group in groups:
                rows.extend(invoke(['-H', '-F', *[arg for needle in group for arg in ('-e', needle)], '--', *files]))
            return dict(seconds=time.perf_counter()-started, operations=calls, coverage=sorted(rows))
        trials = []
        for trial in range(3):
            values = {}
            for batched in ((False, True) if trial%2 == 0 else (True, False)):
                values['batched' if batched else 'sequential'] = run(batched)
            if values['sequential']['coverage'] != values['batched']['coverage'] or len(values['batched']['coverage']) != 44:
                raise AssertionError('discovery coverage differs')
            for value in values.values():
                value['coverage_sha256'] = hashlib.sha256(json.dumps(value.pop('coverage')).encode()).hexdigest()
            trials.append(values)
        sequential = statistics.median(t['sequential']['seconds'] for t in trials)
        batched = statistics.median(t['batched']['seconds'] for t in trials)
        return dict(scope='controlled discovery only', trials=trials,
                    operation_reduction=1-2/45, median_elapsed_reduction=1-batched/sequential,
                    coverage_items=44, inputs_sha256=hashlib.sha256(''.join(
                        path.read_text() for path in sorted(root.glob('*.txt'))).encode()).hexdigest(),
                    limitations=['No model/provider timing, Unity batching, or incremental-review recall measurement',
                                 'Warm filesystem caches; process-start overhead is part of the discovery workload'])


if __name__ == '__main__':
    result = compare()
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['operation_reduction'] >= .5 and result['median_elapsed_reduction'] >= .25 else 1)
