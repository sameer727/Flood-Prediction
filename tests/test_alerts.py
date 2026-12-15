"""Alert subscription endpoints and the sender, against a temporary database."""
import os
import sqlite3
import tempfile

import pytest

import app
import db as database
import db_setup
import mailer
import send_flood_alerts


@pytest.fixture(autouse=True)
def temp_database():
    """Hermetic DB: the real application database must never leak into these tests."""
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    path = os.path.join(tmp.name, 'alerts.db')
    connection = sqlite3.connect(path)
    db_setup.create_schema(connection)
    connection.execute(
        "INSERT INTO users (User_Name, Email, Password, Role) VALUES (?,?,?,?)",
        ('Alert Tester', 'alert@example.com', 'x', 'Normal User'))
    connection.commit()
    connection.close()
    original_path, original_pg = database.DATABASE_PATH, database.IS_POSTGRES
    database.DATABASE_PATH, database.IS_POSTGRES = path, False
    database.ensure_schema()
    with app._RATE_LOCK:
        app._RATE_BUCKETS.clear()
    yield path
    database.DATABASE_PATH, database.IS_POSTGRES = original_path, original_pg
    with app._RATE_LOCK:
        app._RATE_BUCKETS.clear()
    tmp.cleanup()


def _client(user_id=1, email='alert@example.com'):
    client = app.app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = user_id
        session['role'] = 'Normal User'
        session['email'] = email
    return client


def test_subscribe_update_and_list():
    client = _client()
    first = client.post('/api/alerts/subscribe', json={'state': 'Assam', 'min_band': 'watch'})
    assert first.status_code == 200 and first.get_json()['success']
    again = client.post('/api/alerts/subscribe', json={'state': 'Assam', 'min_band': 'warn'})
    assert again.get_json()['min_band'] == 'warn'
    listing = client.get('/api/alerts/mine').get_json()
    assam = [row for row in listing['subscriptions'] if row['state'] == 'Assam']
    assert len(assam) == 1 and assam[0]['min_band'] == 'warn', 're-subscribing must update, not duplicate'
    client.post('/api/alerts/unsubscribe', json={'state': 'Assam'})
    assert not [row for row in client.get('/api/alerts/mine').get_json()['subscriptions']
                if row['state'] == 'Assam']


def test_subscribe_rejects_unknown_state_and_band():
    client = _client()
    assert client.post('/api/alerts/subscribe', json={'state': 'Atlantis'}).status_code == 400
    assert client.post('/api/alerts/subscribe',
                       json={'state': 'Assam', 'min_band': 'apocalypse'}).status_code == 400


def test_sender_sends_once_per_day(monkeypatch):
    client = _client()
    client.post('/api/alerts/subscribe', json={'state': 'Assam', 'min_band': 'watch'})
    monkeypatch.setattr(app, 'state_outlook_band',
                        lambda state: ({'band': 'warn', 'reason': 'test', 'discharge': 40000.0,
                                        'gauge': 'Tezpur'}, 'ok'))
    monkeypatch.setattr(app, 'state_gauge', lambda state: 'Tezpur')
    sent = []
    monkeypatch.setattr(mailer, 'send_email', lambda to, subject, body: sent.append((to, subject)))

    first_run = send_flood_alerts.run(today='2026-12-15')
    assert first_run[0] >= 1 and sent, 'the alert should be sent once'
    assert 'WARN' in sent[0][1]

    second_run = send_flood_alerts.run(today='2026-12-15')
    assert second_run[0] == 0, 'a second run on the same day must not resend'
    client.post('/api/alerts/unsubscribe', json={'state': 'Assam'})


def test_sender_stays_quiet_below_the_requested_band(monkeypatch):
    client = _client()
    client.post('/api/alerts/subscribe', json={'state': 'Goa', 'min_band': 'warn'})
    monkeypatch.setattr(app, 'state_outlook_band',
                        lambda state: ({'band': 'watch', 'reason': 'test', 'discharge': 1.0,
                                        'gauge': 'X'}, 'ok'))
    monkeypatch.setattr(app, 'state_gauge', lambda state: 'Tezpur')
    sent = []
    monkeypatch.setattr(mailer, 'send_email', lambda to, subject, body: sent.append(to))
    count, _ = send_flood_alerts.run(today='2026-12-16')
    assert not sent, 'watch must not email a warn subscriber'
    client.post('/api/alerts/unsubscribe', json={'state': 'Goa'})
