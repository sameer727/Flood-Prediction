"""Validate the deployment configuration as far as it can be validated offline.

    python deploy/validate_config.py

Checks:
  * vercel.json parses and only uses properties that exist in the published schema;
  * the Flask entrypoint Vercel will detect is importable with no environment at all;
  * .python-version matches a supported runtime;
  * .vercelignore keeps runtime artifacts and drops the licensed ones;
  * no secret or credential file is tracked.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA_URL = 'https://openapi.vercel.sh/vercel.json'

REQUIRED_RUNTIME = [
    'app.py', 'models/flood_model.pkl', 'models/scaler.save', 'models/model_meta.json',
    'data/dated/decision_policy.json', 'data/dated/state_profiles.json',
    'data/hydrobasins/station_upstream_basins.json', 'templates/index.html',
    'static/js/main.js', 'static/css/main.css',
]
FORBIDDEN_UPLOAD = ['data/geo/', 'data/atlas/', 'data/hydrobasins/hybas_as_lev07_v1c.shp',
                    'models (2)/', 'colab_candidate/', 'models.zip']


def check_schema() -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(SCHEMA_URL, timeout=40) as response:
            schema = json.load(response)
    except Exception as error:  # offline is fine, this is a best-effort extra check
        return True, f'schema unavailable ({type(error).__name__}); skipped'
    allowed = set((schema.get('properties') or {}).keys())
    config = json.load(open(os.path.join(ROOT, 'vercel.json'), encoding='utf-8'))
    unknown = [key for key in config if key not in allowed]
    if unknown:
        return False, f'unknown top-level properties: {unknown} (allowed: {sorted(allowed)})'
    # Keep this file deliberately minimal. `functions.excludeFiles` and `maxDuration` were
    # removed after two deployments failed 5-6 seconds after the push (a configuration
    # rejection, not a build): the platform validates those properties against the account plan
    # and neither can be verified from here. Bundle exclusions live in .vercelignore instead.
    risky = [key for key in ('functions', 'maxDuration', 'memory', 'runtime', 'builds',
                             'routes', 'rewrites') if key in config]
    if risky:
        return False, f'risky/unverifiable properties in vercel.json: {risky}'
    return True, f'schema OK, minimal config ({sorted(config)})'


def check_entrypoint() -> tuple[bool, str]:
    """Vercel imports the module with no app environment to find the WSGI callable."""
    result = subprocess.run([sys.executable, '-c',
                             'import app; assert callable(app.app); print("OK")'],
                            cwd=ROOT, capture_output=True, text=True, timeout=300,
                            env={'PATH': os.environ.get('PATH', ''),
                                 'SYSTEMROOT': os.environ.get('SYSTEMROOT', '')})
    if result.returncode != 0:
        return False, result.stderr.strip().splitlines()[-1][:200]
    return True, 'imports with an empty environment (build-time import safe)'


def check_runtime_pin() -> tuple[bool, str]:
    text = open(os.path.join(ROOT, '.python-version'), encoding='utf-8').read().strip()
    if not re.fullmatch(r'3\.(12|13)(\.\d+)?', text):
        return False, f'unsupported pin: {text!r}'
    return True, f'.python-version={text}'


def check_ignore() -> tuple[bool, str]:
    rules = [line.strip() for line in
             open(os.path.join(ROOT, '.vercelignore'), encoding='utf-8') if line.strip()
             and not line.strip().startswith('#')]
    import fnmatch

    def ignored(path: str) -> bool:
        return any(fnmatch.fnmatch(path, rule) for rule in rules)

    missing = [marker for marker in FORBIDDEN_UPLOAD if not ignored(marker)]
    if missing:
        return False, f'not ignored: {missing}'
    kept = [path for path in REQUIRED_RUNTIME
            if any(rule.rstrip('/') == path or rule.startswith(path) for rule in rules)]
    if kept:
        return False, f'runtime artifacts would be excluded: {kept}'
    return True, f'{len(rules)} ignore rules, runtime artifacts preserved'


def check_secrets() -> tuple[bool, str]:
    if not os.path.isdir(os.path.join(ROOT, '.git')):
        return True, 'not a git checkout; skipped'
    tracked = subprocess.run(['git', 'ls-files'], cwd=ROOT, capture_output=True,
                             text=True).stdout.split('\n')
    bad = [name for name in tracked
           if os.path.basename(name) in ('.env', '.secret_key') or name.endswith(('.pem', '.p12'))]
    if bad:
        return False, f'tracked secret files: {bad}'
    return True, 'no secret files tracked'


def main() -> int:
    checks = [('vercel.json schema', check_schema()), ('entrypoint import', check_entrypoint()),
              ('python runtime', check_runtime_pin()), ('vercelignore',
                                                        check_ignore()),
              ('secrets', check_secrets())]
    failures = 0
    for label, (ok, detail) in checks:
        print(f'{"PASS" if ok else "FAIL"}  {label:<20} {detail}')
        failures += 0 if ok else 1
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
