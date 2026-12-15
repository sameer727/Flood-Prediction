"""Gunicorn configuration for production.

    gunicorn -c deploy/gunicorn.conf.py app:app

Two workers with threads is enough for a single-instance Flask app on a small
box, and it keeps model memory bounded (the model is loaded per worker).
"""
import multiprocessing
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '5001')}"
workers = int(os.environ.get('WEB_CONCURRENCY', min(4, multiprocessing.cpu_count())))
threads = int(os.environ.get('WEB_THREADS', '4'))
worker_class = 'gthread'
timeout = 120
graceful_timeout = 30
keepalive = 5

# Only honour X-Forwarded-* from your proxy: set TRUST_PROXY=1 and run behind it.
forwarded_allow_ips = '*' if os.environ.get('TRUST_PROXY') == '1' else '127.0.0.1'

accesslog = '-'
errorlog = '-'
loglevel = os.environ.get('LOG_LEVEL', 'info')

# A health check at GET /healthz does no auth and no database work.
