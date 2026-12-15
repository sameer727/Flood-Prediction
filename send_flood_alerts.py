"""Send flood-band alert emails for user subscriptions.

Run on a schedule (see .github/workflows/flood-alerts.yml or a cron entry). One
email per user per state per day at most, only when that state's reference gauge
reaches the band the user asked for.

    python send_flood_alerts.py --dry-run     # show what would be sent
    python send_flood_alerts.py               # actually send
"""
import sys
from datetime import datetime

import app as application
import mailer

APP_URL = (__import__('os').environ.get('APP_BASE_URL') or '').strip().rstrip('/')


def build_body(email, state, outlook, min_band):
    lines = [
        f"Flood outlook for {state} ({outlook['gauge']} gauge).",
        '',
        f"Forecast band over the next 3 days: {outlook['band'].upper()}",
        f"Reason: {outlook['reason']}.",
    ]
    if outlook.get('discharge') is not None:
        lines.append(f"Peak forecast discharge: {outlook['discharge']:,.0f} m3/s")
    lines += [
        '',
        f"You asked for alerts at band '{min_band}' or higher.",
        'This is a model outlook, not an official warning. Follow local authorities.',
    ]
    if APP_URL:
        lines += ['', f"Open the dashboard: {APP_URL}/Predict"]
    lines += ['', 'To stop these emails, sign in and remove the state under Alerts.']
    return '\n'.join(lines)


def run(dry_run=False, today=None):
    """Send every due alert. Returns (sent, skipped) counts."""
    today = today or datetime.now(application.timezone.utc).date().isoformat()
    connection = application.get_db_connection()
    sent = skipped = 0
    outlook_cache = {}
    try:
        rows = connection.cursor().execute(
            'SELECT a.Alert_ID, a.State, a.Min_Band, a.Last_Sent_On, u.Email '
            'FROM alert_subscriptions a JOIN users u ON u.User_ID = a.User_ID '
            'ORDER BY a.State').fetchall()
        for row in rows:
            state, min_band = row['State'], row['Min_Band']
            if row['Last_Sent_On'] == today:
                skipped += 1
                continue
            if state not in outlook_cache:
                outlook_cache[state] = application.state_outlook_band(state)[0]
            outlook = outlook_cache[state]
            if not outlook:
                skipped += 1
                continue
            if application.band_rank(outlook['band']) < application.band_rank(min_band):
                skipped += 1
                continue
            subject = f"[RisingWaters] {outlook['band'].upper()} outlook for {state}"
            body = build_body(row['Email'], state, outlook, min_band)
            if dry_run:
                print(f"would email {row['Email']}: {subject}")
                sent += 1
                continue
            try:
                mailer.send_email(row['Email'], subject, body)
            except Exception as err:
                print(f"email to {row['Email']} failed: {err}")
                skipped += 1
                continue
            connection.cursor().execute(
                'UPDATE alert_subscriptions SET Last_Sent_On = ? WHERE Alert_ID = ?',
                (today, row['Alert_ID']))
            connection.commit()
            sent += 1
        return sent, skipped
    finally:
        connection.close()


if __name__ == '__main__':
    dry = '--dry-run' in sys.argv
    count, skipped = run(dry_run=dry)
    print(f"{'dry run: ' if dry else ''}{count} alert(s) sent, {skipped} skipped")
