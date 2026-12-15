"""Database access layer: SQLite by default, PostgreSQL when DATABASE_URL is set.

The application talks raw SQL with ``?`` placeholders. This module keeps that
SQL portable: for PostgreSQL the placeholders are translated to ``%s`` and rows
come back as dictionaries, so ``row['User_ID']`` keeps working everywhere.

Two things that differ subtly between the engines live here rather than in call sites:

* placeholder translation skips quoted text, so a literal ``?`` inside a string or an
  identifier can never be rewritten into a bind parameter;
* ``insert_id`` returns the new row id on both backends (psycopg only reports one when the
  statement carries ``RETURNING``, which is why a bare ``lastrowid`` silently returned None
  on PostgreSQL).
"""
import os
import re
import sqlite3
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_SQLITE_PATH = os.path.join(BASE_DIR, 'data', 'flood_prediction.db')
DATABASE_URL = (os.environ.get('DATABASE_URL') or '').strip()
IS_POSTGRES = DATABASE_URL.startswith(('postgres://', 'postgresql://'))

APP_ENV = (os.environ.get('APP_ENV') or os.environ.get('FLASK_ENV') or 'development').lower()
IS_PRODUCTION = APP_ENV in ('production', 'prod')
# Serverless platforms (Vercel and friends) mark themselves here and have a read-only
# filesystem apart from /tmp.
ON_SERVERLESS = bool(os.environ.get('VERCEL') or os.environ.get('AWS_LAMBDA_FUNCTION_NAME')
                     or os.environ.get('VERCEL_ENV'))


def _writable(path):
    """True when this process could create the file: the deployment FS may be read-only."""
    directory = os.path.dirname(path) or '.'
    try:
        if os.path.exists(path):
            return os.access(path, os.W_OK)
        return os.access(directory, os.W_OK)
    except OSError:
        return False


class DatabaseUnavailable(RuntimeError):
    """Raised when production has no persistent database configured.

    Import must never raise: Vercel imports the module while building the function, and an
    import-time failure shows up there as an opaque deployment failure. The contract is instead
    "the app boots, /readyz says the database is down, and database routes answer 503".
    """


def _resolve_sqlite_path():
    """Pick a SQLite file that can actually be written, or fail loudly.

    Production must use PostgreSQL: a serverless filesystem is read-only and ephemeral, so an
    SQLite fallback would silently lose every registration, prediction and alert on each cold
    start. Outside production a read-only checkout falls back to the temp directory so local
    runs and hermetic tests keep working.
    """
    requested = os.environ.get('DATABASE_PATH')
    if requested:
        if not _writable(requested):
            raise RuntimeError(
                f'DATABASE_PATH={requested!r} is not writable. Point it at a writable file '
                'or unset it.')
        return requested
    if _writable(DEFAULT_SQLITE_PATH):
        return DEFAULT_SQLITE_PATH
    fallback = os.path.join(tempfile.gettempdir(), 'flood_prediction.db')
    print(f'WARNING: {DEFAULT_SQLITE_PATH} is not writable; using {fallback} instead. '
          'Data will not persist.', file=sys.stderr)
    return fallback


# Import must never raise: Vercel imports this module while building the function, so an
# exception here is reported as an opaque deployment failure. Missing configuration is instead
# carried as state, answered honestly by /readyz, and every database call refuses to invent a
# throwaway store.
DATABASE_READY = bool(IS_POSTGRES)
DATABASE_REASON = None
if IS_POSTGRES:
    DATABASE_PATH = os.path.join(tempfile.gettempdir(), 'flood_prediction.db')
elif IS_PRODUCTION or ON_SERVERLESS:
    DATABASE_READY = False
    DATABASE_REASON = (
        'DATABASE_URL is not set. A serverless filesystem is read-only and ephemeral, so '
        'SQLite cannot persist users, predictions or alerts. Set DATABASE_URL to a '
        'PostgreSQL connection string (see deploy/VERCEL_DEPLOYMENT.md).')
    DATABASE_PATH = os.path.join(tempfile.gettempdir(), 'flood_prediction.db')
    print(f'WARNING: {DATABASE_REASON}', file=sys.stderr)
else:
    # Local development and tests: SQLite on a writable filesystem is a real database.
    DATABASE_READY = True
    DATABASE_PATH = _resolve_sqlite_path()


_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"", re.S)


def _translate(sql):
    """Convert sqlite-style placeholders to the psycopg style, outside quoted text."""
    if '?' not in sql:
        return sql
    parts, last = [], 0
    for match in _QUOTED.finditer(sql):
        parts.append(sql[last:match.start()].replace('?', '%s'))
        parts.append(match.group(0))  # quoted text is copied verbatim
        last = match.end()
    parts.append(sql[last:].replace('?', '%s'))
    return ''.join(parts)


def backend_name():
    return 'postgresql' if IS_POSTGRES else 'sqlite'


