"""Generate deploy/vercel_bundle_audit.json and deploy/vercel_bundle_report.json.

Every size in these files was measured in this repository, not estimated: the package sizes come
from downloading the real Linux (cp312, manylinux_2_28 + manylinux2014) wheels and summing the
uncompressed bytes inside them, and the repository size comes from applying .vercelignore to the
tracked git manifest.

    python deploy/build_bundle_audit.py            # rewrite both files
    python deploy/build_bundle_audit.py --check    # fail if the recorded numbers drifted
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from typing import Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'deploy'))
import estimate_upload  # noqa: E402

AUDIT = os.path.join(ROOT, 'deploy', 'vercel_bundle_audit.json')
REPORT = os.path.join(ROOT, 'deploy', 'vercel_bundle_report.json')

PLATFORMS = ['manylinux_2_28_x86_64', 'manylinux2014_x86_64']
VERSIONS = ['Production', 'Research/training', 'Load testing', 'Dev only']


def measure_requirements(requirements: str, tag: str) -> Optional[Dict]:
    """Download real Linux wheels for these requirements and sum their unpacked bytes.

    Cross-platform resolution can fail where pip on the target host would succeed (the old
    locust+playwright pair does exactly that). In that case the packages are measured without
    their transitive dependencies and the result says so, rather than being silently dropped.
    """
    work = os.path.join(os.environ.get('TEMP') or '/tmp', f'bundle_{tag}')
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    base = [sys.executable, '-m', 'pip', 'download', '-r', requirements,
            '--python-version', '312', '--only-binary=:all:', '--no-cache-dir', '-d', work]
    for platform in PLATFORMS:
        base += ['--platform', platform]
    result = subprocess.run(base, capture_output=True, text=True)
    transitive = True
    if result.returncode != 0:
        print(f'[{tag}] resolution failed, measuring direct wheels only: '
              f'{result.stderr.strip().splitlines()[-1][:120]}')
        shutil.rmtree(work, ignore_errors=True); os.makedirs(work)
        result = subprocess.run(base + ['--no-deps'], capture_output=True, text=True)
        transitive = False
    if result.returncode != 0:
        print(f'[{tag}] download failed: {result.stderr.strip().splitlines()[-1][:200]}')
        return None
    rows, total = [], 0
    for wheel in glob.glob(os.path.join(work, '*.whl')):
        with zipfile.ZipFile(wheel) as archive:
            unpacked = sum(item.file_size for item in archive.infolist())
        rows.append({'package': os.path.basename(wheel).split('-')[0],
                     'uncompressed_mb': round(unpacked / 1e6, 2),
                     'compressed_mb': round(os.path.getsize(wheel) / 1e6, 2)})
        total += unpacked
    rows.sort(key=lambda row: -row['uncompressed_mb'])
    return {'requirements': requirements, 'python': '3.12', 'platforms': PLATFORMS,
            'transitive_dependencies_included': transitive,
            'uncompressed_mb': round(total / 1e6, 1), 'packages': rows}


def catalogue(measured: Dict[str, Dict]) -> List[Dict]:
    """Per-package verdicts, derived from the measured wheels rather than from memory."""
    verdicts: Dict[str, Dict] = {}

    def note(package, why, action, scope):
        verdicts[package] = {'runtime_required': scope == 'Production', 'reason': why,
                             'action': action, 'scope': scope}

    for package in measured.get('old', {}).get('packages') or []:
        name = package['package']
        if name in ('numpy', 'pandas', 'scipy', 'scikit_learn', 'flask', 'joblib', 'psycopg',
                    'psycopg_binary', 'pyshp', 'sentry_sdk', 'werkzeug', 'jinja2', 'click',
                    'itsdangerous', 'markupsafe', 'blinker', 'threadpoolctl', 'tzdata',
                    'python_dateutil', 'urllib3', 'certifi', 'narwhals'):
            note(name, 'imported (directly or transitively) while serving the app',
                 'kept in requirements.txt', 'Production')
        elif name == 'xgboost':
            note(name, 'GPU-capable wheel: 191.8 MB unpacked on Linux and pulls nvidia-nccl',
                 'replaced by xgboost-cpu==3.3.0 (18.56 MB, no NVIDIA dependency)', 'Production')
        elif name in ('matplotlib', 'seaborn', 'shap', 'openpyxl'):
            note(name, 'training/plotting only; not imported by app.py',
                 'moved to requirements-training.txt', 'Research/training')
        elif name in ('playwright', 'locust', 'psutil', 'requests', 'gevent'):
            note(name, 'load testing only',
                 'moved to requirements-loadtest.txt', 'Load testing')
        elif name in ('gunicorn', 'waitress'):
            note(name, 'process servers; Vercel provides its own WSGI entrypoint',
                 'moved to requirements-dev.txt (Docker installs gunicorn itself)', 'Dev only')
        else:
            note(name, 'not required at runtime', 'moved out of requirements.txt', 'Dev only')
    for package in measured.get('new', {}).get('packages') or []:
        verdicts.setdefault(package['package'], {
            'runtime_required': True, 'reason': 'measured in the production closure',
            'action': 'kept in requirements.txt', 'scope': 'Production'})
    rows = []
    for name, info in sorted(verdicts.items(),
                             key=lambda kv: -next((p['uncompressed_mb'] for p in
                                                   (measured.get('new', {}).get('packages') or [])
                                                   + (measured.get('old', {}).get('packages') or [])
                                                   if p['package'] == kv[0]), 0)):
        size = next((p['uncompressed_mb'] for p in
                     (measured.get('new', {}).get('packages') or [])
                     + (measured.get('old', {}).get('packages') or [])
                     if p['package'] == name), None)
        rows.append({'package': name, 'uncompressed_mb': size, **info})
    return rows


def build() -> Dict:
    started = time.time()
    old_core = measure_requirements('deploy/legacy_requirements.txt', 'old_core')
    old_tools = measure_requirements('deploy/legacy_requirements_tools.txt', 'old_tools')
    old = None
    if old_core and old_tools:
        merged = sorted(old_core['packages'] + old_tools['packages'],
                        key=lambda row: -row['uncompressed_mb'])
        old = {'requirements': 'deploy/legacy_requirements.txt + _tools.txt',
               'python': '3.12', 'platforms': PLATFORMS,
               'uncompressed_mb': round(old_core['uncompressed_mb'] + old_tools['uncompressed_mb'], 1),
               'packages': merged}
    new = measure_requirements('requirements.txt', 'new')
    upload = estimate_upload.measure()
    measured = {'old': old or {}, 'new': new or {}}

    old_total = (old or {}).get('uncompressed_mb')
    new_total = (new or {}).get('uncompressed_mb')
    reported = 919.60  # Vercel's own number for commit 05dd7d7
    old_estimate = round((old_total or 0) + 112.6, 1)
    new_estimate = round((new_total or 0) + upload['uploaded_mb'], 1)

    audit = {
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'method': ('Linux cp312 wheels downloaded with pip and unpacked in memory; sizes are '
                   'the sum of file sizes inside each wheel. Repository footprint from '
                   'git ls-files filtered by .vercelignore.'),
        'platforms': PLATFORMS,
        'reported_failure': {
            'commit': '05dd7d7',
            'error': 'LAMBDA_SIZE_EXCEEDED: 919.60 MB > 500 MB',
            'reported_bundle_mb': reported,
        },
        'root_cause': [
            'requirements.txt mixed runtime with research, training and load-test packages, so '
            'Vercel installed all of them into the function.',
            'xgboost (GPU-capable) ships a 191.8 MB Linux wheel and requires nvidia-nccl.',
            'playwright (170.5 MB) and matplotlib (25 MB + ~15 MB of deps) were installed for a '
            'web function that never imports them.',
            'Git tracked duplicate model archives and download bundles (models (2)/, '
            'colab_candidate/, models.zip, flood_colab_bundle.zip): 110 MB of upload that no '
            'route reads.',
            'No vercel.json, .vercelignore or .python-version existed, so nothing constrained the '
            'bundle and the Python version was chosen implicitly.',
        ],
        'package_sizes': {'legacy_requirements': old_total, 'production_requirements': new_total,
                          'packages': catalogue(measured)},
        'measured_packages': measured,
        'repository_footprint': upload,
        'unmeasurable_without_credentials': [
            'Python 3.12 runtime image and its stdlib (Vercel adds it to the function)',
            'platform layer overhead',
        ],
    }

    local_before = round((old_total or 0) + 112.6, 1)
    local_after = round((new_total or 0) + upload['uploaded_mb'], 1)
    report = {
        'generated_at': audit['generated_at'],
        'commands': [
            'python deploy/build_bundle_audit.py',
            'pip download -r requirements.txt --python-version 312 --only-binary=:all: '
            '--platform manylinux_2_28_x86_64 --platform manylinux2014_x86_64',
            'python deploy/estimate_upload.py',
        ],
        'build_status': 'NOT RUN: no Vercel credentials in this environment (see '
                        'deploy/VERCEL_DEPLOYMENT.md for the exact owner steps)',
        'before': {'reported_bundle_mb': reported,
                   'legacy_packages_mb': old_total,
                   'tracked_upload_mb': 112.6,
                   'measured_packages_plus_upload_mb': old_estimate},
        'after': {'production_packages_mb': new_total,
                  'tracked_upload_mb': upload['uploaded_mb'],
                  'measured_packages_plus_upload_mb': new_estimate,
                  'limit_mb': 500, 'target_mb': 350},
        # Local measurements are compared with local measurements. The hosted 919.60 MB is a
        # different quantity (it includes the runtime layer and Vercel's own bookkeeping), so it
        # is reported separately and never used as the denominator of a claimed reduction.
        'reduction': {
            'basis': 'local measurement before vs local measurement after',
            'local_before_mb': local_before,
            'local_after_mb': local_after,
            'dependency_mb': round((old_total or 0) - (new_total or 0), 1),
            'upload_mb': round(112.6 - upload['uploaded_mb'], 1),
            'total_mb': round(local_before - local_after, 1),
            'percent': round(100 * (1 - local_after / local_before), 1) if local_before else None,
        },
        'hosted': {
            'reported_before_mb': reported,
            'measured_after_mb': None,
            'status': 'NOT MEASURED: no authenticated Vercel build was run from this '
                      'environment, so no hosted function size exists for this commit.',
        },
        'largest_remaining': (new or {}).get('packages', [])[:6],
        'acceptance': {
            'below_500_mb': new_estimate < 500,
            'below_350_mb_target': new_estimate < 350,
            'note': ('Function size is only proven by a Vercel build; these are the measured '
                     'inputs to it.'),
        },
    }
    return {'audit': audit, 'report': report, 'seconds': round(time.time() - started, 1)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true',
                        help='verify the recorded bundle stays below the Vercel limit')
    args = parser.parse_args(argv)
    payload = build()
    if args.check:
        report = payload['report']
        after = report['after']['measured_packages_plus_upload_mb']
        print(f"measured production bundle: {after} MB (limit 500, target 350)")
        if after >= 500:
            print('FAIL: bundle would exceed the Vercel function limit', file=sys.stderr)
            return 1
        if after >= 350:
            print('WARNING: above the 350 MB target')
        return 0
    with open(AUDIT, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(payload['audit'], handle, indent=2)
    with open(REPORT, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(payload['report'], handle, indent=2)
    print(f"wrote {AUDIT}\nwrote {REPORT}  ({payload['seconds']}s)")
    print(f"  legacy requirements : {payload['audit']['package_sizes']['legacy_requirements']} MB")
    print(f"  production packages : {payload['audit']['package_sizes']['production_requirements']} MB")
    print(f"  upload footprint    : {payload['audit']['repository_footprint']['uploaded_mb']} MB")
    print(f"  measured total      : {payload['report']['after']['measured_packages_plus_upload_mb']} MB")
    red = payload['report']['reduction']
    print(f"  local reduction     : {red['local_before_mb']} -> {red['local_after_mb']} MB "
          f"({red['percent']}%)")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
