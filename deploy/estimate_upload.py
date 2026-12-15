"""Estimate the Vercel upload footprint from the tracked git manifest and .vercelignore.

This is an estimate, not a Vercel build: it counts the files Git would ship after
.vercelignore filtering. The authoritative number comes only from `vercel build`.
"""
from __future__ import annotations

import fnmatch
import json
import os
import subprocess
from typing import Dict, List, Tuple


def patterns(path: str = '.vercelignore') -> List[str]:
    out = []
    for line in open(path, encoding='utf-8'):
        line = line.strip()
        if line and not line.startswith('#'):
            out.append(line)
    return out


def ignored(relative: str, rules: List[str]) -> bool:
    parts = relative.split('/')
    for rule in rules:
        rule = rule.rstrip('/')
        if fnmatch.fnmatch(relative, rule):
            return True
        if '/' not in rule and any(fnmatch.fnmatch(part, rule) for part in parts[:-1]):
            return True
        if rule.endswith('/') and relative.startswith(rule):
            return True
    return False


def measure() -> Dict:
    rules = patterns()
    tracked = subprocess.run(['git', 'ls-files', '-z'], capture_output=True).stdout
    rows: List[Tuple[str, int]] = []
    skipped: List[Tuple[str, int]] = []
    for raw in tracked.split(b'\0'):
        relative = raw.decode('utf-8', 'replace')
        if not relative or not os.path.exists(relative):
            continue
        size = os.path.getsize(relative)
        (skipped if ignored(relative, rules) else rows).append((relative, size))
    shipped = sum(size for _, size in rows)
    groups: Dict[str, int] = {}
    for relative, size in rows:
        key = relative.split('/')[0] if '/' in relative else '(root files)'
        groups[key] = groups.get(key, 0) + size
    return {
        'tracked_files': len(rows) + len(skipped),
        'uploaded_files': len(rows),
        'ignored_files': len(skipped),
        'uploaded_mb': round(shipped / 1e6, 2),
        'ignored_mb': round(sum(size for _, size in skipped) / 1e6, 2),
        'by_top_level': {k: round(v / 1e6, 2) for k, v in
                         sorted(groups.items(), key=lambda kv: -kv[1])},
        'largest_uploaded': [{'path': p, 'mb': round(s / 1e6, 3)}
                             for p, s in sorted(rows, key=lambda r: -r[1])[:15]],
    }


if __name__ == '__main__':
    print(json.dumps(measure(), indent=2))
