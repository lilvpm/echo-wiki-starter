"""Preserve a draft and its SQLite index in a new, never-overwritten recovery bundle.

This offline utility grants no host execution and never submits or publishes a draft.
"""
import argparse
import hashlib
import os
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3

from .qmd_health import manifest as index_manifest

def manifest(directory):
    return {p.relative_to(directory).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(directory.rglob('*')) if p.is_file()}


def preserve(draft: Path, index: Path, destination: Path):
    draft, index, destination = draft.resolve(), index.resolve(), destination.resolve()
    if destination == draft or draft in destination.parents:
        raise ValueError('Recovery destination must be outside the original draft')
    if not draft.is_dir() or not index.is_file():
        raise ValueError('Draft and index must both exist')
    if any(p.is_symlink() for p in draft.rglob('*')):
        raise ValueError('Linked draft files need explicit manual recovery')
    before = manifest(draft)
    destination.mkdir(parents=True, exist_ok=False)
    # A partial bundle remains evidence, but only a final receipt denotes completion.
    shutil.copytree(draft, destination / 'wiki')
    with closing(sqlite3.connect(index.as_uri() + '?mode=ro', uri=True)) as source:
        with closing(sqlite3.connect(destination / 'original-index.sqlite')) as target:
            source.backup(target)
    if manifest(draft) != before or manifest(destination / 'wiki') != before:
        raise ValueError('Draft changed during preservation; bundle is incomplete')
    (destination / 'manifest.json').write_text(json.dumps(index_manifest(destination / 'wiki')))
    receipt = {'status': 'preserved', 'files': before, 'draft': str(draft), 'index': str(index),
               'semantic_validation': 'pending', 'submission': 'not_authorized'}
    for p in destination.rglob('*'):
        if p.is_file():
            with p.open('rb') as f:
                os.fsync(f.fileno())
    with (destination / 'recovery.json').open('x') as f:
        json.dump(receipt, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    for p in [p for p in destination.rglob('*') if p.is_dir()] + [destination]:
        fd = os.open(p, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('draft', type=Path)
    parser.add_argument('index', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    print(json.dumps(preserve(args.draft, args.index, args.destination)))
