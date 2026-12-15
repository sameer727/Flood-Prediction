"""Outbound email for verification and password-reset links.

Configure with SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM and
SMTP_TLS. With SMTP_HOST unset nothing is sent: the message is written to the
server log instead, so development and tests need no mail provider.
"""
import os
import smtplib
from email.message import EmailMessage

SMTP_HOST = (os.environ.get('SMTP_HOST') or '').strip()
SMTP_PORT = int(os.environ.get('SMTP_PORT', '587'))
SMTP_USER = (os.environ.get('SMTP_USER') or '').strip()
SMTP_PASSWORD = os.environ.get('SMTP_PASSWORD') or ''
SMTP_FROM = (os.environ.get('SMTP_FROM') or '').strip() or SMTP_USER or 'no-reply@localhost'
SMTP_TLS = os.environ.get('SMTP_TLS', '1') == '1'
EMAIL_ENABLED = bool(SMTP_HOST)


def send_email(to_address, subject, body):
    """Send one plain-text message and report whether the SMTP server took it."""
    if not EMAIL_ENABLED:
        print(f"[mail disabled] To: {to_address} | {subject}\n{body}", flush=True)
        return False

    if '\r' in str(to_address) or '\n' in str(to_address):
        # the stored address already passed EMAIL_RE; enforce it again at the last decision
        # point so a tampered database row cannot smuggle SMTP headers
        raise ValueError('recipient address contains a line break')
    message = EmailMessage()
    message['From'] = SMTP_FROM
    message['To'] = to_address
    message['Subject'] = subject
    message.set_content(body)
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            if SMTP_TLS:
                server.starttls()
            if SMTP_USER and SMTP_PASSWORD:
                server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(message)
        return True
    except (OSError, smtplib.SMTPException) as err:
        print(f"[mail error] {err}", flush=True)
        return False
