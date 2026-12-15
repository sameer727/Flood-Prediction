"""Production hardening: dialect parity, Sentry, headers/proxy, health and readiness.

Hermetic. The PostgreSQL side is exercised through the real adapter code with a fake psycopg
connection, and the import-time configuration tests run in a subprocess so the module-level
env reads (TRUST_PROXY, HSTS, APP_ENV) are genuinely re-evaluated. A live PostgreSQL binary
is not available in this environment, so no live database test is claimed.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import types

import pytest
from werkzeug.exceptions import BadRequest, NotFound, TooManyRequests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault('SECRET_KEY', 'test-secret-key-for-hardening-tests-0123456789')
os.environ['RATE_LIMIT_DISABLED'] = '1'

import app as application
import db as database
import db_setup


@pytest.fixture()
def client():
    application.app.config.update(TESTING=True)
    with application.app.test_client() as test_client:
        yield test_client


# --------------------------------------------------------------------- dialect parity


class FakePgCursor:
    def __init__(self, recorder, rows=None):
        self.recorder = recorder
        self._rows = rows or []

    def execute(self, sql, params=()):
        self.recorder.append((sql, params))
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)

    lastrowid = None
    rowcount = 0


class FakePgConnection:
    """Minimal psycopg-shaped connection: records SQL, returns dict rows."""

    def __init__(self, rows=None):
        self.recorder = []
        self._rows = rows or []

    def execute(self, sql, params=()):
        cursor = FakePgCursor(self.recorder, self._rows)
        return cursor.execute(sql, params)

    def cursor(self):
        return FakePgCursor(self.recorder, self._rows)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_placeholder_translation_skips_quoted_text():
    sql = "SELECT * FROM t WHERE a = ? AND note = 'why?' AND b = ?"
    assert database._translate(sql) == "SELECT * FROM t WHERE a = %s AND note = 'why?' AND b = %s"
    assert database._translate('SELECT 1') == 'SELECT 1'


def test_insert_id_uses_returning_on_postgres_and_lastrowid_on_sqlite(monkeypatch):
    monkeypatch.setattr(database, 'IS_POSTGRES', True)
    # wrap in the real adapter so the test also proves the placeholder rewrite happens
    raw = FakePgConnection(rows=[{'User_ID': 42}])
    connection = database._PostgresConnection(raw)
    assert database.insert_id(connection, 'INSERT INTO users (Email) VALUES (?)',
                              ('a@b.c',)) == 42
    executed = raw.recorder[0][0]
    assert 'RETURNING User_ID' in executed
    assert executed.count('%s') == 1
    assert '?' not in executed

    monkeypatch.setattr(database, 'IS_POSTGRES', False)
    import sqlite3
    sqlite_connection = sqlite3.connect(':memory:')
    sqlite_connection.execute('CREATE TABLE t (ID INTEGER PRIMARY KEY AUTOINCREMENT, x TEXT)')
    assert database.insert_id(sqlite_connection, 'INSERT INTO t (x) VALUES (?)', ('v',),
                              column='ID') == 1
    sqlite_connection.close()


def test_upsert_sql_is_valid_on_both_backends():
    sql = ('INSERT INTO alert_subscriptions (User_ID, State, Min_Band) VALUES (?, ?, ?) '
           'ON CONFLICT (User_ID, State) DO UPDATE SET Min_Band = excluded.Min_Band')
    translated = database._translate(sql)
    assert '%s' in translated and '?' not in translated
    assert 'ON CONFLICT' in translated and 'DO UPDATE' in translated

    import sqlite3
    connection = sqlite3.connect(':memory:')
    connection.execute('CREATE TABLE alert_subscriptions (User_ID INTEGER, State TEXT, '
                       'Min_Band TEXT, UNIQUE (User_ID, State))')
    for band in ('watch', 'warn'):
        connection.execute(sql, (1, 'Assam', band))
    rows = connection.execute('SELECT Min_Band FROM alert_subscriptions').fetchall()
    assert rows == [('warn',)], 'a repeat subscribe must update, not duplicate or raise'
    connection.close()


def test_schema_ddl_has_no_sqlite_only_syntax_for_postgres(monkeypatch):
    monkeypatch.setattr(database, 'IS_POSTGRES', True)
    connection = FakePgConnection()
    db_setup.create_schema(connection)
    ddl = '\n'.join(sql for sql, _params in connection.recorder)
    assert 'SERIAL PRIMARY KEY' in ddl
    assert 'TIMESTAMPTZ' in ddl
    assert 'AUTOINCREMENT' not in ddl
    assert 'DATETIME' not in ddl
    assert 'PRAGMA' not in ddl
    assert 'CREATE TABLE IF NOT EXISTS' in ddl, 'schema init must be idempotent'

    monkeypatch.setattr(database, 'IS_POSTGRES', False)
    sqlite_connection = FakePgConnection()
    monkeypatch.setattr(database, '_sqlite_columns', lambda conn, table: {'Email_Verified'})
    db_setup.create_schema(sqlite_connection)
    sqlite_ddl = '\n'.join(sql for sql, _params in sqlite_connection.recorder)
    assert 'INTEGER PRIMARY KEY AUTOINCREMENT' in sqlite_ddl
    assert 'SERIAL' not in sqlite_ddl


def test_no_sqlite_only_sql_in_the_application_source():
    """AST-free guard: scan the SQL string literals the app executes."""
    source = open(os.path.join(ROOT, 'app.py'), encoding='utf-8').read()
    tree = ast.parse(source)
    literals = [node.value for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    banned = ('INSERT OR IGNORE', 'INSERT OR REPLACE', "datetime('now')", 'AUTOINCREMENT',
              'PRAGMA ', 'last_insert_rowid')
    offenders = [(phrase, text[:60]) for text in literals for phrase in banned
                 if phrase in text]
    assert not offenders, offenders

    # the one remaining lastrowid in the app must be SQLite-only guarded
    assert 'database.insert_id(' in source
    assert not re.search(r'cursor\.lastrowid', source), (
        'lastrowid is None on psycopg3; use db.insert_id')


def test_connections_are_closed_at_teardown(client, monkeypatch):
    opened = []

    class Tracked:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

        def execute(self, *args, **kwargs):
            raise AssertionError('not used here')

    def fake_connect(timeout=10.0):
        connection = Tracked()
        opened.append(connection)
        return connection

    monkeypatch.setattr(database, 'connect', fake_connect)
    with application.app.test_request_context('/'):
        application.get_db_connection()
        application.get_db_connection()
    assert len(opened) == 2
    assert all(connection.closed for connection in opened), 'teardown must close every connection'


# ------------------------------------------------------------------------- Sentry


def _install_fake_sentry(monkeypatch, captured):
    module = types.ModuleType('sentry_sdk')

    def init(**kwargs):
        captured.update(kwargs)

    module.init = init
    integrations = types.ModuleType('sentry_sdk.integrations')
    flask_module = types.ModuleType('sentry_sdk.integrations.flask')

    class FlaskIntegration:
        pass

    flask_module.FlaskIntegration = FlaskIntegration
    integrations.flask = flask_module
    module.integrations = integrations
    monkeypatch.setitem(sys.modules, 'sentry_sdk', module)
    monkeypatch.setitem(sys.modules, 'sentry_sdk.integrations', integrations)
    monkeypatch.setitem(sys.modules, 'sentry_sdk.integrations.flask', flask_module)
    return module


def test_sentry_is_dormant_without_a_dsn(monkeypatch):
    captured = {}
    _install_fake_sentry(monkeypatch, captured)
    assert application.init_sentry(dsn='') is False
    assert captured == {}, 'no DSN must mean no initialisation at all'


def test_sentry_initialises_without_pii_when_configured(monkeypatch):
    captured = {}
    _install_fake_sentry(monkeypatch, captured)
    assert application.init_sentry(dsn='https://key@sentry.example/1',
                                   environment='staging', traces_sample_rate=0.25) is True
    assert captured['dsn'].startswith('https://')
    assert captured['send_default_pii'] is False
    assert captured['environment'] == 'staging'
    assert captured['traces_sample_rate'] == pytest.approx(0.25)
    assert captured['before_send'] is application._sentry_before_send


def test_sentry_drops_handled_4xx_and_keeps_real_failures():
    before_send = application._sentry_before_send
    for handled in (BadRequest(), NotFound(), TooManyRequests()):
        hint = {'exc_info': (type(handled), handled, None)}
        assert before_send({'event_id': '1'}, hint) is None, type(handled).__name__
    crashed = ValueError('model exploded')
    assert before_send({'event_id': '2'}, {'exc_info': (ValueError, crashed, None)}) is not None
    # a 500 response recorded in the event is still reported
    assert before_send({'event_id': '3', 'contexts': {'response': {'status_code': 500}}}, {}) \
        is not None
    assert before_send({'event_id': '4', 'contexts': {'response': {'status_code': 404}}}, {}) is None


# --------------------------------------------------------------- headers and proxy


def test_permissions_and_security_headers_present(client):
    headers = client.get('/healthz').headers
    assert headers['X-Content-Type-Options'] == 'nosniff'
    assert headers['X-Frame-Options'] == 'SAMEORIGIN'
    assert 'geolocation=(self)' in headers['Permissions-Policy']
    assert "default-src 'self'" in headers['Content-Security-Policy']


def test_hsts_and_secure_cookies_under_production_proxy_config():
    """Import-time config: ProxyFix applied and HSTS emitted when both flags are set."""
    script = (
        'import json, os\n'
        "os.environ.update(TRUST_PROXY='1', HSTS='1', SESSION_COOKIE_SECURE='1',\n"
        "                  APP_ENV='production',\n"
        "                  DATABASE_URL='postgresql://u:p@127.0.0.1:5432/test',\n"
        "                  SECRET_KEY='p' * 48)\n"
        'import app as a\n'
        'from werkzeug.middleware.proxy_fix import ProxyFix\n'
        'client = a.app.test_client()\n'
        'r = client.get("/healthz", headers={"X-Forwarded-Proto": "https"})\n'
        'print(json.dumps({\n'
        '  "proxyfix": isinstance(a.app.wsgi_app, ProxyFix),\n'
        '  "hsts": r.headers.get("Strict-Transport-Security"),\n'
        '  "secure_cookie": a.app.config["SESSION_COOKIE_SECURE"],\n'
        '  "httponly": a.app.config["SESSION_COOKIE_HTTPONLY"],\n'
        '  "samesite": a.app.config["SESSION_COOKIE_SAMESITE"],\n'
        '}))\n')
    result = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True,
                            text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-800:]
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload['proxyfix'] is True
    assert payload['hsts'] and 'max-age=' in payload['hsts']
    assert payload['secure_cookie'] is True
    assert payload['httponly'] is True
    assert payload['samesite'] == 'Lax'


def test_forwarded_proto_is_respected_by_proxyfix():
    from werkzeug.middleware.proxy_fix import ProxyFix
    from flask import Flask
    probe = Flask(__name__)

    @probe.route('/')
    def scheme():
        from flask import request
        return {'scheme': request.scheme, 'remote': request.remote_addr}

    probe.wsgi_app = ProxyFix(probe.wsgi_app, x_for=1, x_proto=1, x_host=1)
    with probe.test_client() as test_client:
        body = test_client.get('/', headers={'X-Forwarded-Proto': 'https',
                                             'X-Forwarded-For': '203.0.113.9'}).get_json()
    assert body['scheme'] == 'https'
    assert body['remote'] == '203.0.113.9'


# ------------------------------------------------------------- health and readiness


def test_healthz_is_fast_and_reports_model(client):
    body = client.get('/healthz').get_json()
    assert body['status'] == 'ok'
    assert body['model_loaded'] is True
    assert body['database_backend'] in ('sqlite', 'postgresql')


def test_readyz_is_green_when_every_dependency_is_present(client):
    response = client.get('/readyz')
    assert response.status_code == 200
    body = response.get_json()
    assert body['status'] == 'ready'
    assert body['components']['database']['ok'] is True
    assert body['components']['model']['ok'] is True
    assert body['components']['artifacts']['ok'] is True


def test_readyz_returns_503_when_the_database_is_down(client, monkeypatch):
    def broken_health(connection=None, timeout=5.0):
        raise RuntimeError('connection refused')

    monkeypatch.setattr(database, 'health', broken_health)
    response = client.get('/readyz')
    assert response.status_code == 503
    body = response.get_json()
    assert body['status'] == 'not_ready'
    assert body['components']['database']['ok'] is False
    assert 'connection refused' in body['components']['database']['error']


def test_readyz_returns_503_when_the_model_is_missing(client, monkeypatch):
    monkeypatch.setattr(application, 'model', None)
    response = client.get('/readyz')
    assert response.status_code == 503
    body = response.get_json()
    assert body['components']['model']['ok'] is False
    assert body['components']['database']['ok'] is True


def test_readyz_returns_503_when_an_artifact_is_missing(client, monkeypatch):
    monkeypatch.setenv('DECISION_POLICY_PATH', '/nonexistent/policy.json')
    response = client.get('/readyz')
    assert response.status_code == 503
    assert response.get_json()['components']['artifacts']['ok'] is False


def test_production_refuses_a_placeholder_secret_key():
    # production now also demands DATABASE_URL (SQLite cannot persist on a read-only
    # serverless filesystem), so supply one to reach the assertion this test is about
    script = ("import os\n"
              "os.environ.update(APP_ENV='production', SECRET_KEY='dev-secret',\n"
              "                  DATABASE_URL='postgresql://u:p@127.0.0.1:5432/test')\n"
              "import app\n"
              "print('STARTED')\n")
    result = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True,
                            text=True, timeout=180)
    assert result.returncode != 0
    assert 'SECRET_KEY' in result.stderr
    assert 'STARTED' not in result.stdout


def test_development_still_starts_with_a_weak_key():
    script = ("import os\n"
              "os.environ.update(APP_ENV='development', SECRET_KEY='dev')\n"
              "import app\n"
              "print('STARTED')\n")
    result = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True,
                            text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-600:]
    assert 'STARTED' in result.stdout


# ------------------------------------------------------------------- deploy surface


def test_deploy_documents_every_production_variable():
    env_example = open(os.path.join(ROOT, '.env.example'), encoding='utf-8').read()
    for name in ('DATABASE_URL', 'SECRET_KEY', 'SENTRY_DSN', 'TRUST_PROXY',
                 'SESSION_COOKIE_SECURE', 'HSTS', 'APP_ENV'):
        assert name in env_example, name
    readme = open(os.path.join(ROOT, 'deploy', 'README.md'), encoding='utf-8').read()
    assert '/readyz' in readme and '/healthz' in readme
    assert 'SENTRY_DSN' in readme
    assert 'ON CONFLICT' in readme


def test_docker_artifacts_ship_and_stay_non_root():
    dockerfile = os.path.join(ROOT, 'deploy', 'Dockerfile')
    compose = os.path.join(ROOT, 'deploy', 'docker-compose.yml')
    assert os.path.exists(dockerfile) and os.path.exists(compose)
    text = open(dockerfile, encoding='utf-8').read()
    assert 'USER appuser' in text
    assert 'HEALTHCHECK' in text and '/healthz' in text
    assert 'gunicorn' in text
    compose_text = open(compose, encoding='utf-8').read()
    assert 'postgres:16' in compose_text
    assert 'DATABASE_URL' in compose_text
    assert '/readyz' in compose_text
