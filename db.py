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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_SQLITE_PATH = os.path.join(BASE_DIR, 'data', 'flood_prediction.db')
DATABASE_PATH = os.environ.get('DATABASE_PATH') or DEFAULT_SQLITE_PATH
DATABASE_URL = (os.environ.get('DATABASE_URL') or '').strip()
IS_POSTGRES = DATABASE_URL.startswith(('postgres://', 'postgresql://'))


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
    """One cheap round trip used by the readiness probe."""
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
    if IS_POSTGRES:
        import psycopg
        from psycopg.rows import dict_row
        return _PostgresConnection(psycopg.connect(
            DATABASE_URL, row_factory=dict_row, connect_timeout=int(timeout)))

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


def ensure_schema(connection=None):
    """Create the auth tables and columns added after the original schema.

    Safe to run repeatedly and on both backends.
    """
    own_connection = connection is None
    connection = connection or connect()
    try:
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
    finally:
        if own_connection:
            connection.close()
