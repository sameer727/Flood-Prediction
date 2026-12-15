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
* ids are preserved and PostgreSQL sequences are moved past the highest copied id, so the next
  registration or prediction does not collide;
* a row whose primary key collides with an existing row of another account is NEVER dropped
  silently: conflicts are counted and reported;
* a single transaction: a failure leaves the target untouched.
"""
import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db as database  # noqa: E402
import db_setup  # noqa: E402

CODE_VERSION = 'legacy-import-v8'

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


def already_present(connection, is_postgres, table, columns, row):
    key = NATURAL_KEYS[table]
    idx = [columns.index(k) for k in key]
    where = ' AND '.join(
        f'lower({k}) = lower(?)' if k == 'Email' else f'{k} = ?' for k in key)
    if is_postgres:
        where = where.replace('?', '%s')
    params = tuple(row[i] for i in idx)
    return connection.execute(
        f'SELECT 1 FROM {table} WHERE {where} LIMIT 1', params).fetchone() is not None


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


def migrate(sqlite_path, target_url, apply=False, out=print):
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
    # report that every row would be inserted.
    if not apply and not target_exists:
        for table in TABLES:
            columns, rows = fetch_source(source, table)
            out(f'{"table":<20}{"source":>8}{"to copy":>9}{"present":>9}{"inserted":>10}')
            out(f'{table:<20}{len(rows):>8}{len(rows):>9}{0:>9}{"(dry run)":>10}')
        out('')
        out('dry run: target does not exist yet; every row would be inserted.')
        source.close()
        return {'source': 0, 'copy': 0, 'present': 0, 'inserted': 0}

    target, is_pg = open_target(target_url)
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

    plan = []
    for table in TABLES:
        columns, rows = fetch_source(source, table)
        available = target_columns(target, is_pg, table)
        usable = [c for c in columns if c.lower() in available]
        missing = [c for c in columns if c.lower() not in available]
        if missing:
            out(f'  ! {table}: target has no column(s) {missing}; they are left empty')
        plan.append((table, usable, rows))

    out(f'{"table":<20}{"source":>8}{"to copy":>9}{"present":>9}{"inserted":>10}')
    totals = {'source': 0, 'copy': 0, 'present': 0, 'inserted': 0, 'conflicts': 0}
    for table, columns, rows in plan:
        insertable = []
        present = 0
        for row in rows:
            if already_present(target, is_pg, table, columns, row):
                present += 1
            else:
                insertable.append(row)
        totals['source'] += len(rows)
        totals['present'] += present
        totals['copy'] += len(insertable)

        inserted = 0
        if apply and insertable:
            placeholders = ', '.join('%s' if is_pg else '?' for _ in columns)
            sql = f'INSERT INTO {table} ({", ".join(columns)}) VALUES ({placeholders})'
            if is_pg:
                sql += ' ON CONFLICT DO NOTHING'
            else:
                sql = sql.replace('INSERT INTO', 'INSERT OR IGNORE INTO', 1)
            before = target.total_changes if not is_pg else None
            for row in insertable:
                cursor = target.execute(sql, tuple(row[:len(columns)]))
                affected = cursor.rowcount
                inserted += affected if affected is not None and affected > 0 else 0
            if is_pg:
                inserted_total = inserted
            else:
                inserted_total = target.total_changes - before
            conflicts = len(insertable) - inserted_total
            if conflicts:
                # A primary-key collision means an existing row of another account already owns
                # this id. Never silently drop data: name it and let the operator decide.
                out(f'  ! {table}: {conflicts} row(s) skipped on a key conflict')
            totals['conflicts'] += conflicts
            inserted = inserted_total
            if is_pg:
                reset_sequence(target, table, PRIMARY_KEYS[table])
        totals['inserted'] += inserted
        out(f'{table:<20}{len(rows):>8}{len(insertable):>9}{present:>9}'
            f'{"(dry run)" if not apply else inserted:>10}')

    if apply:
        target.commit()
    source.close()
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
