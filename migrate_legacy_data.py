"""Copy the legacy SQLite application data into the configured database.

The app ran on a local SQLite file (data/flood_prediction.db) before the PostgreSQL move. That
file holds the real accounts and the real prediction history; a fresh managed database starts
empty, so it has to be carried over explicitly.

Usage:
    # dry run: show what would be copied, write nothing
    python migrate_legacy_data.py --sqlite data/flood_prediction.db --database-url "$DATABASE_URL"

    # copy
    python migrate_legacy_data.py --sqlite data/flood_prediction.db --database-url "$DATABASE_URL" --apply

Safety:
* dry run is the default; nothing is written without --apply;
* rows already present are skipped, so it can be run twice without duplicating anything;
* imported ids are shifted by a FIXED offset (ID_OFFSET) so they cannot collide with rows an
  existing account already owns; the offset is a constant, so a re-run recomputes the same ids
  and stays idempotent;
* users are matched by email: an account that already exists in the target keeps its id, and
  every imported prediction or weather row is re-pointed at the account the target actually
  has, so no foreign key is left dangling;
* a row whose primary key still collides is NEVER dropped silently: conflicts are counted and
  reported;
* a single transaction: a failure leaves the target untouched;
* everything is set-based: presence keys are read once per table and rows go in chunked
  multi-row INSERTs, because a row-at-a-time loop over a serverless database is hundreds of
  network round-trips and times the function out.
"""
import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db as database  # noqa: E402
import db_setup  # noqa: E402

CODE_VERSION = 'legacy-import-v12'

# Fixed, deterministic shift for imported primary keys. Large enough to clear any realistic
# serial-assigned id, constant so a re-run maps every row to the same id it inserted before.
ID_OFFSET = 1000

# rows per multi-row INSERT: keeps the bound-parameter count far below the protocol limit
CHUNK = 400

# order matters: parents before children (foreign keys)
TABLES = (
    'users',
    'weather_data',
    'predictions',
    'alert_subscriptions',
)

# natural key used to skip rows that are already there, on top of the primary key
NATURAL_KEYS = {
    'users': ('Email',),
    'weather_data': ('Weather_Data_ID',),
    'predictions': ('Prediction_ID',),
    'alert_subscriptions': ('User_ID', 'State'),
}

PRIMARY_KEYS = {
    'users': 'User_ID',
    'weather_data': 'Weather_Data_ID',
    'predictions': 'Prediction_ID',
    'alert_subscriptions': 'Alert_ID',
}


def open_target(url):
    """Return (connection, is_postgres) for a sqlite path, a sqlite:/// URL or a postgres URL."""
    if url.startswith(('postgres://', 'postgresql://')):
        import psycopg
        return psycopg.connect(url), True
    path = url[7:] if url.startswith('sqlite:///') else url
    return sqlite3.connect(path), False


def target_columns(connection, is_postgres, table):
    """Column names present in the target table, lower-cased for matching.

    PostgreSQL folds unquoted identifiers to lower case, so information_schema reports
    ``user_id`` where the legacy SQLite schema says ``User_ID``. The legacy names are still used
    verbatim in the INSERT - PostgreSQL resolves them exactly like the app's own inserts do -
    only the presence check must ignore case. Getting this wrong made the first production run
    report every column as missing and abort with "ValueError: 'Email' is not in list".
    """
    if is_postgres:
        rows = connection.execute(
            'SELECT column_name FROM information_schema.columns WHERE table_name = %s',
            (table,)).fetchall()
        if not rows:
            listing = connection.execute(
                "SELECT table_schema, table_name FROM information_schema.tables"
                " WHERE table_schema NOT IN ('pg_catalog', 'information_schema') LIMIT 12"
            ).fetchall()
            raise RuntimeError(
                f'table {table!r} not visible to information_schema; user tables: {listing}')
        return {str(r[0]).lower() for r in rows}
    return {str(r[1]).lower() for r in connection.execute(f'PRAGMA table_info({table})')}