def serverless_safe():
    """True when the configured backend can persist data on a read-only, ephemeral host."""
    return DATABASE_READY


def health_reason():
    """Why the database is unavailable, or None when it is fine."""
    return None if DATABASE_READY else DATABASE_REASON


def insert_id(connection, sql, params, column='User_ID'):
    """Insert one row and return its new integer id on either backend.

    PostgreSQL only reports a generated id through ``RETURNING``; SQLite reports it as
    ``lastrowid``. Call sites should never have to know which engine they run on.
    """
    if IS_POSTGRES:
        row = connection.execute(f'{sql} RETURNING {column}', params).fetchone()
        if row is None:
            return None
        try:
            return row[column]
        except (KeyError, IndexError, TypeError):
            return next(iter(dict(row).values()), None)
    return connection.execute(sql, params).lastrowid


def health(connection=None, timeout=5.0):
    """One cheap round trip used by the readiness probe; False when nothing is configured."""
    if not DATABASE_READY and connection is None:
        return False
    own = connection is None
    try:
        connection = connection or connect(timeout=timeout)
        row = connection.execute('SELECT 1 AS ok').fetchone()
        value = None
        if row is not None:
            try:
                value = row['ok']
            except (KeyError, IndexError, TypeError):
                value = list(row)[0] if row else None
        return int(value) == 1
    finally:
        if own and connection is not None:
            close_quietly(connection)


def close_quietly(connection):
    """Close without raising: a teardown must never mask the original error."""
    if connection is None:
        return
    try:
        connection.close()
    except Exception:
        pass


class CaseInsensitiveRow(dict):
    """A row readable with either the SQL casing or the folded PostgreSQL casing.

    PostgreSQL folds unquoted identifiers to lower case, so ``SELECT User_ID, Password FROM
    users`` comes back as ``user_id`` / ``password``. The application indexes rows with the
    source casing (``row['Password']``), which SQLite's Row preserves - and that mismatch crashed
    the first production login with ``KeyError: 'Password'``. Resolving both spellings here fixes
    every call site at once instead of editing hundreds of queries.
    """

    __slots__ = ()

    def _folded(self, key):
        folded = str(key).lower()
        for name in dict.keys(self):
            if name.lower() == folded:
                return name
        return None

    def __getitem__(self, key):
        # sqlite3.Row also supports positional access ('SELECT COUNT(*) ...')[0], which the app
        # uses for aggregates; keep that working on PostgreSQL.
        if isinstance(key, int):
            return list(dict.values(self))[key]
        try:
            return dict.__getitem__(self, key)
        except KeyError:
            actual = self._folded(key)
            if actual is None:
                raise
            return dict.__getitem__(self, actual)

    def get(self, key, default=None):
        try:
            return self[key]
        except (KeyError, IndexError):
            return default

    def __contains__(self, key):
        if dict.__contains__(self, key):
            return True
        return self._folded(key) is not None


def _case_insensitive_row_factory(cursor):
    """psycopg row factory: same mapping type, tolerant of identifier folding.

    psycopg calls this for every statement, including INSERT/UPDATE where there is no result
    set and ``cursor.description`` is None. Iterating that None raised
    "'NoneType' object is not iterable" on every write in production (registration tokens, alert
    subscriptions). With no columns, the raw tuple is returned unchanged.
    """
    description = getattr(cursor, 'description', None)
    if not description:
        return lambda values: values

    names = [column.name for column in description]

    def make_row(values):
        return CaseInsensitiveRow(zip(names, values))

    return make_row


class _PostgresCursor:
    """Cursor wrapper that translates placeholders before execution."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=()):
        self._cursor.execute(_translate(sql), params)
        return self

    def executemany(self, sql, params_seq):
        self._cursor.executemany(_translate(sql), params_seq)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    @property
    def rowcount(self):
        return self._cursor.rowcount


class _PostgresConnection:
    """Thin adapter so psycopg connections look like sqlite3 connections."""

    def __init__(self, connection):
        self._connection = connection

    def execute(self, sql, params=()):
        cursor = self._connection.cursor()
        cursor.execute(_translate(sql), params)
        return cursor

    def cursor(self):
        return _PostgresCursor(self._connection.cursor())

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def connect(timeout=10.0):
    """Open a database connection for whichever backend is configured."""
    if not DATABASE_READY:
        raise DatabaseUnavailable(DATABASE_REASON or 'no database is configured')
    if IS_POSTGRES:
        import psycopg
        return _PostgresConnection(psycopg.connect(
            DATABASE_URL, row_factory=_case_insensitive_row_factory,
            connect_timeout=int(timeout)))

    connection = sqlite3.connect(DATABASE_PATH, timeout=timeout)
    connection.execute('PRAGMA busy_timeout=5000;')
    # SQLite ignores declared foreign keys unless this is switched on per connection.
    connection.execute('PRAGMA foreign_keys=ON;')
    connection.execute('PRAGMA journal_mode=WAL;')
    connection.execute('PRAGMA synchronous=NORMAL;')
    connection.row_factory = sqlite3.Row
    return connection


def _sqlite_columns(connection, table):
    rows = connection.execute(f'PRAGMA table_info({table})').fetchall()
    return {row[1] for row in rows}


def base_tables_present(connection):
    """True when the application's own tables exist on this connection."""
    if IS_POSTGRES:
        row = connection.execute(
            "SELECT to_regclass('public.users') AS present").fetchone()
        value = None
        if row is not None:
            try:
                value = row['present']
            except (KeyError, IndexError, TypeError):
                value = list(row)[0] if row else None
        return value is not None
    row = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
    return row is not None


