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
import textwrap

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


def test_reduction_is_computed_local_against_local(report):
    """Local 280.3 MB must not be compared with the hosted 919.60 MB as a 'verified' cut."""
    reduction = report['reduction']
    assert reduction['basis'].startswith('local measurement before vs local measurement after')
    before, after = reduction['local_before_mb'], reduction['local_after_mb']
    assert reduction['total_mb'] == pytest.approx(before - after, abs=0.1)
    assert reduction['percent'] == pytest.approx(100 * (1 - after / before), abs=0.2)
    assert 55 <= reduction['percent'] <= 65, f"expected ~61%, got {reduction['percent']}"
    assert reduction['percent'] < 69.5, 'the old 69.5% figure compared two different quantities'
    # The hosted size is now measured with `vercel inspect`, and it is a different quantity:
    # the function bundle excludes the dependency layer that Vercel installs beside it. The
    # reduction percentage therefore stays local-against-local.
    hosted = report['hosted']
    assert hosted['reported_before_mb'] == 919.60
    assert isinstance(hosted['measured_after_mb'], (int, float))
    assert hosted['measured_after_mb'] < LIMIT_MB
    assert hosted.get('measured_by', '').startswith('vercel inspect')
    assert 'dependency layer' in hosted.get('note', ''), (
        'the report must say why 54 MB is not comparable with the 919.60 MB total-bundle figure')