def fetch_source(source, table):
    columns = [r[1] for r in source.execute(f'PRAGMA table_info({table})')]
    rows = source.execute(f'SELECT * FROM {table}').fetchall()
    return columns, rows


def _normalise(value):
    return value.lower() if isinstance(value, str) else value


def existing_keys(connection, table):
    """Every natural key already in the target, fetched in ONE query and normalised.

    The set is what the row loop checks membership against; per-row SELECTs would cost one
    network round-trip per row and time a serverless function out.
    """
    key = NATURAL_KEYS[table]
    rows = connection.execute(f'SELECT {", ".join(key)} FROM {table}').fetchall()
    if len(key) == 1:
        return {_normalise(r[0]) for r in rows}
    return {tuple(_normalise(v) for v in r) for r in rows}


def insert_rows(connection, is_postgres, table, columns, rows):
    """Insert rows in chunked multi-row statements; return how many actually landed.

    ON CONFLICT DO NOTHING / INSERT OR IGNORE keeps a re-run harmless, and the returned count
    (RETURNING 1 on PostgreSQL, total_changes on SQLite) is what exposes silent key conflicts.
    """
    inserted = 0
    row_placeholder = '(' + ', '.join('%s' if is_postgres else '?' for _ in columns) + ')'
    for start in range(0, len(rows), CHUNK):
        chunk = rows[start:start + CHUNK]
        values_clause = ', '.join([row_placeholder] * len(chunk))
        sql = f'INSERT INTO {table} ({", ".join(columns)}) VALUES {values_clause}'
        flat = [v for row in chunk for v in row]
        if is_postgres:
            sql += ' ON CONFLICT DO NOTHING RETURNING 1'
            inserted += len(connection.execute(sql, flat).fetchall())
        else:
            sql = sql.replace('INSERT INTO', 'INSERT OR IGNORE INTO', 1)
            before = connection.total_changes
            connection.execute(sql, flat)
            inserted += connection.total_changes - before
    return inserted


def reset_sequence(connection, table, column):
    """Move the sequence past the highest copied id so the next insert does not collide."""
    connection.execute(
        'SELECT setval(pg_get_serial_sequence(%s, %s),'
        ' COALESCE((SELECT MAX(' + column + ') FROM ' + table + '), 1))',
        (table.lower(), column.lower()))


def purge_test_accounts(connection, is_postgres, prefix='qa.', out=print):
    """Remove the automated QA accounts and everything they own.

    The live end-to-end checks registered qa.* accounts on production; they are test records,
    not real users. Children go first (predictions reference weather_data and users), then the
    accounts, so no orphaned rows survive and the legacy ids can be imported unchanged.
    """
    marker = '%s' if is_postgres else '?'
    statements = (
        ('auth_tokens',
         f'DELETE FROM auth_tokens WHERE User_ID IN'
         f' (SELECT User_ID FROM users WHERE lower(Email) LIKE {marker})'),
        ('alert_subscriptions',
         f'DELETE FROM alert_subscriptions WHERE User_ID IN'
         f' (SELECT User_ID FROM users WHERE lower(Email) LIKE {marker})'),
        ('predictions',
         f'DELETE FROM predictions WHERE User_ID IN'
         f' (SELECT User_ID FROM users WHERE lower(Email) LIKE {marker})'),
        ('weather_data',
         f'DELETE FROM weather_data WHERE User_ID IN'
         f' (SELECT User_ID FROM users WHERE lower(Email) LIKE {marker})'),
        ('users', f'DELETE FROM users WHERE lower(Email) LIKE {marker}'),
    )
    counts = {}
    for name, sql in statements:
        cursor = connection.execute(sql, (prefix + '%',))
        affected = cursor.rowcount
        counts[name] = affected if affected is not None and affected > 0 else 0
        out(f'  purged {counts[name]:>5} row(s) from {name}')
    connection.commit()
    return counts


