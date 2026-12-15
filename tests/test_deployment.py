"""Deployment contract tests: the Vercel bundle must stay small, complete and unchanged.

These are hermetic: they read the repository and run short subprocesses. No network, no Vercel
account, no database. The one thing they cannot prove is the real function size on Vercel - that
number only exists after a hosted build, and it is recorded as NOT TESTED in the docs.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

REPORT = os.path.join(ROOT, 'deploy', 'vercel_bundle_report.json')
AUDIT = os.path.join(ROOT, 'deploy', 'vercel_bundle_audit.json')
LIMIT_MB = 500
TARGET_MB = 350

LOCKED = {
    'models/flood_model.pkl': 'e16d1326',
    'models/scaler.save': '6e7bf8e8',
}


# --------------------------------------------------------------- bundle budget


@pytest.fixture(scope='module')
def report():
    assert os.path.exists(REPORT), 'run: python deploy/build_bundle_audit.py'
    with open(REPORT, encoding='utf-8') as handle:
        return json.load(handle)


def test_measured_bundle_is_under_the_vercel_limit(report):
    after = report['after']['measured_packages_plus_upload_mb']
    assert after < LIMIT_MB, f'{after} MB exceeds the {LIMIT_MB} MB function limit'
    assert after < TARGET_MB, f'{after} MB is above the preferred {TARGET_MB} MB target'
    assert report['acceptance']['below_500_mb'] is True


def test_report_states_that_no_vercel_build_was_run(report):
    """The honesty check: a measured estimate is not a deployment."""
    assert report['build_status'].startswith('NOT RUN')


def test_production_requirements_stay_small_and_complete():
    lines = [line.strip() for line in
             open(os.path.join(ROOT, 'requirements.txt'), encoding='utf-8')
             if line.strip() and not line.strip().startswith('#')]
    banned = ('matplotlib', 'seaborn', 'playwright', 'locust', 'psutil', 'openpyxl', 'shap',
              'tensorflow', 'torch', 'geopandas', 'fiona', 'rasterio', 'jupyter')
    offenders = [line for line in lines if line.split('==')[0].split('[')[0].lower() in banned]
    assert not offenders, f'research/GIS packages leaked into production: {offenders}'
    assert any(line.startswith('xgboost-cpu') for line in lines), (
        'the GPU-capable xgboost wheel is 191.8 MB and pulls nvidia-nccl')
    assert not any(line.startswith('xgboost==') for line in lines), (
        'xgboost and xgboost-cpu must never both be installed')


def test_every_third_party_import_of_the_app_is_declared():
    """A missing runtime dependency shows up as a 500 on Vercel, not at import time locally."""
    local = {name[:-3] for name in os.listdir(ROOT) if name.endswith('.py')}
    stdlib = set(sys.stdlib_module_names)
    seen, stack, third = set(), ['app'], set()
    while stack:
        module = stack.pop()
        if module in seen or module not in local:
            continue
        seen.add(module)
        tree = ast.parse(open(os.path.join(ROOT, module + '.py'), encoding='utf-8').read())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name.split('.')[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module.split('.')[0]]
            for name in names:
                if name in stdlib or name in local or name.startswith('_'):
                    continue
                third.add(name)
                stack.append(name)

    declared = set()
    for line in open(os.path.join(ROOT, 'requirements.txt'), encoding='utf-8'):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        declared.add(line.split('==')[0].split('>')[0].split('[')[0].strip().lower())
    aliases = {'sklearn': 'scikit-learn', 'shapefile': 'pyshp', 'psycopg': 'psycopg',
               'sentry_sdk': 'sentry-sdk', 'werkzeug': 'flask-managed',
               'jinja2': 'flask-managed', 'click': 'flask-managed',
               'itsdangerous': 'flask-managed', 'markupsafe': 'flask-managed'}
    missing = sorted({name for name in third
                      if aliases.get(name, name.lower()) not in declared
                      and name not in ('werkzeug', 'jinja2', 'click', 'itsdangerous',
                                       'markupsafe', 'blinker')})
    assert not missing, f'imported at runtime but not in requirements.txt: {missing}'


def test_runtime_artifacts_are_never_excluded_from_the_function():
    import fnmatch

    config = json.load(open(os.path.join(ROOT, 'vercel.json'), encoding='utf-8'))
    patterns = [p.strip() for p in
                config['functions']['app.py']['excludeFiles'].strip('{}').split(',')]
    required = ['models/flood_model.pkl', 'models/scaler.save', 'models/model_meta.json',
                'data/dated/decision_policy.json', 'data/dated/state_profiles.json',
                'data/hydrobasins/station_upstream_basins.json', 'templates/index.html',
                'static/js/main.js']
    clashes = [(path, pattern) for path in required for pattern in patterns
               if fnmatch.fnmatch(path, pattern.replace('**', '*'))]
    assert not clashes, f'the function would lose required artifacts: {clashes}'


# ------------------------------------------------------------- locked artifacts


def test_production_model_and_policy_are_unchanged():
    for relative, prefix in LOCKED.items():
        digest = subprocess.run(['git', 'hash-object', relative], cwd=ROOT, capture_output=True,
                                text=True).stdout.strip()
        assert digest.startswith(prefix), f'{relative} changed: {digest[:16]}'
    policy = hashlib.sha256(
        open(os.path.join(ROOT, 'data/dated/decision_policy.json'), 'rb').read()).hexdigest()
    assert policy.startswith('71cda69c'), f'decision policy changed: {policy[:16]}'
    meta = json.load(open(os.path.join(ROOT, 'models/model_meta.json'), encoding='utf-8'))
    assert len(meta['features_sequence']) == 10, 'the 10 production features must not change'


def test_python_runtime_is_pinned():
    content = open(os.path.join(ROOT, '.python-version'), encoding='utf-8').read().strip()
    assert content in ('3.12', '3.12.x'), f'unexpected runtime pin: {content!r}'
    assert all(len(part) <= 2 for part in content.split('.')[:2])


# ------------------------------------------------------- serverless compatibility


def test_production_refuses_to_boot_without_a_database_url():
    script = ("import os\n"
              "os.environ.update(APP_ENV='production', SECRET_KEY='k' * 48)\n"
              "os.environ.pop('DATABASE_URL', None)\n"
              "import db\n"
              "print('STARTED')\n")
    result = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True,
                            text=True, timeout=180)
    assert result.returncode != 0, 'a silent SQLite fallback would lose data on Vercel'
    assert 'DATABASE_URL' in result.stderr
    assert 'STARTED' not in result.stdout


def test_production_refuses_to_generate_a_secret_key():
    script = ("import os\n"
              "os.environ.update(APP_ENV='production',\n"
              "                  DATABASE_URL='postgresql://u:p@127.0.0.1:5432/t')\n"
              "os.environ.pop('SECRET_KEY', None)\n"
              "import app\n"
              "print('STARTED')\n")
    result = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True,
                            text=True, timeout=180)
    assert result.returncode != 0, 'a per-cold-start key would invalidate every session'
    assert 'SECRET_KEY' in result.stderr
    assert 'STARTED' not in result.stdout


def test_read_only_checkout_falls_back_to_a_temp_database(monkeypatch):
    """A read-only checkout must still run locally, but never in production."""
    import db as db_module

    monkeypatch.delenv('DATABASE_PATH', raising=False)
    monkeypatch.setattr(db_module, 'IS_PRODUCTION', False)
    monkeypatch.setattr(db_module, '_writable', lambda path: False)
    fallback = db_module._resolve_sqlite_path()
    assert fallback == os.path.join(tempfile.gettempdir(), 'flood_prediction.db')

    # the same read-only filesystem in production is a hard error, not a silent temp database
    monkeypatch.setattr(db_module, 'IS_PRODUCTION', True)
    with pytest.raises(RuntimeError, match='DATABASE_URL'):
        db_module._resolve_sqlite_path()


def test_serverless_safety_reports_the_real_state():
    import db as db_module

    assert db_module.serverless_safe() is True, 'SQLite keeps working for local development'


# ---------------------------------------------------------------- documentation


def test_deployment_documentation_exists_and_is_honest():
    path = os.path.join(ROOT, 'deploy', 'VERCEL_DEPLOYMENT.md')
    text = open(path, encoding='utf-8').read()
    assert '919.60' in text
    assert 'NOT TESTED' in text, 'the unrun Vercel build must be labelled, not implied'
    for variable in ('SECRET_KEY', 'DATABASE_URL', 'APP_ENV'):
        assert variable in text
    assert 'xgboost-cpu' in text


def test_restricted_data_is_ignored_and_not_tracked():
    """GADM/HydroBASINS vectors must never enter a release or a Vercel upload."""
    ignore = open(os.path.join(ROOT, '.vercelignore'), encoding='utf-8').read()
    for marker in ('data/atlas/', 'data/geo/', 'data/hydrobasins/*.shp'):
        assert marker in ignore
    if not os.path.isdir(os.path.join(ROOT, '.git')):
        pytest.skip('not a git checkout')
    tracked = subprocess.run(['git', 'ls-files', 'data/geo', 'data/atlas',
                              'data/hydrobasins'], cwd=ROOT, capture_output=True,
                             text=True).stdout.split('\n')
    tracked = [name for name in tracked if name]
    for name in tracked:
        assert not name.endswith(('.shp', '.dbf', '.shx', '.prj')), f'{name} is restricted'
        assert 'india_admin_hierarchy' not in name