def test_deployment_config_validator_passes():
    result = subprocess.run([sys.executable, 'deploy/validate_config.py'], cwd=ROOT,
                            capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    for label in ('vercel.json schema', 'entrypoint import', 'python runtime', 'vercelignore'):
        assert f'PASS  {label}' in result.stdout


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


def test_runtime_artifacts_are_never_excluded_from_the_upload():
    """Exclusions live in .vercelignore; vercel.json stays minimal (see the deployment doc)."""
    import fnmatch

    rules = [line.strip() for line in
             open(os.path.join(ROOT, '.vercelignore'), encoding='utf-8')
             if line.strip() and not line.strip().startswith('#')]
    required = ['models/flood_model.pkl', 'models/scaler.save', 'models/model_meta.json',
                'data/dated/decision_policy.json', 'data/dated/state_profiles.json',
                'data/hydrobasins/station_upstream_basins.json', 'templates/index.html',
                'static/js/main.js', 'static/css/main.css']
    clashes = [(path, rule) for path in required for rule in rules
               if fnmatch.fnmatch(path, rule)]
    assert not clashes, f'the deployment would lose required artifacts: {clashes}'

    config = json.load(open(os.path.join(ROOT, 'vercel.json'), encoding='utf-8'))
    assert 'functions' not in config, (
        'the functions block was removed after two 5-second deployment failures; keep the '
        'config minimal so a plan-specific validation error cannot break the deploy')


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


def _run(script: str, timeout: int = 180):
    result = subprocess.run([sys.executable, '-c', textwrap.dedent(script)], cwd=ROOT,
                            capture_output=True, text=True, timeout=timeout)
    return result


def test_vercel_build_import_never_raises():
    """Vercel imports this module to build the function; an exception is a failed deployment.

    This is the regression that broke the deployment five seconds after the push.
    """
    result = _run("""
        import os
        os.environ['VERCEL'] = '1'
        os.environ.pop('SECRET_KEY', None)
        os.environ.pop('DATABASE_URL', None)
        os.environ.pop('APP_ENV', None)
        import app
        import db
        print('IMPORT_OK', app.SECRET_KEY_SOURCE, db.DATABASE_READY)
        """)
    assert result.returncode == 0, result.stderr[-800:]
    assert 'IMPORT_OK' in result.stdout
    assert 'generated_ephemeral' in result.stdout, (
        'without SECRET_KEY the app must boot with an ephemeral key and warn, not crash')
    assert 'False' in result.stdout, 'without DATABASE_URL the database must report not-ready'


def test_production_without_a_database_answers_503_instead_of_writing_nowhere():
    """No silent SQLite in production: boot, say what is wrong, refuse database work."""
    result = _run("""
        import json, os
        os.environ.update(APP_ENV='production', SECRET_KEY='k' * 48, VERCEL='1')
        os.environ.pop('DATABASE_URL', None)
        import app as a, db
        a.app.config.update(TESTING=True)
        client = a.app.test_client()
        home = client.get('/')
        ready = client.get('/readyz')
        payload = ready.get_json()
        print(json.dumps({
            'home': home.status_code,
            'ready': ready.status_code,
            'db_ok': payload['components']['database']['ok'],
            'has_reason': bool(payload['components']['database'].get('reason')),
            'ready_flag': db.DATABASE_READY,
        }))
        """)
    assert result.returncode == 0, result.stderr[-800:]
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload['home'] == 200, 'public pages must still load'
    assert payload['ready'] == 503, 'readiness must fail loudly, not claim to be ready'
    assert payload['db_ok'] is False
    assert payload['has_reason'] is True
    assert payload['ready_flag'] is False


def test_database_calls_refuse_a_throwaway_store_in_production():
    import db as db_module

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(db_module, 'DATABASE_READY', False)
        monkey.setattr(db_module, 'DATABASE_REASON', 'DATABASE_URL is not set')
        with pytest.raises(db_module.DatabaseUnavailable, match='DATABASE_URL'):
            db_module.connect()
        assert db_module.health() is False
        assert 'DATABASE_URL' in db_module.health_reason()
    finally:
        monkey.undo()


def test_serverless_safety_reports_the_real_state():
    import db as db_module

    assert db_module.serverless_safe() is True, 'SQLite keeps working for local development'


# --------------------------------------------------------------- API unit contract


def test_predict_api_states_its_units():
    """`probability` is a percentage and the policy threshold is a fraction. Say so."""
    result = _run("""
        import json, os
        os.environ.setdefault('APP_ENV', 'development')
        os.environ.setdefault('SECRET_KEY', 'unit-contract-key-0123456789abcdef')
        os.environ.setdefault('DATABASE_PATH',
                              os.path.join(os.environ.get('TEMP', '/tmp'), 'units_test.db'))
        import app as a, db, db_setup
        conn = db.connect()
        db_setup.create_schema(conn)
        db.ensure_schema(conn)
        row = conn.execute('SELECT User_ID FROM users WHERE Email = ?',
                           ('u@example.com',)).fetchone()
        if row is None:
            conn.execute('INSERT INTO users (User_Name, Email, Password, Role, Email_Verified) '
                         'VALUES (?, ?, ?, ?, 1)', ('U', 'u@example.com', 'x', 'Admin'))
            conn.commit()
        uid = conn.execute('SELECT User_ID FROM users WHERE Email = ?',
                           ('u@example.com',)).fetchone()['User_ID']
        conn.close()
        a.app.config.update(TESTING=True)
        payload = {k: round(lo + (hi - lo) * 0.42, 4)
                   for k, (lo, hi) in a.INPUT_BOUNDS.items()}
        payload['State'] = 'Assam'
        payload['log_run'] = False
        with a.app.test_client() as client:
            with client.session_transaction() as session:
                session['user_id'] = uid
                session['role'] = 'Admin'
                session['email'] = 'u@example.com'
            body = client.post('/api/predict', json=payload).get_json()
        keys = ('probability', 'probability_unit', 'probability_fraction',
                'decision_threshold', 'decision_threshold_unit', 'decision_threshold_percent',
                'conformal_lower', 'conformal_upper', 'conformal_unit', 'prediction')
        print(json.dumps({k: body.get(k) for k in keys}))
        """, timeout=300)
    assert result.returncode == 0, result.stderr[-900:]
    body = json.loads(result.stdout.strip().splitlines()[-1])
    assert body['probability_unit'] == 'percent'
    assert body['decision_threshold_unit'] == 'fraction'
    assert body['conformal_unit'] == 'percent'
    assert 0.0 <= body['probability'] <= 100.0, 'a probability above 100% is a unit bug'
    assert 0.0 <= body['probability_fraction'] <= 1.0
    assert body['probability_fraction'] == pytest.approx(body['probability'] / 100, abs=0.001)
    assert body['decision_threshold'] < 1.0
    assert body['decision_threshold_percent'] == pytest.approx(
        body['decision_threshold'] * 100, abs=0.1)
    expected = int(body['probability_fraction'] > body['decision_threshold'])
    assert body['prediction'] == expected, (
        'prediction must follow fraction > threshold; 1.5% must never be read as 1.5')
    assert body['conformal_lower'] <= body['probability'] <= body['conformal_upper']


# ---------------------------------------------------------------- documentation


def test_deployment_documentation_exists_and_is_honest():
    path = os.path.join(ROOT, 'deploy', 'VERCEL_DEPLOYMENT.md')
    text = open(path, encoding='utf-8').read()
    assert '919.60' in text
    # the unrun hosted build must be labelled, never implied
    assert ('BLOCKED' in text or 'NOT TESTED' in text)
    assert 'NOT MEASURED' in text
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
