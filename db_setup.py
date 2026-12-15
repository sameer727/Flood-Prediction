"""Create the schema and seed the admin account.

Works on SQLite (default) and PostgreSQL (set DATABASE_URL).
"""
import os
import secrets

from werkzeug.security import generate_password_hash

import db as database


def create_schema(connection):
    is_postgres = database.IS_POSTGRES
    pk = 'SERIAL PRIMARY KEY' if is_postgres else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    timestamp = 'TIMESTAMPTZ DEFAULT NOW()' if is_postgres else 'DATETIME DEFAULT CURRENT_TIMESTAMP'

    connection.execute(f'''
    CREATE TABLE IF NOT EXISTS users (
        User_ID {pk},
        User_Name TEXT NOT NULL,
        Email TEXT UNIQUE NOT NULL,
        Password TEXT NOT NULL,
        Role TEXT NOT NULL,
        Phone_Number TEXT,
        Organization TEXT,
        Email_Verified {"SMALLINT NOT NULL DEFAULT 0" if is_postgres else "INTEGER NOT NULL DEFAULT 0"},
        Created_At {timestamp},
        Updated_At {timestamp}
    )
    ''')

    connection.execute(f'''
    CREATE TABLE IF NOT EXISTS weather_data (
        Weather_Data_ID {pk},
        User_ID INTEGER,
        Annual_Rainfall DOUBLE PRECISION NOT NULL,
        Seasonal_Rainfall DOUBLE PRECISION NOT NULL,
        Cloud_Cover DOUBLE PRECISION NOT NULL,
        Humidity DOUBLE PRECISION NOT NULL,
        Temperature DOUBLE PRECISION NOT NULL,
        River_Water_Level DOUBLE PRECISION NOT NULL,
        Drainage_Capacity DOUBLE PRECISION NOT NULL,
        Water_Flow DOUBLE PRECISION NOT NULL,
        Reservoir_Level DOUBLE PRECISION NOT NULL,
        Soil_Moisture DOUBLE PRECISION NOT NULL,
        Date TEXT NOT NULL,
        Time TEXT NOT NULL,
        Location TEXT NOT NULL,
        Prediction_Status TEXT NOT NULL,
        FOREIGN KEY (User_ID) REFERENCES users(User_ID) ON DELETE SET NULL
    )
    ''')

    connection.execute(f'''
    CREATE TABLE IF NOT EXISTS predictions (
        Prediction_ID {pk},
        User_ID INTEGER,
        Weather_Data_ID INTEGER,
        Prediction INTEGER NOT NULL,
        Probability DOUBLE PRECISION NOT NULL,
        Confidence TEXT NOT NULL,
        Prediction_Date {timestamp},
        FOREIGN KEY (User_ID) REFERENCES users(User_ID) ON DELETE SET NULL,
        FOREIGN KEY (Weather_Data_ID) REFERENCES weather_data(Weather_Data_ID) ON DELETE CASCADE
    )
    ''')

    connection.execute(f'''
    CREATE TABLE IF NOT EXISTS alert_dispatches (
        Dispatch_ID {pk},
        Prediction_ID INTEGER,
        User_ID INTEGER,
        Status TEXT NOT NULL,
        Sent_At {timestamp},
        Channels TEXT NOT NULL,
        FOREIGN KEY (Prediction_ID) REFERENCES predictions(Prediction_ID) ON DELETE CASCADE,
        FOREIGN KEY (User_ID) REFERENCES users(User_ID) ON DELETE SET NULL
    )
    ''')

    for statement in (
        'CREATE INDEX IF NOT EXISTS idx_predictions_weather_data ON predictions(Weather_Data_ID)',
        'CREATE INDEX IF NOT EXISTS idx_predictions_user ON predictions(User_ID)',
        'CREATE INDEX IF NOT EXISTS idx_weather_data_user ON weather_data(User_ID)',
    ):
        connection.execute(statement)
    connection.commit()


def seed_admin(connection):
    """Create the first admin. ADMIN_EMAIL / ADMIN_PASSWORD control it,
    otherwise a random password is printed once instead of a known default."""
    admin_email = (os.environ.get('ADMIN_EMAIL') or 'admin@flood.com').strip().lower()
    existing = connection.execute('SELECT User_ID FROM users WHERE lower(Email) = ?',
                                  (admin_email,)).fetchone()
    if existing is not None:
        print('Admin user already exists in database.')
        return

    admin_password = os.environ.get('ADMIN_PASSWORD')
    generated = admin_password is None
    if generated:
        admin_password = secrets.token_urlsafe(12)

    connection.execute(
        'INSERT INTO users (User_Name, Email, Password, Role, Phone_Number, Organization)'
        ' VALUES (?, ?, ?, ?, ?, ?)',
        ('Admin', admin_email, generate_password_hash(admin_password), 'Admin',
         '+919999999999', 'Flood Response Authority'))
    connection.commit()
    print(f'Default admin user created: {admin_email}')
    if generated:
        print(f'Generated admin password (store it now, shown only once): {admin_password}')
        print('Set ADMIN_PASSWORD (and ADMIN_EMAIL) to control this in future runs.')


def redact_dsn(value):
    """Never print a connection string: it carries the database password."""
    if not value:
        return value
    match = __import__('re').match(r'(?P<scheme>[a-z+]+://)(?P<user>[^:@/]+)?(:[^@/]*)?@(?P<host>[^/]+)',
                                   value)
    if not match:
        return '<redacted>'
    scheme = match.group('scheme')
    user = match.group('user') or ''
    host = match.group('host')
    return f'{scheme}{user}:***@{host}'


def setup_database():
    backend = 'PostgreSQL' if database.IS_POSTGRES else 'SQLite'
    target = (redact_dsn(database.DATABASE_URL) if database.IS_POSTGRES
              else database.DATABASE_PATH)
    print(f'Setting up {backend} at: {target}')

    if not database.IS_POSTGRES:
        data_dir = os.path.dirname(database.DATABASE_PATH)
        if data_dir and not os.path.exists(data_dir):
            os.makedirs(data_dir)
            print(f'Created directory: {data_dir}')

    connection = database.connect()
    try:
        create_schema(connection)
        seed_admin(connection)
        database.ensure_schema(connection)
    finally:
        connection.close()

    print('Database setup complete.')


if __name__ == '__main__':
    setup_database()