def ensure_schema(connection=None):
    """Create the whole schema if needed, idempotently, on either backend.

    A fresh managed PostgreSQL database has no tables at all, so this must run before the auth
    queries do their first ``SELECT ... FROM users``. Every statement is ``IF NOT EXISTS``; no
    DROP, no data rewrite, so it is safe to call on every cold start and safe under concurrent
    invocations (PostgreSQL serialises the redundant CREATEs; the UNIQUE(Email) constraint is
    what actually prevents duplicate accounts).

    A no-op when no database is configured, so importing the app on a build machine stays safe.
    """
    if not DATABASE_READY:
        return
    own_connection = connection is None
    connection = connection or connect()
    try:
        # PostgreSQL's CREATE TABLE IF NOT EXISTS is not fully race-free: two cold starts can
        # both miss the catalog row and then collide on pg_type (UniqueViolation on
        # pg_type_typname_nsp_index, observed in production on the first deployment). A
        # transaction-scoped advisory lock makes concurrent bootstraps take turns; the lock is
        # released automatically when this transaction commits or rolls back.
        if IS_POSTGRES:
            connection.execute("SELECT pg_advisory_xact_lock(hashtext('risingwaters_schema'))")

        # The base tables live in db_setup (shared with the CLI setup script). The import is
        # deferred because db_setup imports this module.
        import db_setup
        db_setup.create_schema(connection)

        if IS_POSTGRES:
            connection.execute(
                'ALTER TABLE users ADD COLUMN IF NOT EXISTS Email_Verified SMALLINT NOT NULL DEFAULT 0')
        else:
            if 'Email_Verified' not in _sqlite_columns(connection, 'users'):
                connection.execute(
                    'ALTER TABLE users ADD COLUMN Email_Verified INTEGER NOT NULL DEFAULT 0')

        id_column = 'SERIAL PRIMARY KEY' if IS_POSTGRES else 'INTEGER PRIMARY KEY AUTOINCREMENT'
        timestamp = 'TIMESTAMPTZ DEFAULT NOW()' if IS_POSTGRES else 'DATETIME DEFAULT CURRENT_TIMESTAMP'
        plain_timestamp = 'TIMESTAMPTZ' if IS_POSTGRES else 'DATETIME'
        connection.execute(f'''
            CREATE TABLE IF NOT EXISTS auth_tokens (
                Token_ID {id_column},
                User_ID INTEGER NOT NULL,
                Token_Hash TEXT NOT NULL UNIQUE,
                Purpose TEXT NOT NULL,
                Expires_At {timestamp},
                Used_At {plain_timestamp},
                Created_At {timestamp},
                FOREIGN KEY (User_ID) REFERENCES users(User_ID) ON DELETE CASCADE
            )
        ''')
        connection.execute(
            'CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens(User_ID);')
        connection.execute(f'''
            CREATE TABLE IF NOT EXISTS alert_subscriptions (
                Alert_ID {id_column},
                User_ID INTEGER NOT NULL,
                State TEXT NOT NULL,
                Min_Band TEXT NOT NULL DEFAULT 'watch',
                Last_Sent_On TEXT,
                Created_At {timestamp},
                UNIQUE (User_ID, State),
                FOREIGN KEY (User_ID) REFERENCES users(User_ID) ON DELETE CASCADE
            )
        ''')
        connection.execute(
            'CREATE INDEX IF NOT EXISTS idx_alert_subscriptions_state ON alert_subscriptions(State);')
        connection.commit()
    except Exception as error:
        # A concurrent creator may have won the race between the lock check and the DDL. If the
        # tables exist now, the bootstrap has effectively succeeded - do not report a failure.
        try:
            connection.rollback()
        except Exception:
            pass
        if base_tables_present(connection):
            return
        raise error
    finally:
        if own_connection:
            connection.close()


def schema_status():
    """(ok, detail) describing whether the application tables exist - used by /readyz."""
    if not DATABASE_READY:
        return False, DATABASE_REASON or 'no database is configured'
    connection = None
    try:
        connection = connect()
        if base_tables_present(connection):
            return True, None
        return False, 'the database is reachable but the schema is missing'
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'
    finally:
        close_quietly(connection)