def _shift(value):
    return value + ID_OFFSET if isinstance(value, int) else value


def migrate(sqlite_path, target_url, apply=False, out=print, connection=None, is_postgres=None):
    """Copy the legacy rows into the target.

    ``connection``/``is_postgres`` let a caller supply the live application connection so the
    migration is guaranteed to run against exactly the database the app reads and writes -
    never a similarly-named branch reached through a different environment variable.
    """
    try:
        source = sqlite3.connect(f'file:{sqlite_path}?mode=ro', uri=True)
        source.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
    except sqlite3.Error:
        # read-only URI mode needs a writable temp dir for the journal on some hosts
        source = sqlite3.connect(sqlite_path)
    target_exists = (target_url.startswith(('postgres://', 'postgresql://'))
                     or os.path.exists(target_url[7:] if target_url.startswith('sqlite:///')
                                       else target_url))

    # A dry run against a sqlite file that does not exist yet must not create it just to
    # report that every row would be inserted. A caller-supplied connection always exists.
    if connection is None and not apply and not target_exists:
        out(f'{"table":<22}{"source":>8}{"to copy":>9}{"present":>9}{"inserted":>10}')
        for table in TABLES:
            _columns, rows = fetch_source(source, table)
            out(f'{table:<22}{len(rows):>8}{len(rows):>9}{0:>9}{"(dry run)":>10}')
        out('')
        out('dry run: target does not exist yet; every row would be inserted.')
        source.close()
        return {'source': 0, 'copy': 0, 'present': 0, 'inserted': 0, 'conflicts': 0}

    if connection is not None:
        target, is_pg, owns_target = connection, bool(is_postgres), False
    else:
        target, is_pg = open_target(target_url)
        owns_target = True
    if is_pg:
        probe = target.execute(
            'SELECT current_schema(), current_database(), current_user').fetchone()
        out(f'connected: schema={probe[0]} db={probe[1]} user={probe[2]}')

    # create_schema picks its dialect from the module flag; ensure_schema creates the remaining
    # tables (auth_tokens, alert_subscriptions) and is a no-op unless DATABASE_READY is set.
    previous = (database.IS_POSTGRES, database.DATABASE_READY)
    database.IS_POSTGRES, database.DATABASE_READY = is_pg, True
    try:
        database.ensure_schema(target)
        if is_pg:
            out(f'after ensure_schema: base_tables_present={database.base_tables_present(target)}')
    finally:
        database.IS_POSTGRES, database.DATABASE_READY = previous

    # Accounts are matched by email: an email the target already has keeps its existing id, and
    # everything the legacy data says about that user is re-pointed at the surviving account.
    user_id_by_email = {}
    for row in target.execute('SELECT User_ID, Email FROM users').fetchall():
        user_id_by_email[str(row[1]).lower()] = row[0]

    user_columns, user_rows = fetch_source(source, 'users')
    uid_index = user_columns.index('User_ID')
    email_index = user_columns.index('Email')
    email_of_legacy_uid = {r[uid_index]: r[email_index] for r in user_rows}

    def target_user_id(legacy_uid):
        email = email_of_legacy_uid.get(legacy_uid)
        if email is None:
            return None
        return user_id_by_email.get(str(email).lower())

    keys = {table: existing_keys(target, table) for table in TABLES}
    plan = []
    for table in TABLES:
        columns, rows = fetch_source(source, table)
        available = target_columns(target, is_pg, table)
        usable = [c for c in columns if c.lower() in available]
        usable_indexes = [columns.index(c) for c in usable]
        missing = [c for c in columns if c.lower() not in available]
        if missing:
            out(f'  ! {table}: target has no column(s) {missing}; they are left empty')

        pk_index = columns.index(PRIMARY_KEYS[table]) if PRIMARY_KEYS[table] in columns else None
        uid_index_t = columns.index('User_ID') if 'User_ID' in columns else None
        weather_index = (columns.index('Weather_Data_ID')
                         if 'Weather_Data_ID' in columns else None)

        present_count, insertable = 0, []
        for row in rows:
            values = list(row)
            if table == 'users':
                email = str(values[email_index]).lower()
                if email in user_id_by_email:
                    present_count += 1  # the account already exists; its id stays
                    continue
                if pk_index is not None:
                    values[pk_index] = _shift(values[pk_index])
                user_id_by_email[email] = values[pk_index]
            else:
                if uid_index_t is not None:
                    mapped = target_user_id(values[uid_index_t])
                    if mapped is None:
                        out(f'  ! {table}: skipped one row whose user is missing from the '
                            f'legacy accounts (User_ID={values[uid_index_t]!r})')
                        continue
                    values[uid_index_t] = mapped
                if pk_index is not None:
                    values[pk_index] = _shift(values[pk_index])
                if table == 'predictions' and weather_index is not None:
                    values[weather_index] = _shift(values[weather_index])
                key = NATURAL_KEYS[table]
                key_indexes = [columns.index(k) for k in key]
                # existing_keys() stores scalars for single-column keys; match that shape or a
                # tuple like (1001,) never matches the scalar set and every row looks new
                if len(key) == 1:
                    value = _normalise(values[key_indexes[0]])
                else:
                    value = tuple(_normalise(values[i]) for i in key_indexes)
                if value in keys[table]:
                    present_count += 1
                    continue
            insertable.append(values)
        plan.append((table, usable, usable_indexes, insertable, present_count, len(rows)))

    out(f'{"table":<22}{"source":>8}{"to copy":>9}{"present":>9}{"inserted":>10}')
    totals = {'source': 0, 'copy': 0, 'present': 0, 'inserted': 0, 'conflicts': 0}
    for table, usable, usable_indexes, insertable, present, source_count in plan:
        totals['source'] += source_count
        totals['present'] += present
        totals['copy'] += len(insertable)

        inserted = 0
        if apply and insertable:
            shaped = [[row[i] for i in usable_indexes] for row in insertable]
            inserted = insert_rows(target, is_pg, table, usable, shaped)
            conflicts = len(insertable) - inserted
            if conflicts:
                # A primary-key collision means an existing row of another account already owns
                # this id. Never silently drop data: name it and let the operator decide.
                out(f'  ! {table}: {conflicts} row(s) skipped on a key conflict')
            totals['conflicts'] += conflicts
            if is_pg:
                reset_sequence(target, table, PRIMARY_KEYS[table])
        totals['inserted'] += inserted
        out(f'{table:<22}{source_count:>8}{len(insertable):>9}{present:>9}'
            f'{"(dry run)" if not apply else inserted:>10}')

    if apply:
        target.commit()
    source.close()
    if owns_target:
        target.close()

    verb = 'inserted' if apply else 'would insert'
    out(f'\n{verb}: {totals["copy"] if not apply else totals["inserted"]} row(s)'
        f'  (source {totals["source"]}, already present {totals["present"]},'
        f' conflicts {totals["conflicts"]})')
    if not apply:
        out('dry run: nothing was written. Re-run with --apply to copy.')
    return totals


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--sqlite', default=os.path.join('data', 'flood_prediction.db'),
                        help='legacy SQLite database (default: data/flood_prediction.db)')
    parser.add_argument('--database-url', default=os.environ.get('DATABASE_URL', ''),
                        help='target: postgres URL or a sqlite path (default: $DATABASE_URL)')
    parser.add_argument('--apply', action='store_true', help='actually write (default: dry run)')
    args = parser.parse_args(argv)

    if not os.path.exists(args.sqlite):
        parser.error(f'legacy database not found: {args.sqlite}')
    if not args.database_url:
        parser.error('no target: pass --database-url or set DATABASE_URL')

    migrate(args.sqlite, args.database_url, apply=args.apply)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
