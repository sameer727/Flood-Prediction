import csv
import hashlib
import io
import math
import os
import re
import json
import secrets
import sys
import sqlite3
import threading
import time
import urllib.request
from urllib.parse import urlsplit
import pandas as pd
import numpy as np
import joblib
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import (Flask, request, redirect, render_template, url_for, jsonify, session,
                   flash, Response, make_response, g)
from werkzeug.security import generate_password_hash, check_password_hash

import db as database
from db import DATABASE_PATH, IS_POSTGRES
from mailer import send_email, EMAIL_ENABLED
import atlas_service
import live_features
import model_transparency
import upstream_features
import reservoir_feed

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def project_path(*parts):
    """Resolve a path against the project root, not the current working directory."""
    return os.path.join(BASE_DIR, *parts)


SECRET_KEY_SOURCE = 'environment'


def _load_secret_key():
    """Use SECRET_KEY from the environment, else persist a generated key.

    A hard-coded fallback key lets anyone who can read the source forge signed
    session cookies, so a per-installation random key is generated instead.
    """
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key

    # Never raise here. Vercel imports this module to build the function, so an exception at
    # import time is reported as a failed deployment with no useful message. A generated key
    # still lets the deployment boot; the consequence (sessions invalidated on each cold start
    # when several instances exist) is reported by /readyz and logged loudly below.
    if IS_PRODUCTION or os.environ.get('VERCEL'):
        generated = secrets.token_hex(32)
        print('WARNING: SECRET_KEY is not set. Generated an ephemeral key for this instance; '
              'sessions will not survive a restart. Set SECRET_KEY in the environment '
              '(python -c "import secrets; print(secrets.token_hex(32))").', file=sys.stderr)
        global SECRET_KEY_SOURCE
        SECRET_KEY_SOURCE = 'generated_ephemeral'
        return generated

    key_file = project_path('.secret_key')
    try:
        if os.path.exists(key_file):
            with open(key_file, 'r', encoding='utf-8') as handle:
                existing = handle.read().strip()
            if existing:
                return existing
        generated = secrets.token_hex(32)
        with open(key_file, 'w', encoding='utf-8') as handle:
            handle.write(generated)
        print("Generated a new application secret key and stored it in .secret_key")
        return generated
    except OSError as err:
        print(f"WARNING: could not persist an application secret key ({err}); "
              "sessions will be invalidated when the process restarts.")
        return secrets.token_hex(32)


APP_ENV = (os.environ.get('APP_ENV') or os.environ.get('FLASK_ENV') or 'development').lower()
IS_PRODUCTION = APP_ENV in ('production', 'prod')
DEV_SECRET_KEYS = {'dev', 'change-me', 'changeme', 'secret', 'flask-secret-key'}


def _assert_production_secrets():
    """Refuse to start in production with a placeholder secret key.

    A guessable SECRET_KEY lets anyone forge a session cookie and become an admin, so this
    is a hard stop rather than a warning. It is inert outside production.
    """
    if not IS_PRODUCTION:
        return
    key = str(app.secret_key or '')
    lowered = key.strip().lower()
    if (len(key) < 32 or lowered in DEV_SECRET_KEYS or 'change-me' in lowered
            or lowered.startswith('dev-')):
        raise RuntimeError(
            'SECRET_KEY is a development placeholder or shorter than 32 characters while '
            f'APP_ENV={APP_ENV}. Generate one with: python -c "import secrets; '
            'print(secrets.token_hex(32))"')


app = Flask(__name__)
app.secret_key = _load_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    # Set SESSION_COOKIE_SECURE=1 when the app is served over HTTPS.
    SESSION_COOKIE_SECURE=os.environ.get('SESSION_COOKIE_SECURE', '0') == '1',
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    # Cap request bodies so one client cannot exhaust server memory.
    MAX_CONTENT_LENGTH=1 * 1024 * 1024,
)

# Fail loudly rather than boot a production instance with a forgeable session key.
_assert_production_secrets()


# --- Error tracking (optional) ----------------------------------------------
def _git_release():
    """A short release identifier: APP_VERSION first, then the git SHA, else None."""
    version = os.environ.get('APP_VERSION')
    if version:
        return version.strip()
    head = os.path.join(BASE_DIR, '.git', 'HEAD')
    try:
        with open(head, encoding='utf-8') as handle:
            ref = handle.read().strip()
        if ref.startswith('ref: '):
            with open(os.path.join(BASE_DIR, '.git', ref[5:].strip()), encoding='utf-8') as handle:
                ref = handle.read().strip()
        return ref[:12] or None
    except OSError:
        return None


SENTRY_DSN = (os.environ.get('SENTRY_DSN') or '').strip()
SENTRY_ENABLED = bool(SENTRY_DSN)


def _sentry_before_send(event, hint):
    """Drop handled 4xx noise, keep 5xx and background failures.

    A 404 or a 429 is a client doing something ordinary; sending them would bury real
    faults. Unhandled exceptions carry no HTTPException and always go through.
    """
    from werkzeug.exceptions import HTTPException
    exception = (hint or {}).get('exc_info', (None, None, None))[1]
    if isinstance(exception, HTTPException) and 400 <= (exception.code or 500) < 500:
        return None
    status = ((event.get('contexts') or {}).get('response') or {}).get('status_code')
    if isinstance(status, int) and 400 <= status < 500:
        return None
    return event


def init_sentry(dsn=None, environment=None, traces_sample_rate=None):
    """Initialise Sentry only when a DSN is configured; a no-op in dev and tests."""
    dsn = SENTRY_DSN if dsn is None else (dsn or '').strip()
    if not dsn:
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.flask import FlaskIntegration
    except ImportError:  # the package is optional at runtime
        print('SENTRY_DSN is set but sentry-sdk is not installed; continuing without it.')
        return False
    rate = traces_sample_rate
    if rate is None:
        try:
            rate = float(os.environ.get('SENTRY_TRACES_SAMPLE_RATE', '0.05'))
        except ValueError:
            rate = 0.05
    sentry_sdk.init(
        dsn=dsn,
        environment=environment or APP_ENV,
        traces_sample_rate=max(0.0, min(1.0, rate)),
        # Never ship subscriber emails, coordinates or alert bodies to a third party.
        send_default_pii=False,
        release=_git_release(),
        integrations=[FlaskIntegration()],
        before_send=_sentry_before_send,
    )
    return True


SENTRY_ACTIVE = init_sentry()

# Trust one reverse proxy hop (X-Forwarded-For/Proto/Host) when deployed behind
# nginx, Render, Azure, etc. Without it every client shares the proxy address.
TRUST_PROXY = os.environ.get('TRUST_PROXY', '0') == '1'
if TRUST_PROXY:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Send HSTS once the app is only reachable over HTTPS.
HSTS_ENABLED = os.environ.get('HSTS', '0') == '1'

# Limits are configurable so load tests and deployments can tune them.
RATE_LIMIT_DISABLED = os.environ.get('RATE_LIMIT_DISABLED', '0') == '1'
LOGIN_RATE_LIMIT = int(os.environ.get('LOGIN_RATE_LIMIT', '10'))
LOGIN_RATE_WINDOW = int(os.environ.get('LOGIN_RATE_WINDOW', '300'))
REGISTER_RATE_LIMIT = int(os.environ.get('REGISTER_RATE_LIMIT', '10'))
REGISTER_RATE_WINDOW = int(os.environ.get('REGISTER_RATE_WINDOW', '600'))

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://unpkg.com https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://unpkg.com https://cdn.jsdelivr.net "
    "https://tile.openstreetmap.org https://server.arcgisonline.com "
    "https://*.arcgisonline.com https://*.basemaps.cartocdn.com; "
    "font-src 'self' data: https://unpkg.com; "
    "connect-src 'self' https://api.open-meteo.com https://archive-api.open-meteo.com "
    "https://api.bigdatacloud.net https://raw.githubusercontent.com; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'self'; object-src 'none'"
)


@app.after_request
def add_security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy', 'geolocation=(self), microphone=(), camera=()')
    response.headers.setdefault('Content-Security-Policy', CONTENT_SECURITY_POLICY)
    if HSTS_ENABLED:
        response.headers.setdefault('Strict-Transport-Security',
                                   'max-age=31536000; includeSubDomains')
    if 'user_id' in session:
        # Authenticated pages and API payloads must not be cached by proxies.
        response.headers.setdefault('Cache-Control', 'no-store, max-age=0')
    return response


UNSAFE_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})


@app.before_request
def block_cross_site_writes():
    """CSRF guard: reject state-changing requests coming from another origin.

    Requests without Origin/Referer (curl, tests, server-to-server) are allowed:
    they cannot carry a victim's ambient browser cookies through a cross-site
    form or fetch.
    """
    if request.method not in UNSAFE_METHODS:
        return None
    source = request.headers.get('Origin') or request.headers.get('Referer')
    if not source:
        return None
    origin_host = urlsplit(source).netloc.lower()
    if origin_host and origin_host != request.host.lower():
        return jsonify({"success": False, "error": "Cross-site request blocked."}), 403
    return None


# --- Lightweight in-memory rate limiting (per client IP) ---------------------
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS = {}


def _client_ip():
    return request.remote_addr or 'unknown'


def rate_limit_exceeded(bucket, limit, window_seconds):
    """Record an attempt and return the wait time when the limit is exceeded."""
    if RATE_LIMIT_DISABLED:
        return 0
    key = f"{bucket}:{_client_ip()}"
    now = time.monotonic()
    with _RATE_LOCK:
        # Keep the bookkeeping dictionary from growing without bound.
        if len(_RATE_BUCKETS) > 4096:
            for stale_key, hits in list(_RATE_BUCKETS.items()):
                if not hits or now - hits[-1] > 3600:
                    _RATE_BUCKETS.pop(stale_key, None)
        hits = [stamp for stamp in _RATE_BUCKETS.get(key, []) if now - stamp < window_seconds]
        if len(hits) >= limit:
            _RATE_BUCKETS[key] = hits
            return int(window_seconds - (now - hits[0])) + 1
        hits.append(now)
        _RATE_BUCKETS[key] = hits
    return 0


# --- Input helpers -----------------------------------------------------------
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$')


def validate_password(password):
    """Return an error message, or None when the password is acceptable."""
    if len(password) < 8:
        return "Password must be at least 8 characters."
    if not re.search(r'[A-Za-z]', password) or not re.search(r'\d', password):
        return "Password must include at least one letter and one number."
    if len(password) > 200:
        return "Password must be 200 characters or fewer."
    return None


def verify_password(stored_hash, password):
    """A corrupt hash in the database must not raise a 500."""
    try:
        return check_password_hash(stored_hash or '', password or '')
    except (ValueError, TypeError):
        return False


def json_body():
    """Return the parsed JSON object, or raise ValueError for bad payloads."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object.")
    return data


def as_bool(value, default=False):
    """Parse a JSON/form boolean without treating the string 'false' as true."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'on')
    return bool(value)


# --- Email verification and password reset -----------------------------------
EMAIL_VERIFY_TTL = int(os.environ.get('EMAIL_VERIFY_TTL', '172800'))
PASSWORD_RESET_TTL = int(os.environ.get('PASSWORD_RESET_TTL', '3600'))
# Off by default so existing accounts keep working; set to 1 to require it.
REQUIRE_VERIFIED_EMAIL = os.environ.get('REQUIRE_VERIFIED_EMAIL', '0') == '1'
TOKEN_TTLS = {'verify': EMAIL_VERIFY_TTL, 'reset': PASSWORD_RESET_TTL}


def utc_now():
    """Naive UTC timestamp, comparable with the stored token timestamps."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def row_get(row, key, default=None):
    """Read a column from a sqlite3.Row or a psycopg dict row."""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def hash_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def issue_token(conn, user_id, purpose):
    """Create a single-use token for email confirmation or password reset."""
    token = secrets.token_urlsafe(32)
    expires = utc_now() + timedelta(seconds=TOKEN_TTLS.get(purpose, 3600))
    conn.execute(
        'INSERT INTO auth_tokens (User_ID, Token_Hash, Purpose, Expires_At) VALUES (?, ?, ?, ?)',
        (user_id, hash_token(token), purpose, expires.strftime('%Y-%m-%d %H:%M:%S')))
    conn.commit()
    return token


def consume_token(conn, token, purpose):
    """Return the User_ID behind a valid token, or None. Marks it used."""
    if not token or len(token) > 200:
        return None
    row = conn.execute(
        'SELECT Token_ID, User_ID, Expires_At FROM auth_tokens'
        ' WHERE Token_Hash = ? AND Purpose = ? AND Used_At IS NULL',
        (hash_token(token), purpose)).fetchone()
    if row is None:
        return None
    raw_expiry = str(row_get(row, 'Expires_At') or '')
    try:
        expires_at = datetime.strptime(raw_expiry[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None
    if expires_at < utc_now():
        return None
    user_id = row_get(row, 'User_ID')
    conn.execute('UPDATE auth_tokens SET Used_At = ? WHERE Token_ID = ?',
                 (utc_now().strftime('%Y-%m-%d %H:%M:%S'), row_get(row, 'Token_ID')))
    conn.commit()
    return user_id


def external_base_url():
    return request.url_root.rstrip('/')


def send_verification_email(email, user_name, token):
    link = f"{external_base_url()}/verify-email/{token}"
    hours = max(1, EMAIL_VERIFY_TTL // 3600)
    send_email(email, 'Confirm your Rising Waters email address',
               f"Hello {user_name},\n\nConfirm your email address to finish setting up your "
               f"Rising Waters account:\n\n{link}\n\n"
               f"The link expires in {hours} hours and can be used once.\n"
               "If you did not create this account you can ignore this message.")
    return link


def send_password_reset_email(email, user_name, token):
    link = f"{external_base_url()}/reset-password/{token}"
    minutes = max(1, PASSWORD_RESET_TTL // 60)
    send_email(email, 'Reset your Rising Waters password',
               f"Hello {user_name},\n\nUse this link to choose a new password:\n\n{link}\n\n"
               f"The link expires in {minutes} minutes and can be used once.\n"
               "If you did not ask for a reset you can ignore this message.")
    return link


# Load the saved model, scaler, and state label encoder
MODEL_PATH = project_path('models', 'flood_model.pkl')
REGIONAL_CALIBRATOR_PATH = project_path('models', 'regional_calibrator.pkl')
SCALER_PATH = project_path('models', 'scaler.save')
ENCODER_PATH = project_path('models', 'state_encoder.save')
MODEL_META_PATH = project_path('models', 'model_meta.json')

if os.environ.get('VERCEL') and not IS_POSTGRES:
    DATABASE_PATH = '/tmp/flood_prediction.db'
    database.DATABASE_PATH = DATABASE_PATH
    if not os.path.exists(DATABASE_PATH):
        import shutil
        os.makedirs('/tmp', exist_ok=True)
        src_db = project_path('data', 'flood_prediction.db')
        if os.path.exists(src_db):
            try:
                shutil.copy2(src_db, DATABASE_PATH)
                print("Database copied to /tmp successfully.")
            except Exception as e:
                print(f"Error copying database: {e}")

try:
    model = joblib.load(MODEL_PATH)
    scaler = joblib.load(SCALER_PATH)
    print("Model and scaler successfully loaded.")
except Exception as e:
    print(f"Error loading assets: {e}")
    model = None
    scaler = None

try:
    state_encoder = joblib.load(ENCODER_PATH)
    print("State encoder loaded.")
except Exception:
    state_encoder = None

ACTIVE_MODEL_NAME = "flood model"
MODEL_METADATA = {}
if os.path.exists(MODEL_META_PATH):
    try:
        with open(MODEL_META_PATH, 'r', encoding='utf-8') as _mf:
            MODEL_METADATA = json.load(_mf)
    except Exception:
        MODEL_METADATA = {}


def describe_model(model_object, metadata):
    """Name the model that is actually loaded.

    The old code started from the literal string "Random Forest" and only replaced it when
    model_meta.json carried ``best_model``. models/flood_model.pkl has been a sigmoid-calibrated
    XGBoost for a long time, so pages that printed the name showed the wrong classifier. The
    name now comes from the artifact: the recorded best_model first, then the estimator class.
    """
    recorded = (metadata or {}).get('best_model')
    if recorded:
        return str(recorded)

    estimator = model_object
    # CalibratedClassifierCV -> FrozenEstimator -> the real classifier
    for _ in range(4):
        wrapped = getattr(estimator, 'estimator', None)
        if wrapped is None:
            classifiers = getattr(estimator, 'calibrated_classifiers_', None)
            if classifiers:
                wrapped = getattr(classifiers[0], 'estimator', None)
        if wrapped is None or wrapped is estimator:
            break
        estimator = wrapped

    kind = type(estimator).__name__ if estimator is not None else ''
    for needle, label in (('XGB', 'XGBoost'), ('RandomForest', 'Random Forest'),
                          ('DecisionTree', 'Decision Tree'),
                          ('GradientBoosting', 'Gradient Boosting')):
        if needle in kind:
            return label
    return 'flood model'


ACTIVE_MODEL_NAME = describe_model(model, MODEL_METADATA)


@app.context_processor
def inject_active_model_name():
    """Templates must print the model that is loaded, not a hardcoded label."""
    return {'active_model_name': ACTIVE_MODEL_NAME}

# Schema bootstrap is deferred to the first request instead of running at import time: the
# platform imports this module while building the function, and a build must never need a
# database connection. This also means a brand-new managed PostgreSQL (no tables at all) is
# initialised on the first request rather than requiring a manual setup step.
_SCHEMA_STATE = {'done': False, 'error': None}


def _bootstrap_schema_once():
    """Create the schema if it is missing. Idempotent, non-destructive, once per process."""
    if _SCHEMA_STATE['done']:
        return
    if not getattr(database, 'DATABASE_READY', True):
        return
    try:
        database.ensure_schema()
        _SCHEMA_STATE['done'] = True
    except Exception as error:  # recorded, surfaced by /readyz, never fatal to a request
        # Two instances bootstrapping at once can collide in the PostgreSQL catalog. If the
        # schema is there now, the other instance created it and this is not a failure.
        try:
            present, _detail = database.schema_status()
        except Exception:
            present = False
        if present:
            _SCHEMA_STATE['done'] = True
            return
        _SCHEMA_STATE['error'] = f'{type(error).__name__}: {error}'
        print(f"Schema check failed: {_SCHEMA_STATE['error']}")


@app.before_request
def _ensure_schema_on_first_request():
    if not _SCHEMA_STATE['done']:
        _bootstrap_schema_once()

# List of states supported by the model
STATES = sorted([
    'Andhra Pradesh', 'Arunachal Pradesh', 'Assam', 'Bihar', 'Chhattisgarh', 
    'Delhi', 'Goa', 'Gujarat', 'Haryana', 'Himachal Pradesh', 'Jammu & Kashmir', 
    'Jharkhand', 'Karnataka', 'Kerala', 'Madhya Pradesh', 'Maharashtra', 
    'Manipur', 'Meghalaya', 'Mizoram', 'Nagaland', 'Odisha', 'Punjab', 
    'Rajasthan', 'Sikkim', 'Tamil Nadu', 'Telangana', 'Tripura', 'Uttar Pradesh', 
    'Uttarakhand', 'West Bengal'
])

STATE_RAINFALL_BASELINES = {
    'Andhra Pradesh': 950.0,
    'Arunachal Pradesh': 2800.0,
    'Assam': 2800.0,
    'Bihar': 1200.0,
    'Chhattisgarh': 1300.0,
    'Delhi': 700.0,
    'Goa': 2900.0,
    'Gujarat': 700.0,
    'Haryana': 600.0,
    'Himachal Pradesh': 1250.0,
    'Jammu & Kashmir': 800.0,
    'Jharkhand': 1200.0,
    'Karnataka': 1200.0,
    'Kerala': 3000.0,
    'Madhya Pradesh': 1000.0,
    'Maharashtra': 1500.0,
    'Manipur': 1800.0,
    'Meghalaya': 3500.0,
    'Mizoram': 2400.0,
    'Nagaland': 2000.0,
    'Odisha': 1450.0,
    'Punjab': 650.0,
    'Rajasthan': 400.0,
    'Sikkim': 2700.0,
    'Tamil Nadu': 950.0,
    'Telangana': 900.0,
    'Tripura': 2200.0,
    'Uttar Pradesh': 950.0,
    'Uttarakhand': 1500.0,
    'West Bengal': 1750.0
}

def build_state_profile(annual_normal):
    """Typical peak-monsoon values for a state, derived from its rainfall normal.

    These are regional starting values for the prediction form (so choosing a
    state changes the inputs), not observations of any particular day.
    """
    wet = max(0.0, min(1.0, annual_normal / 3000.0))
    return {
        'Annual_Rainfall': round(annual_normal, 1),
        'Seasonal_Rainfall': round(annual_normal * 0.75, 1),
        'Cloud_Cover': round(20.0 + 60.0 * wet, 1),
        'Humidity': round(45.0 + 45.0 * wet, 1),
        'Temperature': round(34.0 - 10.0 * wet, 1),
        'River_Water_Level': round(2.5 + 4.5 * wet, 1),
        'Drainage_Capacity': round(80.0 - 30.0 * wet, 1),
        'Water_Flow': round(120.0 + 800.0 * wet, 1),
        'Reservoir_Level': round(30.0 + 55.0 * wet, 1),
        'Soil_Moisture': round(25.0 + 55.0 * wet, 1),
    }


def load_decision_policy():
    """Per-state cost/F2 cutoffs and a conformal interval, from
    calibrate_decision_policy.py. Absent file = global thresholds only."""
    empty = {'overall': {}, 'states': {}, 'conformal': {}}
    path = os.environ.get('DECISION_POLICY_PATH') or project_path('data', 'dated', 'decision_policy.json')
    if not os.path.exists(path):
        return empty
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
    except (OSError, ValueError, TypeError) as err:
        print(f"Could not read {path}: {err}")
        return empty
    if not isinstance(payload, dict):
        return empty
    return {
        'overall': payload.get('overall') or {},
        'states': payload.get('states') or {},
        'conformal': payload.get('conformal') or {},
    }


def load_state_profiles():
    """Prefer the station-derived profiles, fall back to the rainfall formula.

    derive_state_profiles.py writes data/dated/state_profiles.json from the
    collected station-day dataset, so the numbers behind a chosen state come from
    real observations. Without that file the rainfall-based estimate is used.
    """
    formula = {name: build_state_profile(normal)
               for name, normal in STATE_RAINFALL_BASELINES.items()}
    path = os.environ.get('STATE_PROFILES_PATH') or project_path('data', 'dated', 'state_profiles.json')
    if not os.path.exists(path):
        return formula, 'rainfall formula (no station-derived profiles found)'
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
        stored = payload.get('profiles') or {}
        profiles = dict(formula)
        for state, values in stored.items():
            if state in profiles and all(key in values for key in INPUT_BOUND_KEYS):
                profiles[state] = {key: float(values[key]) for key in INPUT_BOUND_KEYS}
        return profiles, f"station-derived ({payload.get('stations', '?')} stations, "                          f"quantile {payload.get('default_quantile', '?')})"
    except (OSError, ValueError, TypeError) as err:
        print(f"Could not read {path}: {err}")
        return formula, 'rainfall formula (station profiles unreadable)'


INPUT_BOUND_KEYS = ('Annual_Rainfall', 'Seasonal_Rainfall', 'Cloud_Cover', 'Humidity', 'Temperature',
                    'River_Water_Level', 'Drainage_Capacity', 'Water_Flow', 'Reservoir_Level',
                    'Soil_Moisture')
def load_state_profile_references():
    """state -> {station, distance_km, ...} written by derive_state_profiles.py."""
    path = os.environ.get('STATE_PROFILES_PATH') or project_path('data', 'dated', 'state_profiles.json')
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
        references = payload.get('references') or {}
        return {state: values for state, values in references.items() if isinstance(values, dict)}
    except (OSError, ValueError, TypeError):
        return {}


STATE_CLIMATE_PROFILES, STATE_PROFILE_SOURCE = load_state_profiles()
_STATE_PROFILE_REFERENCES = load_state_profile_references()

STATE_EMERGENCY_CONTACTS = {
    'Andhra Pradesh': {'helpline': '1070 / 0863-2345678', 'shelters': ['Vijayawada Relief Camp', 'Guntur Safe Hall', 'Nellore Shelter']},
    'Arunachal Pradesh': {'helpline': '1070 / 0360-2244221', 'shelters': ['Itanagar Community Center', 'Naharlagun Stadium Shelter', 'Pasighat Relief Camp']},
    'Assam': {'helpline': '1070 / 0361-2237219', 'shelters': ['Guwahati Stadium Camp', 'Dibrugarh Stadium Shelter', 'Silchar Field Hall']},
    'Bihar': {'helpline': '1070 / 0612-2217305', 'shelters': ['Patna Municipal Shelter', 'Muzaffarpur Relief Hall', 'Bhagalpur Stadium']},
    'Chhattisgarh': {'helpline': '1070 / 0771-2223456', 'shelters': ['Raipur Shelter A', 'Bilaspur Central Hall', 'Durg Relief Camp']},
    'Delhi': {'helpline': '1077 / 011-22307181', 'shelters': ['Yamuna Bank Shelter', 'Mayur Vihar Safe Camp', 'Kashmere Gate Center']},
    'Goa': {'helpline': '1070 / 0832-2419550', 'shelters': ['Panaji Community Hall', 'Margao Sports Complex', 'Mapusa Municipal Hall']},
    'Gujarat': {'helpline': '1070 / 079-23251901', 'shelters': ['Ahmedabad Stadium', 'Surat Safe Center', 'Vadodara Community Shelter']},
    'Haryana': {'helpline': '1070 / 0172-2780829', 'shelters': ['Gurugram Municipal Shelter', 'Faridabad Relief Hall', 'Panchkula Safe Camp']},
    'Himachal Pradesh': {'helpline': '1070 / 0177-2626077', 'shelters': ['Shimla Community Center', 'Mandi Stadium Shelter', 'Dharamshala Field Hall']},
    'Jammu & Kashmir': {'helpline': '1070 / 0191-2560601', 'shelters': ['Srinagar Stadium Shelter', 'Jammu Municipal Camp', 'Anantnag Relief Hall']},
    'Jharkhand': {'helpline': '1070 / 0651-2400220', 'shelters': ['Ranchi Central Shelter', 'Jamshedpur Relief Camp', 'Dhanbad Community Hall']},
    'Karnataka': {'helpline': '1070 / 080-22340676', 'shelters': ['Bengaluru Stadium Camp', 'Mysuru Relief Hall', 'Mangaluru Safe Shelter']},
    'Kerala': {'helpline': '1070 / 0471-2331639', 'shelters': ['Trivandrum Central Relief Center', 'Ernakulam Town Shelter', 'Kozhikode Stadium Hall']},
    'Madhya Pradesh': {'helpline': '1070 / 0755-2441419', 'shelters': ['Bhopal Community Center', 'Indore Stadium Shelter', 'Jabalpur Relief Camp']},
    'Maharashtra': {'helpline': '1070 / 022-22027990', 'shelters': ['Mumbai Central Camp', 'Pune Municipal Shelter', 'Nagpur Relief Hall']},
    'Manipur': {'helpline': '1070 / 0385-2440161', 'shelters': ['Imphal Community Shelter', 'Thoubal Stadium Camp', 'Churachandpur Safe Hall']},
    'Meghalaya': {'helpline': '1070 / 0364-2226579', 'shelters': ['Shillong Stadium Camp', 'Tura Relief Hall', 'Jowai Safe Center']},
    'Mizoram': {'helpline': '1070 / 0389-2335842', 'shelters': ['Aizawl Stadium Camp', 'Lunglei Relief Hall', 'Champhai Safe Hall']},
    'Nagaland': {'helpline': '1070 / 0370-2270050', 'shelters': ['Kohima Municipal Center', 'Dimapur Stadium Shelter', 'Mokokchung Relief Hall']},
    'Odisha': {'helpline': '1070 / 0674-2534177', 'shelters': ['Bhubaneswar Stadium', 'Cuttack Safe Shelter', 'Puri Central Camp']},
    'Punjab': {'helpline': '1070 / 0172-2740397', 'shelters': ['Ludhiana Stadium Camp', 'Amritsar Municipal Shelter', 'Jalandhar Relief Hall']},
    'Rajasthan': {'helpline': '1070 / 0141-2227296', 'shelters': ['Jaipur Central Shelter', 'Jodhpur Relief Camp', 'Udaipur Safe Hall']},
    'Sikkim': {'helpline': '1070 / 03592-202461', 'shelters': ['Gangtok Community Center', 'Namchi Stadium Camp', 'Geyzing Safe Shelter']},
    'Tamil Nadu': {'helpline': '1070 / 044-28593990', 'shelters': ['Chennai Municipal Camp', 'Coimbatore Stadium Shelter', 'Madurai Relief Hall']},
    'Telangana': {'helpline': '1070 / 040-23454088', 'shelters': ['Hyderabad Central Camp', 'Warangal Relief Hall', 'Nizamabad Safe Shelter']},
    'Tripura': {'helpline': '1070 / 0381-2310141', 'shelters': ['Agartala Stadium Camp', 'Udaipur Safe Center', 'Dharmanagar Relief Hall']},
    'Uttar Pradesh': {'helpline': '1070 / 0522-2238200', 'shelters': ['Lucknow Central Camp', 'Kanpur Stadium Shelter', 'Varanasi Relief Hall']},
    'Uttarakhand': {'helpline': '1070 / 0135-2710334', 'shelters': ['Dehradun Central Camp', 'Haridwar Safe Shelter', 'Haldwani Relief Hall']},
    'West Bengal': {'helpline': '1070 / 033-22143526', 'shelters': ['Kolkata Stadium Camp', 'Howrah Municipal Shelter', 'Siliguri Relief Hall']},
    'Default': {'helpline': '1070 (National Disaster Response)', 'shelters': ['District Headquarters Shelter', 'State Community Relief Center', 'Red Cross Local Camp']}
}

# Database Connection Helper
def get_db_connection():
    """Open a connection on whichever backend is configured (SQLite or PostgreSQL).

    Every connection is also registered on ``flask.g`` so a teardown closes whatever a
    request left open. Under PostgreSQL an leaked connection is a leaked backend slot, and
    the app opens connections in several error paths.
    """
    connection = database.connect()
    try:
        tracked = g.setdefault('_db_connections', [])
        tracked.append(connection)
    except (RuntimeError, AttributeError):
        pass  # outside an application context (scripts, tests): caller owns the close
    return connection


@app.teardown_appcontext
def _close_request_connections(exception=None):
    """Close every connection this request opened, even after an unhandled error."""
    for connection in g.pop('_db_connections', []) or []:
        database.close_quietly(connection)

# Authentication Decorators
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({"success": False, "error": "Authentication required."}), 401
            flash("Please log in to access this page.", "error")
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def role_required(roles):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            # Re-read the role from the database so a revoked or downgraded
            # account cannot keep its old privileges through a stale session.
            current_role = None
            conn = None
            try:
                conn = get_db_connection()
                row = conn.execute('SELECT Role FROM users WHERE User_ID = ?',
                                   (session.get('user_id'),)).fetchone()
                if row is not None:
                    current_role = row['Role']
            except sqlite3.Error as err:
                print(f"Role lookup failed: {err}")
            finally:
                if conn is not None:
                    conn.close()

            if current_role is None:
                session.clear()
                if request.path.startswith('/api/'):
                    return jsonify({"success": False, "error": "Authentication required."}), 401
                flash("Your session is no longer valid. Please sign in again.", "error")
                return redirect(url_for('login'))

            session['role'] = current_role
            if current_role not in roles:
                if request.path.startswith('/api/'):
                    return jsonify({"success": False, "error": "Insufficient role permissions."}), 403
                flash("Access denied: Unauthorized organization role.", "error")
                return redirect(url_for('dashboard'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator

# Explainable AI (XAI) text generator
def generate_explanation(inputs, prediction, prob):
    explanations = []
    if prediction == 1:
        explanations.append("Flood warning active.")
        if inputs['River_Water_Level'] > 8.0:
            explanations.append(f"River stage is {inputs['River_Water_Level']:.1f}m (critical threshold is 7-8m).")
        if inputs['Water_Flow'] > 800:
            explanations.append(f"Surface discharge is high at {inputs['Water_Flow']:.0f} cumecs.")
        if inputs['Soil_Moisture'] > 80:
            explanations.append(f"Topsoil saturation at {inputs['Soil_Moisture']:.0f}% forces rain into direct surface runoff.")
        if inputs['Drainage_Capacity'] < 40:
            explanations.append(f"Local drainage capacity is constrained at {inputs['Drainage_Capacity']:.0f}%, increasing street pooling risk.")
        if inputs['Seasonal_Rainfall'] > 1800:
            explanations.append(f"Seasonal monsoon rainfall ({inputs['Seasonal_Rainfall']:.0f}mm) is straining channel capacity.")
        if len(explanations) == 1:
            explanations.append("Combined rainfall, saturation, and runoff metrics exceed the local safety threshold.")
    else:
        explanations.append("No active flood hazard detected.")
        if inputs['Soil_Moisture'] < 60:
            explanations.append(f"Soil moisture at {inputs['Soil_Moisture']:.0f}% leaves room to absorb rainfall.")
        if inputs['River_Water_Level'] < 5.0:
            explanations.append(f"River stage is within safe margins at {inputs['River_Water_Level']:.1f}m.")
        if inputs['Drainage_Capacity'] > 60:
            explanations.append(f"Drainage capacity ({inputs['Drainage_Capacity']:.0f}%) can buffer current runoff.")
    return " ".join(explanations)

@app.route('/favicon.ico')
def favicon():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="8" fill="#090e17"/><path d="M4 19c4-3 8 3 12 0s8 3 12 0M4 24c4-3 8 3 12 0s8 3 12 0" stroke="#38bdf8" stroke-width="2.5" fill="none" stroke-linecap="round"/><circle cx="16" cy="10" r="3" fill="#38bdf8"/></svg>'
    return Response(svg, mimetype='image/svg+xml')

# Route Handlers
@app.route('/')
def home():
    """Renders home.html (Landing page)"""
    return render_template('home.html')

@app.route('/register', methods=['GET', 'POST'])
def register():
    """Handles new user account registration"""
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
        
    if request.method == 'POST':
        wait = rate_limit_exceeded('register', REGISTER_RATE_LIMIT, REGISTER_RATE_WINDOW)
        if wait:
            flash(f"Too many registration attempts. Try again in {wait} seconds.", "error")
            return redirect(url_for('register'))

        user_name = (request.form.get('User_Name') or '').strip()
        email = (request.form.get('Email') or '').strip().lower()
        password = request.form.get('Password') or ''
        role = (request.form.get('Role') or '').strip()
        phone = (request.form.get('Phone_Number') or '').strip()
        org = (request.form.get('Organization') or '').strip()

        if role == 'Normal User':
            org = 'General Public'

        if not user_name or not email or not password or not role or (role != 'Normal User' and not org):
            flash("Please fill in all required fields.", "error")
            return redirect(url_for('register'))

        if len(user_name) > 80 or len(org) > 120 or len(phone) > 25:
            flash("One of the submitted fields is too long.", "error")
            return redirect(url_for('register'))

        if not EMAIL_RE.match(email) or len(email) > 254:
            flash("Please enter a valid email address.", "error")
            return redirect(url_for('register'))

        password_error = validate_password(password)
        if password_error:
            flash(password_error, "error")
            return redirect(url_for('register'))

        if role not in ['Meteorologist', 'Disaster Management Officer', 'Local Authority', 'Normal User']:
            flash("Unauthorized registration role requested.", "error")
            return redirect(url_for('register'))

        conn = get_db_connection()
        try:
            user_exists = conn.execute('SELECT User_ID FROM users WHERE lower(Email) = ?', (email,)).fetchone()
            if user_exists:
                flash("Email address is already registered.", "error")
                return redirect(url_for('register'))

            hashed_password = generate_password_hash(password)
            insert_sql = ('INSERT INTO users (User_Name, Email, Password, Role, Phone_Number,'
                          ' Organization) VALUES (?, ?, ?, ?, ?, ?)')
            insert_params = (user_name, email, hashed_password, role, phone, org)
            if IS_POSTGRES:
                new_user = conn.execute(insert_sql + ' RETURNING User_ID', insert_params).fetchone()
                new_user_id = row_get(new_user, 'User_ID')
            else:
                new_user_id = conn.execute(insert_sql, insert_params).lastrowid
            conn.commit()
            verify_token = None
            try:
                verify_token = issue_token(conn, new_user_id, 'verify')
            except Exception as token_error:
                print(f"Could not issue a verification token: {token_error}")
        finally:
            conn.close()

        if verify_token:
            send_verification_email(email, user_name, verify_token)
            flash("Registration successful! Use the confirmation link we sent to your email "
                  "to verify the address. You can sign in now.", "success")
        else:
            flash("Registration successful! You can now log in.", "success")
        return redirect(url_for('login'))
        
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    """Handles user authentication and session setup"""
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
        
    if request.method == 'POST':
        wait = rate_limit_exceeded('login', LOGIN_RATE_LIMIT, LOGIN_RATE_WINDOW)
        if wait:
            flash(f"Too many sign-in attempts. Try again in {wait} seconds.", "error")
            return redirect(url_for('login'))

        email = (request.form.get('Email') or '').strip().lower()
        password = request.form.get('Password') or ''
        remember = request.form.get('Remember')

        if not email or not password or len(email) > 254 or len(password) > 200:
            flash("Please enter both email and password.", "error")
            return redirect(url_for('login'))

        conn = get_db_connection()
        try:
            user = conn.execute('SELECT * FROM users WHERE lower(Email) = ?', (email,)).fetchone()
        finally:
            conn.close()
        
        if not user or not verify_password(user['Password'], password):
            flash("Invalid email or password.", "error")
            return redirect(url_for('login'))

        email_verified = bool(row_get(user, 'Email_Verified', 0))
        if REQUIRE_VERIFIED_EMAIL and not email_verified:
            flash("Confirm your email address before signing in, then try again.", "error")
            return redirect(url_for('login'))

        session.clear()
        session['user_id'] = user['User_ID']
        session['user_name'] = user['User_Name']
        session['role'] = user['Role']
        
        if remember:
            session.permanent = True
            app.config['PERMANENT_SESSION_LIFETIME'] = 86400 * 7 # 7 days
        else:
            session.permanent = False
            
        if not email_verified:
            flash("Your email address is not confirmed yet. Open the confirmation email, "
                  "or resend it from your profile.", "error")
        flash("Logged in successfully.", "success")
        return redirect(url_for('dashboard'))
        
    return render_template('login.html')

@app.route('/logout', methods=['GET', 'POST'])
def logout():
    """Clears user session and logs out"""
    session.clear()
    flash("You have logged out successfully.", "success")
    return redirect(url_for('login'))


@app.route('/verify-email/<token>')
def verify_email(token):
    """Confirm an address from the link sent at registration or resend time."""
    conn = get_db_connection()
    try:
        user_id = consume_token(conn, token, 'verify')
        if user_id is None:
            flash("That confirmation link is invalid or has expired.", "error")
            return redirect(url_for('login'))
        conn.execute('UPDATE users SET Email_Verified = 1, Updated_At = CURRENT_TIMESTAMP'
                     ' WHERE User_ID = ?', (user_id,))
        conn.commit()
    finally:
        conn.close()

    flash("Email address confirmed. Thank you!", "success")
    return redirect(url_for('dashboard') if 'user_id' in session else url_for('login'))


@app.route('/resend-verification', methods=['POST'])
@login_required
def resend_verification():
    """Send a fresh confirmation link to the signed-in user."""
    wait = rate_limit_exceeded('resend-verification', 5, 900)
    if wait:
        flash(f"Please wait {wait} seconds before requesting another email.", "error")
        return redirect(url_for('profile'))

    conn = get_db_connection()
    try:
        user = conn.execute('SELECT User_ID, User_Name, Email, Email_Verified FROM users'
                            ' WHERE User_ID = ?', (session.get('user_id'),)).fetchone()
        if user is None:
            session.clear()
            return redirect(url_for('login'))
        if row_get(user, 'Email_Verified', 0):
            flash("Your email address is already confirmed.", "success")
            return redirect(url_for('profile'))
        token = issue_token(conn, row_get(user, 'User_ID'), 'verify')
        email = row_get(user, 'Email')
        user_name = row_get(user, 'User_Name')
    finally:
        conn.close()

    send_verification_email(email, user_name, token)
    if EMAIL_ENABLED:
        flash("Confirmation email sent. Check your inbox.", "success")
    else:
        flash("Email is not configured on this server, so the link was written to the server log.", "error")
    return redirect(url_for('profile'))


@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """Start a password reset. The answer never reveals whether the address exists."""
    if request.method == 'POST':
        wait = rate_limit_exceeded('forgot-password', 5, 900)
        if wait:
            flash(f"Too many reset requests. Try again in {wait} seconds.", "error")
            return redirect(url_for('forgot_password'))

        email = (request.form.get('Email') or '').strip().lower()[:254]
        if not email:
            flash("Enter the email address on your account.", "error")
            return redirect(url_for('forgot_password'))

        token = None
        conn = get_db_connection()
        try:
            user = conn.execute('SELECT User_ID, User_Name, Email FROM users'
                                ' WHERE lower(Email) = ?', (email,)).fetchone()
            if user is not None:
                token = issue_token(conn, row_get(user, 'User_ID'), 'reset')
                user_name = row_get(user, 'User_Name')
                target = row_get(user, 'Email')
        finally:
            conn.close()

        if token:
            send_password_reset_email(target, user_name, token)

        flash("If that address has an account, a reset link is on its way.", "success")
        return redirect(url_for('login'))

    return render_template('forgot_password.html')


@app.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    """Choose a new password with a single-use reset token."""
    if request.method == 'POST':
        password = request.form.get('Password') or ''
        confirmation = request.form.get('Confirm_Password') or ''
        problem = validate_password(password)
        if problem:
            flash(problem, "error")
            return redirect(url_for('reset_password', token=token))
        if password != confirmation:
            flash("The two passwords do not match.", "error")
            return redirect(url_for('reset_password', token=token))

        conn = get_db_connection()
        try:
            user_id = consume_token(conn, token, 'reset')
            if user_id is None:
                flash("That reset link is invalid or has expired.", "error")
                return redirect(url_for('forgot_password'))
            conn.execute('UPDATE users SET Password = ?, Updated_At = CURRENT_TIMESTAMP'
                         ' WHERE User_ID = ?', (generate_password_hash(password), user_id))
            conn.commit()
        finally:
            conn.close()

        flash("Password updated. You can sign in now.", "success")
        return redirect(url_for('login'))

    return render_template('reset_password.html', token=token)

@app.route('/dashboard')
@login_required
def dashboard():
    """Renders user home portal with stats summaries and alert logs"""
    conn = get_db_connection()
    try:
        user_id = session['user_id']
        user = conn.execute('SELECT * FROM users WHERE User_ID = ?', (user_id,)).fetchone()
        if user is None:
            session.clear()
            flash("Your session is no longer valid. Please sign in again.", "error")
            return redirect(url_for('login'))

        if session.get('role') == 'Admin':
            stats = {
                'total_runs': conn.execute('SELECT COUNT(*) FROM predictions').fetchone()[0]
            }
        else:
            stats = {
                'total_runs': conn.execute('SELECT COUNT(*) FROM predictions WHERE User_ID = ?', (user_id,)).fetchone()[0]
            }

        pending_warnings = []
        alert_logs = []
        if session.get('role') in ['Admin', 'Disaster Management Officer']:
            pending_warnings = conn.execute('''
                SELECT p.Prediction_ID, p.Probability, p.Prediction_Date, w.Location
                FROM predictions p
                JOIN weather_data w ON p.Weather_Data_ID = w.Weather_Data_ID
                WHERE p.Prediction = 1
                  AND p.Prediction_ID NOT IN (SELECT Prediction_ID FROM alert_dispatches)
                ORDER BY p.Prediction_Date DESC
                LIMIT 5
            ''').fetchall()

            alert_logs = conn.execute('''
                SELECT d.Dispatch_ID, d.Sent_At, d.Channels, p.Probability, w.Location, u.User_Name
                FROM alert_dispatches d
                JOIN predictions p ON d.Prediction_ID = p.Prediction_ID
                JOIN weather_data w ON p.Weather_Data_ID = w.Weather_Data_ID
                LEFT JOIN users u ON d.User_ID = u.User_ID
                ORDER BY d.Sent_At DESC
                LIMIT 5
            ''').fetchall()
    finally:
        conn.close()

    return render_template('dashboard.html', user=user, stats=stats, pending_warnings=pending_warnings, alert_logs=alert_logs)

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    """Handles view/update of account credentials and password"""
    conn = get_db_connection()
    try:
        user_id = session['user_id']
        if request.method == 'POST':
            action = request.form.get('action')

            if action == 'update_profile':
                user_name = (request.form.get('User_Name') or '').strip()
                phone = (request.form.get('Phone_Number') or '').strip()
                org = (request.form.get('Organization') or '').strip()

                if not user_name:
                    flash("Name is required.", "error")
                else:
                    conn.execute('''
                        UPDATE users 
                        SET User_Name = ?, Phone_Number = ?, Organization = ?, Updated_At = CURRENT_TIMESTAMP
                        WHERE User_ID = ?
                    ''', (user_name, phone, org, user_id))
                    conn.commit()
                    session['user_name'] = user_name
                    flash("Profile details updated successfully.", "success")

            elif action == 'update_password':
                curr_pw = request.form.get('Current_Password') or ''
                new_pw = request.form.get('New_Password') or ''

                user = conn.execute('SELECT * FROM users WHERE User_ID = ?', (user_id,)).fetchone()
                if user is None:
                    session.clear()
                    return redirect(url_for('login'))
                password_error = validate_password(new_pw)
                if not verify_password(user['Password'], curr_pw):
                    flash("Current password is incorrect.", "error")
                elif password_error:
                    flash(password_error, "error")
                elif curr_pw == new_pw:
                    flash("New password must differ from the current password.", "error")
                else:
                    conn.execute('''
                        UPDATE users 
                        SET Password = ?, Updated_At = CURRENT_TIMESTAMP
                        WHERE User_ID = ?
                    ''', (generate_password_hash(new_pw), user_id))
                    conn.commit()
                    flash("Password updated successfully.", "success")

            return redirect(url_for('profile'))

        user = conn.execute('SELECT * FROM users WHERE User_ID = ?', (user_id,)).fetchone()
        if user is None:
            session.clear()
            return redirect(url_for('login'))
    finally:
        conn.close()

    return render_template('profile.html', user=user,
                           email_verified=bool(row_get(user, 'Email_Verified', 0)))

@app.route('/history')
@login_required
def history():
    """Display predictions run history log based on role authorizations"""
    conn = get_db_connection()
    role = session.get('role')
    user_id = session.get('user_id')
    
    if role in ['Admin', 'Disaster Management Officer']:
        query = '''
            SELECT p.Prediction_ID, p.Prediction, p.Probability, p.Confidence, p.Prediction_Date,
                   w.Annual_Rainfall, w.Seasonal_Rainfall, w.Cloud_Cover, w.Humidity, w.Temperature,
                   w.River_Water_Level, w.Drainage_Capacity, w.Water_Flow, w.Reservoir_Level, w.Soil_Moisture,
                   w.Date, w.Time, w.Location, u.User_Name, u.Role
            FROM predictions p
            JOIN weather_data w ON p.Weather_Data_ID = w.Weather_Data_ID
            LEFT JOIN users u ON p.User_ID = u.User_ID
            ORDER BY p.Prediction_Date DESC
        '''
        predictions = conn.execute(query).fetchall()
    else:
        query = '''
            SELECT p.Prediction_ID, p.Prediction, p.Probability, p.Confidence, p.Prediction_Date,
                   w.Annual_Rainfall, w.Seasonal_Rainfall, w.Cloud_Cover, w.Humidity, w.Temperature,
                   w.River_Water_Level, w.Drainage_Capacity, w.Water_Flow, w.Reservoir_Level, w.Soil_Moisture,
                   w.Date, w.Time, w.Location, u.User_Name, u.Role
            FROM predictions p
            JOIN weather_data w ON p.Weather_Data_ID = w.Weather_Data_ID
            LEFT JOIN users u ON p.User_ID = u.User_ID
            WHERE p.User_ID = ?
            ORDER BY p.Prediction_Date DESC
        '''
        predictions = conn.execute(query, (user_id,)).fetchall()
        
    conn.close()
    return render_template('prediction_history_new.html', predictions=predictions)

@app.route('/manage-users', methods=['GET', 'POST'])
@login_required
@role_required(['Admin'])
def manage_users():
    """Admin-only panel to manage organization roles and delete accounts"""
    conn = get_db_connection()
    if request.method == 'POST':
        action = request.form.get('action')
        target_user_id = request.form.get('user_id')
        
        if target_user_id == str(session['user_id']):
            flash("You cannot modify or delete your own admin account.", "error")
        else:
            if action == 'update_role':
                new_role = request.form.get('role')
                if new_role in ['Admin', 'Meteorologist', 'Disaster Management Officer', 'Local Authority', 'Normal User']:
                    conn.execute('UPDATE users SET Role = ?, Updated_At = CURRENT_TIMESTAMP WHERE User_ID = ?', (new_role, target_user_id))
                    conn.commit()
                    flash(f"User role updated to {new_role}.", "success")
                else:
                    flash("Invalid role assignment.", "error")
            elif action == 'delete_user':
                conn.execute('DELETE FROM users WHERE User_ID = ?', (target_user_id,))
                conn.commit()
                flash("User profile successfully deleted from database.", "success")
                
        conn.close()
        return redirect(url_for('manage_users'))
        
    users = conn.execute('SELECT * FROM users ORDER BY Created_At DESC').fetchall()
    conn.close()
    return render_template('manage_users.html', users=users)

@app.route('/model-dashboard')
@login_required
@role_required(['Admin'])
def model_dashboard():
    """Admin-only access to classifier comparisons and performance plots"""
    meta_path = 'models/model_meta.json'
    if os.path.exists(meta_path):
        with open(meta_path, 'r') as f:
            meta = json.load(f)
    else:
        meta = {
            "best_model": "XGBoost",
            "test_metrics": {"Accuracy": 0.9773},
            "all_models_comparison": {
                "XGBoost": {"Accuracy": 0.9773},
                "Random Forest": {"Accuracy": 0.9770},
                "Decision Tree": {"Accuracy": 0.9481}
            }
        }
    return render_template('model_dashboard.html', meta=meta)

@app.route('/api/state-profiles')
@login_required
def api_state_profiles():
    """Regional starting values so choosing a state actually changes the inputs."""
    return jsonify({
        "success": True,
        "profiles": STATE_CLIMATE_PROFILES,
        # The trained model consumes these ten numbers only; geography reaches it
        # through them, not as a feature of its own.
        "model_uses_location": False,
        "profile_source": STATE_PROFILE_SOURCE,
        "note": ("Peak-monsoon starting values derived from each state's rainfall normal. "
                 "The model takes no location input, so identical numbers give identical "
                 "probabilities whatever state is selected.")
    })


# Elevation & Flood-Depth Street Vulnerability Check
@app.route('/api/elevation', methods=['GET'])
@login_required
def api_elevation():
    """Fetches ground elevation (meters ASL) for coordinates via Open-Meteo with fallback."""
    try:
        lat = float(request.args.get('lat', 20.5937))
        lon = float(request.args.get('lon', 78.9629))
        if math.isnan(lat) or math.isinf(lat) or math.isnan(lon) or math.isinf(lon):
            raise ValueError("Non-finite coordinates")
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ValueError("Coordinates out of range")
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid lat/lon coordinates."}), 400

    elevation_m = None
    source = "Open-Meteo DEM"
    try:
        url = f"https://api.open-meteo.com/v1/elevation?latitude={lat:.4f}&longitude={lon:.4f}"
        req = urllib.request.Request(url, headers={'User-Agent': 'RisingWaters/2.0'})
        with urllib.request.urlopen(req, timeout=4) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
            elev_list = payload.get('elevation')
            if isinstance(elev_list, list) and elev_list:
                elevation_m = round(float(elev_list[0]), 1)
    except Exception:
        # Deterministic terrain heuristic fallback for offline environments
        source = "Estimated Terrain Model"
        if lat > 29.5:
            elevation_m = round(380.0 + (lat - 29.5) * 240.0, 1)
        elif lon < 74.5 and lat < 20.0:
            elevation_m = round(14.0 + abs(lat - 15.0) * 6.0, 1)
        else:
            elevation_m = round(28.0 + abs(lat - 22.0) * 18.0, 1)

    return jsonify({
        "success": True,
        "lat": round(lat, 4),
        "lon": round(lon, 4),
        "elevation_m": elevation_m,
        "source": source
    })


# Downstream Dam Cascade & Arrival Lag Simulator
BASIN_CASCADES = {
    'Uttarakhand': {
        'basin': 'Upper Ganga Corridor',
        'checkpoints': [
            {'name': 'Haridwar Barrage', 'lat': 29.9457, 'lon': 78.1642, 'dist_km': 48, 'attenuation': 0.88},
            {'name': 'Kanpur Gauge', 'lat': 26.4499, 'lon': 80.3319, 'dist_km': 430, 'attenuation': 0.68},
            {'name': 'Prayagraj Sangam', 'lat': 25.4358, 'lon': 81.8463, 'dist_km': 625, 'attenuation': 0.56}
        ]
    },
    'Uttar Pradesh': {
        'basin': 'Middle Ganga-Yamuna Basin',
        'checkpoints': [
            {'name': 'Prayagraj Sangam', 'lat': 25.4358, 'lon': 81.8463, 'dist_km': 195, 'attenuation': 0.82},
            {'name': 'Varanasi Ghat', 'lat': 25.3176, 'lon': 82.9739, 'dist_km': 320, 'attenuation': 0.72},
            {'name': 'Patna Digha', 'lat': 25.5941, 'lon': 85.1376, 'dist_km': 560, 'attenuation': 0.58}
        ]
    },
    'Assam': {
        'basin': 'Brahmaputra Valley',
        'checkpoints': [
            {'name': 'Dibrugarh Station', 'lat': 27.4728, 'lon': 94.9120, 'dist_km': 65, 'attenuation': 0.91},
            {'name': 'Tezpur Gauge', 'lat': 26.6528, 'lon': 92.7926, 'dist_km': 285, 'attenuation': 0.77},
            {'name': 'Guwahati Pandu', 'lat': 26.1650, 'lon': 91.6820, 'dist_km': 435, 'attenuation': 0.65}
        ]
    },
    'Kerala': {
        'basin': 'Periyar-Pamba Western Ghats',
        'checkpoints': [
            {'name': 'Aluva Periyar', 'lat': 10.1004, 'lon': 76.3570, 'dist_km': 38, 'attenuation': 0.86},
            {'name': 'Kochi Backwaters', 'lat': 9.9312, 'lon': 76.2673, 'dist_km': 62, 'attenuation': 0.74},
            {'name': 'Kuttanad Basin', 'lat': 9.4200, 'lon': 76.4300, 'dist_km': 115, 'attenuation': 0.62}
        ]
    },
    'Maharashtra': {
        'basin': 'Krishna-Godavari & Konkan',
        'checkpoints': [
            {'name': 'Pune Mutha Weir', 'lat': 18.5204, 'lon': 73.8567, 'dist_km': 42, 'attenuation': 0.85},
            {'name': 'Sangli Krishna', 'lat': 16.8524, 'lon': 74.5815, 'dist_km': 230, 'attenuation': 0.71},
            {'name': 'Kolhapur Panchganga', 'lat': 16.7050, 'lon': 74.2433, 'dist_km': 265, 'attenuation': 0.64}
        ]
    },
    'Bihar': {
        'basin': 'Kosi-Gandak Floodplain',
        'checkpoints': [
            {'name': 'Supaul Kosi Barrage', 'lat': 26.1260, 'lon': 86.6050, 'dist_km': 55, 'attenuation': 0.90},
            {'name': 'Khagaria Confluence', 'lat': 25.5015, 'lon': 86.4701, 'dist_km': 145, 'attenuation': 0.79},
            {'name': 'Bhagalpur Gauge', 'lat': 25.2425, 'lon': 86.9842, 'dist_km': 225, 'attenuation': 0.68}
        ]
    },
    'Odisha': {
        'basin': 'Mahanadi Delta',
        'checkpoints': [
            {'name': 'Sambalpur Hirakud Outflow', 'lat': 21.4669, 'lon': 83.9812, 'dist_km': 45, 'attenuation': 0.89},
            {'name': 'Cuttack Naraj', 'lat': 20.4625, 'lon': 85.8830, 'dist_km': 295, 'attenuation': 0.74},
            {'name': 'Kendrapara Delta', 'lat': 20.5010, 'lon': 86.4220, 'dist_km': 365, 'attenuation': 0.63}
        ]
    },
    'Default': {
        'basin': 'Regional River Corridor',
        'checkpoints': [
            {'name': 'Upper Weir Checkpoint', 'lat': 21.1458, 'lon': 79.0882, 'dist_km': 45, 'attenuation': 0.88},
            {'name': 'Mid-Basin Urban Gauge', 'lat': 20.9320, 'lon': 77.7523, 'dist_km': 165, 'attenuation': 0.72},
            {'name': 'Lower Floodplain Outlet', 'lat': 20.7002, 'lon': 77.0082, 'dist_km': 260, 'attenuation': 0.58}
        ]
    }
}


@app.route('/api/cascade-simulate', methods=['POST'])
@login_required
def api_cascade_simulate():
    """Simulates downstream flood-wave arrival lag and projected stage rise."""
    try:
        data = json_body()
        state_name = str(data.get('state') or 'Default')
        river_level = float(data.get('river_level', 5.5))
        water_flow = float(data.get('water_flow', 450.0))
        release_pct = float(data.get('release_pct', 40.0))
        for val in (river_level, water_flow, release_pct):
            if math.isnan(val) or math.isinf(val):
                raise ValueError("Non-finite simulation input")
        river_level = max(0.0, min(40.0, river_level))
        water_flow = max(0.0, min(10000.0, water_flow))
        release_pct = max(0.0, min(100.0, release_pct))

        basin_info = BASIN_CASCADES.get(state_name, BASIN_CASCADES['Default'])
        wave_speed_kmh = max(4.2, min(11.0, 4.0 + (water_flow / 350.0) + (release_pct / 45.0)))
        surge_delta = max(0.0, (river_level - 4.5) * 0.65 + (release_pct / 100.0) * 1.4)

        stations = []
        for cp in basin_info['checkpoints']:
            arrival_hrs = round(cp['dist_km'] / wave_speed_kmh, 1)
            projected_stage = round(4.2 + surge_delta * cp['attenuation'], 2)
            severity = 'Critical' if projected_stage >= 7.5 else ('Watch' if projected_stage >= 6.0 else 'Safe')
            stations.append({
                'name': cp['name'],
                'lat': cp['lat'],
                'lon': cp['lon'],
                'dist_km': cp['dist_km'],
                'arrival_hours': arrival_hrs,
                'projected_stage_m': projected_stage,
                'severity': severity
            })

        return jsonify({
            'success': True,
            'basin': basin_info['basin'],
            'wave_speed_kmh': round(wave_speed_kmh, 1),
            'stations': stations
        })
    except Exception:
        return jsonify({"success": False, "error": "Invalid cascade simulation input."}), 400


# Conversational AI Copilot Chat Engine
@app.route('/api/chat', methods=['POST'])
@login_required
def api_chat():
    try:
        data = json_body()
        message = str(data.get('message') or '').strip().lower()[:500]
        
        # Specialized rule-based smart assistant
        reply = ""
        if not message:
            reply = "Hello! I am your AI Flood Copilot. Ask me anything about current weather parameters, predictions, or safety guidelines!"
        elif "soil" in message or "moisture" in message:
            reply = "Soil moisture represents ground water saturation. When moisture level exceeds 70-80%, the soil is fully saturated, meaning it cannot absorb any more rainfall. This shifts precipitation straight into surface runoff, rapidly filling local basins and inducing severe flash flood risks."
        elif "river" in message or "water level" in message:
            reply = "River water level is measured in meters. Normal river stage heights are usually below 5.0 meters. Any levels exceeding 7.5 meters are considered warning thresholds, and levels above 9.0 meters indicate critical structural bank overflows."
        elif "helpline" in message or "contact" in message or "emergency" in message:
            reply = "In case of emergency, dial the National Disaster Helpline at **1070**. For local queries, SDMA helplines can be found inside the warning panel on the Prediction page after submitting coordinates."
        elif "evacuate" in message or "shelter" in message or "safety" in message:
            reply = "If a critical warning is active: 1. Immediately evacuate to designated community shelters. 2. Cut off main electrical breakers and gas valves. 3. Carry dry food, clean water, flashlights, and vital medical supplies. 4. Stay away from flooded streams and electrical poles."
        elif "reservoir" in message or "dam" in message:
            reply = "Reservoirs act as hydrological buffers. If reservoir levels are below 60%, they can store heavy monsoonal rain. However, if they reach 90-100% capacity, dams must execute controlled spillway water releases, raising river water flow downstream."
        elif "model" in message or "prediction" in message or "random forest" in message:
            accuracy = MODEL_METADATA.get('test_metrics', {}).get('Accuracy')
            score = f'{accuracy:.2%}' if accuracy is not None else 'unavailable'
            reply = (f"Our current model is **{ACTIVE_MODEL_NAME}**, with **{score} test accuracy** "
                     "on its local dataset. It can miss floods, and global forecasting accuracy "
                     "has not yet been validated.")
        else:
            reply = "I am your AI Flood Copilot. I monitor your inputs (rainfall, humidity, river levels, soil moisture) and help you analyze meteorological hazards. If you are experiencing heavy rainfall, please check the local warning alerts and prepare according to SDMA guidelines."
            
        return jsonify({
            "success": True,
            "reply": reply
        })
    except Exception:
        return jsonify({"success": False, "error": "Unable to process chat request."}), 500


def _csv_safe(value):
    """Neutralize spreadsheet formula injection characters in CSV exports."""
    if isinstance(value, str) and value and value[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + value
    return value


# Export history logs to CSV spreadsheet format
@app.route('/history/export')
@login_required
@role_required(['Admin', 'Disaster Management Officer'])
def export_history():
    conn = None
    try:
        conn = get_db_connection()
        query = '''
            SELECT p.Prediction_ID, p.Prediction, p.Probability, p.Confidence, p.Prediction_Date,
                   w.Location, w.Annual_Rainfall, w.Seasonal_Rainfall, w.Cloud_Cover, w.Humidity,
                   w.Temperature, w.River_Water_Level, w.Drainage_Capacity, w.Water_Flow,
                   w.Reservoir_Level, w.Soil_Moisture, u.User_Name
            FROM predictions p
            JOIN weather_data w ON p.Weather_Data_ID = w.Weather_Data_ID
            LEFT JOIN users u ON p.User_ID = u.User_ID
            ORDER BY p.Prediction_Date DESC
        '''
        records = conn.execute(query).fetchall()

        si = io.StringIO()
        cw = csv.writer(si)

        cw.writerow([
            'Prediction ID', 'Location', 'Prediction Date', 'Prediction Status',
            'Probability (%)', 'Confidence', 'Annual Rainfall (mm)', 'Seasonal Rainfall (mm)',
            'Cloud Cover (%)', 'Humidity (%)', 'Temperature (C)', 'River Water Level (m)',
            'Drainage Capacity (%)', 'Water Flow (cumecs)', 'Reservoir Level (%)', 'Soil Moisture (%)', 'Created By'
        ])

        for r in records:
            status = "Flood Risk" if r['Prediction'] == 1 else "Stable"
            cw.writerow([
                r['Prediction_ID'], _csv_safe(r['Location']), r['Prediction_Date'], status,
                r['Probability'], r['Confidence'], r['Annual_Rainfall'], r['Seasonal_Rainfall'],
                r['Cloud_Cover'], r['Humidity'], r['Temperature'], r['River_Water_Level'],
                r['Drainage_Capacity'], r['Water_Flow'], r['Reservoir_Level'], r['Soil_Moisture'],
                _csv_safe(r['User_Name'] or 'System')
            ])

        output = make_response(si.getvalue())
        output.headers["Content-Disposition"] = "attachment; filename=flood_prediction_logs.csv"
        output.headers["Content-type"] = "text/csv"
        return output
    except Exception:
        return "Error exporting prediction logs.", 500
    finally:
        if conn is not None:
            conn.close()


# Simulated Emergency Broadcast Dispatcher Endpoint
@app.route('/api/dispatch-alert', methods=['POST'])
@login_required
@role_required(['Admin', 'Disaster Management Officer'])
def dispatch_alert():
    conn = None
    try:
        try:
            data = json_body()
        except ValueError:
            return jsonify({"success": False, "error": "Invalid alert request body."}), 400
        raw_id = data.get('prediction_id')
        channels = ''.join(ch for ch in str(data.get('channels') or 'SMS Broadcast, Emergency Radio, Public Sirens') if ch.isprintable()).strip()[:160]

        try:
            prediction_id = int(raw_id)
            if prediction_id <= 0:
                raise ValueError()
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "Valid Prediction ID is required."}), 400

        conn = get_db_connection()
        pred = conn.execute('SELECT Prediction_ID FROM predictions WHERE Prediction_ID = ?', (prediction_id,)).fetchone()
        if not pred:
            return jsonify({"success": False, "error": "Prediction record not found."}), 404

        already = conn.execute('SELECT Dispatch_ID FROM alert_dispatches WHERE Prediction_ID = ?', (prediction_id,)).fetchone()
        if already:
            return jsonify({"success": False, "error": "Alert already dispatched for this prediction."}), 409

        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO alert_dispatches (Prediction_ID, User_ID, Status, Channels)
            VALUES (?, ?, ?, ?)
        ''', (prediction_id, session['user_id'], 'Dispatched', channels))
        conn.commit()

        return jsonify({
            "success": True,
            "message": f"Broadcast successfully dispatched via {channels}.",
            "timestamp": datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        })
    except Exception:
        return jsonify({"success": False, "error": "Unable to dispatch emergency alert."}), 500
    finally:
        if conn is not None:
            conn.close()



# --- Live river outlook (GloFAS forecast vs each gauge's own history) ---------
RIVER_OUTLOOK_CACHE_TTL = int(os.environ.get('RIVER_OUTLOOK_CACHE_TTL', '1800'))


def distance_km(lat_a, lon_a, lat_b, lon_b):
    """Great-circle distance in kilometres (haversine)."""
    phi_a, phi_b = math.radians(lat_a), math.radians(lat_b)
    dphi = math.radians(lat_b - lat_a)
    dlam = math.radians(lon_b - lon_a)
    half_phi = math.sin(dphi / 2.0)
    half_lambda = math.sin(dlam / 2.0)
    h = half_phi * half_phi + math.cos(phi_a) * math.cos(phi_b) * half_lambda * half_lambda
    return 2.0 * 6371.0 * math.asin(math.sqrt(h))
_RIVER_CACHE = {}          # station -> {'fetched_at': iso, 'payload': {...}}
_OUTLOOK_LAST_FETCH = {}   # source name -> iso timestamp for the status page


def load_station_thresholds():
    path = os.environ.get('STATION_THRESHOLDS_PATH') or project_path(
        'data', 'dated', 'station_thresholds.json')
    if not os.path.exists(path):
        return {}, 'missing'
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
        return payload.get('gauges', {}), 'ok'
    except (OSError, ValueError) as err:
        print(f'Could not read {path}: {err}')
        return {}, 'unreadable'


STATION_THRESHOLDS, STATION_THRESHOLDS_STATUS = load_station_thresholds()


def band_for_discharge(discharge, gauge):
    """Compare a discharge against the gauge's own historical percentiles."""
    if discharge >= gauge['discharge_p95']:
        return 'warn', f"at or above the gauge's 95th percentile ({gauge['discharge_p95']:,.0f} m3/s)"
    if discharge >= gauge['discharge_p80']:
        return 'watch', f"at or above the gauge's 80th percentile ({gauge['discharge_p80']:,.0f} m3/s)"
    return "normal", "within the gauge's usual range"


def nearest_gauge(lat, lon, max_distance_km=350.0):
    best_name, best_distance = None, None
    for name, gauge in STATION_THRESHOLDS.items():
        gap = distance_km(lat, lon, gauge['lat'], gauge['lon'])
        if best_distance is None or gap < best_distance:
            best_name, best_distance = name, gap
    if best_name is None or best_distance > max_distance_km:
        return None, None
    return best_name, best_distance


def fetch_river_forecast(lat, lon, forecast_days=7):
    """GloFAS discharge forecast: one past day for context plus the next week."""
    url = ('https://flood-api.open-meteo.com/v1/flood?latitude=%.4f&longitude=%.4f'
           '&daily=river_discharge&past_days=1&forecast_days=%d'
           % (lat, lon, forecast_days))
    request = urllib.request.Request(url, headers={'User-Agent': 'RisingWaters/2.0'})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode('utf-8'))


@app.route('/api/river-outlook', methods=['GET'])
@login_required
def api_river_outlook():
    """Seven-day discharge outlook for the gauge nearest the given coordinates.

    Bands are relative to the gauge's own collected history (p80 = watch,
    p95 = warn), so the same number does not mean the same thing on every river.
    Responses are cached per gauge for RIVER_OUTLOOK_CACHE_TTL seconds because the
    upstream forecast updates at most a few times a day.
    """
    try:
        lat = float(request.args.get('lat', ''))
        lon = float(request.args.get('lon', ''))
        if math.isnan(lat) or math.isinf(lat) or math.isnan(lon) or math.isinf(lon):
            raise ValueError
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid lat/lon coordinates."}), 400

    wait = rate_limit_exceeded('river-outlook', 30, 300)
    if wait:
        return jsonify({"success": False,
                        "error": f"Too many outlook requests. Try again in {wait} seconds."}), 429

    name, distance = nearest_gauge(lat, lon)
    if name is None:
        return jsonify({"success": False,
                        "error": "No monitored gauge within 350 km of these coordinates."}), 404

    cached = _RIVER_CACHE.get(name)
    now = datetime.now(timezone.utc)
    if cached and (now - cached['fetched_at']).total_seconds() < RIVER_OUTLOOK_CACHE_TTL:
        payload = dict(cached['payload'])
        payload['cached'] = True
        return jsonify(payload)

    gauge = STATION_THRESHOLDS[name]
    try:
        forecast = fetch_river_forecast(gauge['lat'], gauge['lon'])
    except (OSError, ValueError) as err:
        print(f'River forecast failed for {name}: {err}')
        return jsonify({"success": False,
                        "error": "The discharge forecast service is unreachable right now. "
                                 "Try again shortly."}), 502

    days = forecast.get('daily') or {}
    dates = days.get('time') or []
    flows = days.get('river_discharge') or []
    outlook = []
    for day, discharge in zip(dates, flows):
        if discharge is None:
            continue
        band, reason = band_for_discharge(float(discharge), gauge)
        outlook.append({'date': day, 'discharge': round(float(discharge), 1),
                        'band': band, 'reason': reason})

    payload = {
        "success": True,
        "gauge": {"name": name, "basin": gauge['basin'],
                  "lat": gauge['lat'], "lon": gauge['lon']},
        "distance_km": round(distance, 0),
        "thresholds": {key: gauge[key] for key in
                       ('discharge_p50', 'discharge_p80', 'discharge_p90', 'discharge_p95')},
        "days": outlook,
        "fetched_at": now.strftime('%Y-%m-%d %H:%M:%SZ'),
        "source": "Open-Meteo Flood API (GloFAS forecast), bands vs this gauge's 2015-2024 history",
        "cached": False,
    }
    _RIVER_CACHE[name] = {'fetched_at': now, 'payload': payload}
    _OUTLOOK_LAST_FETCH['river_forecast'] = payload['fetched_at']
    return jsonify(payload)


ALERT_BANDS = ('watch', 'warn')


def band_rank(band):
    """Order bands so subscriptions can compare them."""
    return {'normal': 0, 'watch': 1, 'warn': 2}.get(band, 0)


def state_gauge(state):
    """The in-state gauge that represents a state, or None when it has none.

    derive_state_profiles.py only assigns a gauge that physically sits inside the
    state, so None here means "not covered" - never a neighbour's river.
    """
    reference = (_STATE_PROFILE_REFERENCES or {}).get(state) or {}
    if reference.get('supported') is False:
        return None
    return reference.get('station')


def supported_states():
    """States with an in-state gauge; everything else is explicitly uncovered."""
    return {state for state in STATES if state_gauge(state)}


def state_support_reason(state):
    """Why a state has no gauge, for the UI and API to explain instead of guessing."""
    reference = (_STATE_PROFILE_REFERENCES or {}).get(state) or {}
    if reference.get('supported') is not False:
        return None
    reason = reference.get('reason') or 'no in-state gauge'
    collect = reference.get('collect_defined') or []
    if collect:
        return f'{reason}: {", ".join(collect)} is defined but not collected yet'
    add_new = reference.get('add_new')
    return f'{reason}. {add_new}' if add_new else reason


def state_outlook_band(state):
    """Worst discharge band over the next 3 days for a state's reference gauge.

    Reuses the same gauge thresholds and GloFAS forecast as /api/river-outlook,
    so an alert and the outlook panel can never disagree.
    """
    name = state_gauge(state)
    if not name or name not in STATION_THRESHOLDS:
        return None, 'no gauge for this state'
    gauge = STATION_THRESHOLDS[name]
    try:
        forecast = fetch_river_forecast(gauge['lat'], gauge['lon'], forecast_days=3)
    except (OSError, ValueError) as err:
        print(f'Alert outlook failed for {name}: {err}')
        return None, 'forecast unavailable'
    flows = (forecast.get('daily') or {}).get('river_discharge') or []
    worst_band, worst_reason, worst_flow = 'normal', "within the gauge's usual range", None
    for discharge in flows:
        if discharge is None:
            continue
        band, reason = band_for_discharge(float(discharge), gauge)
        if band_rank(band) > band_rank(worst_band):
            worst_band, worst_reason, worst_flow = band, reason, round(float(discharge), 1)
    return {'band': worst_band, 'reason': worst_reason, 'discharge': worst_flow,
            'gauge': name}, 'ok'


# --- IP geolocation fallback -------------------------------------------------
# The browser used to call a public IP API directly, which CORS, ad-blockers and
# per-IP free-tier limits all break. Resolving server-side also lets us drop the
# loopback address that a local request would otherwise send (providers answer
# "private range" for 127.0.0.1, which used to surface as the opaque
# "Could not resolve location via GPS or IP" message).
IP_GEO_PROVIDERS = (
    ('ipwho.is', 'https://ipwho.is/{ip}', 'ipwho'),
    ('geojs', 'https://get.geojs.io/v1/ip/geo.json', 'geojs'),
    ('ipinfo', 'https://ipinfo.io/json', 'ipinfo'),
)
PRIVATE_IPV4 = (re.compile(r'^10\.'), re.compile(r'^127\.'), re.compile(r'^192\.168\.'),
                re.compile(r'^172\.(1[6-9]|2\d|3[01])\.'), re.compile(r'^169\.254\.'))


def _is_private_ip(value):
    """Loopback, link-local and RFC1918 addresses are not routable for a geo lookup."""
    text = (value or '').strip()
    if not text:
        return True
    if text in ('::1', 'localhost') or text.startswith('::ffff:127.'):
        return True
    if ':' in text:  # IPv6: only the loopback is special-cased above
        return False
    return any(pattern.match(text) for pattern in PRIVATE_IPV4)


def _geolocation_client_ip():
    """Client IP for the lookup, honouring X-Forwarded-For only behind a trusted proxy."""
    forwarded = (request.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
    if TRUST_PROXY and forwarded and not _is_private_ip(forwarded):
        return forwarded, 'x-forwarded-for'
    remote = request.remote_addr or ''
    return remote, 'remote_addr'


def _pick(payload, *keys):
    for key in keys:
        if isinstance(payload, dict) and payload.get(key) not in (None, ''):
            return payload.get(key)
    return None


def _parse_ip_provider(name, payload):
    """Return (lat, lon, city, state) or raise ValueError; shapes differ per provider."""
    if name == 'ipwho':
        if payload.get('success') is False:
            raise ValueError(str(payload.get('message') or 'ipwho.is failure'))
        lat, lon = _pick(payload, 'latitude'), _pick(payload, 'longitude')
        city, region = _pick(payload, 'city'), _pick(payload, 'region')
    elif name == 'geojs':
        lat, lon = _pick(payload, 'latitude'), _pick(payload, 'longitude')
        city, region = _pick(payload, 'city'), _pick(payload, 'region')
    elif name == 'ipinfo':
        location = str(_pick(payload, 'loc') or '')
        if ',' not in location:
            raise ValueError('ipinfo payload has no loc field')
        lat, lon = location.split(',', 1)
        city, region = _pick(payload, 'city'), _pick(payload, 'region')
    else:
        raise ValueError(f'unknown provider {name}')
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise ValueError('provider returned non-numeric coordinates')
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or (lat == 0.0 and lon == 0.0):
        raise ValueError('provider returned coordinates outside the valid range')
    return lat, lon, city, region


def ip_geolocate(ip, timeout=4.0, opener=None):
    """Try each keyless provider in order. Returns (result, attempts)."""
    opener = opener or urllib.request.urlopen
    attempts = []
    for label, template, parser in IP_GEO_PROVIDERS:
        url = template.format(ip=ip) if '{ip}' in template else template
        if '{ip}' not in template and _is_private_ip(ip):
            url = template  # geojs/ipinfo resolve the caller's own egress IP
        elif '{ip}' in template and _is_private_ip(ip):
            url = template.format(ip='')
        try:
            request = urllib.request.Request(url, headers={
                'User-Agent': 'RisingWaters/2.0 (+flood prediction)',
                'Accept': 'application/json'})
            with opener(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode('utf-8'))
            lat, lon, city, region = _parse_ip_provider(parser, payload)
            attempts.append({'provider': label, 'status': 'ok'})
            return {'lat': round(lat, 4), 'lon': round(lon, 4), 'city': city,
                    'state': region, 'source': 'ip', 'provider': label,
                    'client_ip': ip or None}, attempts
        except Exception as error:  # timeout, 429, bad payload: try the next provider
            attempts.append({'provider': label, 'status': 'failed',
                             'error': f'{type(error).__name__}: {error}'})
            continue
    return None, attempts


@app.route('/api/geolocate', methods=['GET'])
def api_geolocate():
    """Server-side IP fallback for the "Use my location" button."""
    wait = rate_limit_exceeded('geolocate', 30, 300)
    if wait:
        return jsonify({"success": False, "error_code": "rate_limited",
                        "error": f"Too many location lookups. Try again in {wait} seconds."}), 429
    ip, source = _geolocation_client_ip()
    # A loopback or private address is useless to a geo provider: pass nothing so the
    # provider resolves this machine's public egress IP instead of rejecting a LAN range.
    lookup_ip = '' if _is_private_ip(ip) else ip
    result, attempts = ip_geolocate(lookup_ip)
    if not result:
        return jsonify({
            "success": False, "error_code": "providers_unavailable",
            "error": ("Location services could not be reached (offline, blocked by a "
                      "firewall, or all providers rate-limited). Enter the location manually."),
            "client_ip": ip or None, "ip_source": source, "attempts": attempts}), 502
    result.update({"success": True, "ip_source": source, "client_ip": ip or None,
                   "attempts": attempts})
    return jsonify(result)

@app.route('/api/alerts/subscribe', methods=['POST'])
@login_required
def api_alert_subscribe():
    """Subscribe to flood-band emails for one state."""
    wait = rate_limit_exceeded('alert-subscribe', 20, 3600)
    if wait:
        return jsonify({"success": False,
                        "error": f"Too many subscription changes. Try again in {wait} seconds."}), 429
    try:
        data = json_body()
    except (TypeError, ValueError) as err:
        return jsonify({"success": False, "error": f"Invalid JSON body: {err}"}), 400
    state = str(data.get('state') or '').strip()
    if state not in STATES:
        return jsonify({"success": False, "error": "Unknown state."}), 400
    if not state_gauge(state):
        return jsonify({"success": False,
                        "error": f"{state} has no in-state river gauge yet, so no flood "
                                 f"outlook can be issued for it: {state_support_reason(state)}"}), 400
    min_band = str(data.get('min_band') or 'watch').strip().lower()
    if min_band not in ALERT_BANDS:
        return jsonify({"success": False, "error": "min_band must be 'watch' or 'warn'."}), 400

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        existing = cursor.execute(
            'SELECT Alert_ID FROM alert_subscriptions WHERE User_ID = ? AND State = ?',
            (session['user_id'], state)).fetchone()
        if existing:
            cursor.execute('UPDATE alert_subscriptions SET Min_Band = ? WHERE Alert_ID = ?',
                           (min_band, existing['Alert_ID']))
        else:
            cursor.execute(
                # ON CONFLICT works on SQLite 3.24+ and PostgreSQL alike: subscribing
                # twice updates the band instead of raising a 500 on the unique key.
                'INSERT INTO alert_subscriptions (User_ID, State, Min_Band) VALUES (?, ?, ?) '
                'ON CONFLICT (User_ID, State) DO UPDATE SET Min_Band = excluded.Min_Band',
                (session['user_id'], state, min_band))
        conn.commit()
        return jsonify({"success": True, "state": state, "min_band": min_band,
                        "message": f"You will be emailed when {state} reaches {min_band}."})
    except Exception as err:
        return jsonify({"success": False, "error": f"Could not save the subscription: {err}"}), 500
    finally:
        if conn is not None:
            conn.close()


@app.route('/api/alerts/unsubscribe', methods=['POST'])
@login_required
def api_alert_unsubscribe():
    """Remove one state subscription."""
    wait = rate_limit_exceeded('alert-unsubscribe', 20, 3600)
    if wait:
        return jsonify({"success": False,
                        "error": f"Too many subscription changes. Try again in {wait} seconds."}), 429
    try:
        data = json_body()
    except (TypeError, ValueError) as err:
        return jsonify({"success": False, "error": f"Invalid JSON body: {err}"}), 400
    state = str(data.get('state') or '').strip()
    conn = None
    try:
        conn = get_db_connection()
        conn.cursor().execute(
            'DELETE FROM alert_subscriptions WHERE User_ID = ? AND State = ?',
            (session['user_id'], state))
        conn.commit()
        return jsonify({"success": True, "state": state, "message": f"Subscription for {state} removed."})
    except Exception as err:
        return jsonify({"success": False, "error": f"Could not remove the subscription: {err}"}), 500
    finally:
        if conn is not None:
            conn.close()


@app.route('/api/alerts/mine', methods=['GET'])
@login_required
def api_alert_mine():
    """List the signed-in user's subscriptions."""
    conn = None
    try:
        conn = get_db_connection()
        rows = conn.cursor().execute(
            'SELECT State, Min_Band, Last_Sent_On FROM alert_subscriptions '
            'WHERE User_ID = ? ORDER BY State', (session['user_id'],)).fetchall()
        return jsonify({"success": True, "subscriptions": [
            {'state': row['State'], 'min_band': row['Min_Band'],
             'last_sent_on': row['Last_Sent_On']} for row in rows]})
    except Exception as err:
        return jsonify({"success": False, "error": f"Could not read subscriptions: {err}"}), 500
    finally:
        if conn is not None:
            conn.close()


@app.route('/healthz')
def healthz():
    """Cheap liveness probe: process is up. Deliberately touches nothing else."""
    return jsonify({
        "status": "ok",
        "model_loaded": model is not None,
        "model_name": ACTIVE_MODEL_NAME,
        "database_backend": database.backend_name(),
        "sentry": SENTRY_ACTIVE,
    })


@app.errorhandler(database.DatabaseUnavailable)
def _handle_database_unavailable(error):
    """No persistent database in production: say so instead of writing to a throwaway file."""
    message = str(error)
    if request.path.startswith('/api/'):
        return jsonify({"success": False, "error": message,
                        "database": {"ok": False, "reason": message}}), 503
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Database not configured</title></head><body style="font-family:system-ui;max-width:42rem;margin:4rem auto;line-height:1.6">
<h1>Database not configured</h1>
<p>{message}</p>
<p>Public pages still work. Registration, login, prediction history and alerts need a
persistent database.</p></body></html>""", 503


@app.route('/readyz')
def readyz():
    """Readiness: can this instance actually serve a prediction right now?

    Checks the database round trip, the model artifacts, and the JSON policy/profile files
    the decision layer depends on. Returns 503 with per-component detail so a load balancer
    takes the instance out of rotation instead of sending it traffic it cannot answer.
    """
    components = {}

    try:
        components['database'] = {'ok': database.health(), 'backend': database.backend_name()}
        reason = database.health_reason() if hasattr(database, 'health_reason') else None
        if reason:
            components['database']['reason'] = reason
        else:
            schema_ok, schema_detail = database.schema_status()
            components['database']['schema'] = {'ok': schema_ok}
            if schema_detail:
                components['database']['schema']['reason'] = schema_detail
            if _SCHEMA_STATE['error']:
                components['database']['schema']['bootstrap_error'] = _SCHEMA_STATE['error']
            components['database']['ok'] = bool(components['database']['ok'] and schema_ok)
    except Exception as error:
        components['database'] = {'ok': False, 'backend': database.backend_name(),
                                  'error': f'{type(error).__name__}: {error}'}

    components['secret_key'] = {
        'ok': SECRET_KEY_SOURCE == 'environment',
        'source': SECRET_KEY_SOURCE,
        **({} if SECRET_KEY_SOURCE == 'environment' else
           {'reason': 'SECRET_KEY is not set in the environment: sessions will not survive a '
                      'restart or a second instance. Set it in the deployment settings.'}),
    }

    components['model'] = {
        'ok': model is not None and scaler is not None,
        'loaded': model is not None,
        'features': len(MODEL_FEATURES),
        'name': ACTIVE_MODEL_NAME,
    }

    artifacts = {}
    for label, path in (('decision_policy',
                         os.environ.get('DECISION_POLICY_PATH')
                         or project_path('data', 'dated', 'decision_policy.json')),
                        ('state_profiles',
                         os.environ.get('STATE_PROFILES_PATH')
                         or project_path('data', 'dated', 'state_profiles.json'))):
        try:
            with open(path, encoding='utf-8') as handle:
                json.load(handle)
            artifacts[label] = True
        except Exception as error:
            artifacts[label] = f'{type(error).__name__}: {error}'
    components['artifacts'] = {'ok': all(value is True for value in artifacts.values()),
                               'files': artifacts}

    ready = all(component.get('ok') for component in components.values())
    body = {'status': 'ready' if ready else 'not_ready', 'components': components,
            'model_loaded': model is not None}
    return jsonify(body), (200 if ready else 503)


def load_model_report():
    """The measured dashboard payload written by build_model_report.py."""
    path = os.environ.get('MODEL_REPORT_PATH') or project_path('data', 'dated', 'model_report.json')
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError) as err:
        print(f"Could not read {path}: {err}")
        return {}


@app.route('/api/model-transparency', methods=['GET'])
@login_required
def api_model_transparency():
    """Every dashboard number, read live from the committed artifacts.

    The page renders this exact payload, so template and API can never disagree and no
    metric is ever typed into HTML or JavaScript.
    """
    try:
        payload = model_transparency.build_payload()
    except Exception as error:  # a corrupt artifact must be visible, not a blank page
        return jsonify({"success": False,
                        "error": f"Could not read the transparency artifacts: {error}"}), 500
    return jsonify(payload)


@app.route('/model-performance')
@login_required
def model_performance():
    """Honest model dashboard: real-flood yardsticks, calibration and coverage."""
    try:
        payload = model_transparency.build_payload()
    except Exception as error:
        payload = {'success': False, 'error': str(error), 'states': [],
                   'yardsticks': {}, 'calibration': {}, 'freshness': {}, 'caveats': []}
    return render_template('model_performance.html', data=payload)


@app.route('/atlas')
@login_required
def atlas():
    """State-by-state atlas: reference gauge, thresholds, live outlook on demand."""
    entries = []
    for state in STATES:
        reference = (_STATE_PROFILE_REFERENCES or {}).get(state) or {}
        gauge_name = reference.get('station')
        gauge = STATION_THRESHOLDS.get(gauge_name) if gauge_name else None
        entry = {'state': state, 'gauge': gauge_name or 'no monitored gauge',
                 'distance_km': reference.get('distance_km', '-'),
                 'lat': gauge['lat'] if gauge else None,
                 'lon': gauge['lon'] if gauge else None,
                 'p80': gauge['discharge_p80'] if gauge else 0,
                 'p95': gauge['discharge_p95'] if gauge else 0,
                 'cost_cutoff': None, 'helpline': STATE_EMERGENCY_CONTACTS.get(
                     state, STATE_EMERGENCY_CONTACTS['Default'])['helpline']}
        state_policy = (DECISION_POLICY.get('states') or {}).get(state) or {}
        entry['cost_cutoff'] = state_policy.get('cost_cutoff', '-')
        entry['supported'] = bool(state_gauge(state))
        entry['support_reason'] = state_support_reason(state)
        entries.append(entry)
    atlas_meta = atlas_service.load()
    summary = {'available': bool(atlas_meta.get('available')),
               'states': len(atlas_meta.get('states') or []),
               'districts': sum(len(item.get('districts') or [])
                                for item in atlas_meta.get('states') or []),
               'blocks': sum(len(district.get('blocks') or [])
                             for item in atlas_meta.get('states') or []
                             for district in (item.get('districts') or [])),
               'villages': sum(len(block.get('villages') or [])
                               for item in atlas_meta.get('states') or []
                               for district in (item.get('districts') or [])
                               for block in (district.get('blocks') or [])),
               'village_layer': atlas_meta.get('village_layer'),
               'source': atlas_meta.get('source')}
    return render_template('atlas.html', states=entries, atlas=summary)


@app.route('/api/atlas/hierarchy', methods=['GET'])
@login_required
def api_atlas_hierarchy():
    """Cascading administrative children: states -> districts -> blocks -> villages."""
    state = (request.args.get('state') or '').strip() or None
    district = (request.args.get('district') or '').strip() or None
    block = (request.args.get('block') or '').strip() or None
    payload, error = atlas_service.hierarchy(state, district, block)
    if payload is None:
        return jsonify({"success": False, "error": error}), 404
    return jsonify({"success": True, **payload})


@app.route('/api/atlas/search', methods=['GET'])
@login_required
def api_atlas_search():
    """Case-insensitive prefix/substring search across every administrative level."""
    query = (request.args.get('q') or '').strip()
    if len(query) < atlas_service.MIN_QUERY:
        return jsonify({"success": False,
                        "error": f'Type at least {atlas_service.MIN_QUERY} characters.'}), 400
    wait = rate_limit_exceeded('atlas-search', 60, 60)
    if wait:
        return jsonify({"success": False,
                        "error": f"Too many searches. Try again in {wait} seconds."}), 429
    try:
        limit = int(request.args.get('limit') or atlas_service.SEARCH_LIMIT_DEFAULT)
    except ValueError:
        limit = atlas_service.SEARCH_LIMIT_DEFAULT
    return jsonify({"success": True, **atlas_service.search(query, limit)})


@app.route('/api/atlas/hydrology', methods=['GET'])
@login_required
def api_atlas_hydrology():
    """Per-state hydrological association coverage, read from the built atlas artifact.

    No gauge, no weather and no forecast request is made here: this is a provenance summary
    of how each state's districts relate to the gauges that exist.
    """
    state = (request.args.get('state') or '').strip() or None
    wait = rate_limit_exceeded('atlas-hydrology', 60, 60)
    if wait:
        return jsonify({"success": False,
                        "error": f"Too many requests. Try again in {wait} seconds."}), 429
    payload, error = atlas_service.hydrology(state)
    if payload is None:
        return jsonify({"success": False, "error": error}), 404
    return jsonify({"success": True, **payload})


@app.route('/api/atlas/detail', methods=['GET'])
@login_required
def api_atlas_detail():
    """Full profile for one locality, including the cached outlook for its gauge.

    The outlook is read from the existing per-gauge cache only: opening a place must never
    fan out into fresh Open-Meteo requests.
    """
    state = (request.args.get('state') or '').strip()
    district = (request.args.get('district') or '').strip() or None
    block = (request.args.get('block') or '').strip() or None
    village = (request.args.get('village') or '').strip() or None
    if not state:
        return jsonify({"success": False, "error": "state is required."}), 400
    detail, error = atlas_service.detail(state, district, block, village)
    if detail is None:
        return jsonify({"success": False, "error": error}), 404

    gauge = detail.get('nearest_gauge')
    outlook = {'available': False,
               'reason': 'No gauge is linked to this place yet.'}
    if gauge:
        cached = _RIVER_CACHE.get(gauge)
        age = None
        if cached:
            age = (datetime.now(timezone.utc) - cached['fetched_at']).total_seconds()
        if cached and age is not None and age < RIVER_OUTLOOK_CACHE_TTL:
            outlook = {'available': True, 'cached': True,
                       'age_seconds': int(age), 'gauge': gauge,
                       'days': cached['payload'].get('days') or [],
                       'fetched_at': cached['payload'].get('fetched_at')}
        else:
            outlook = {'available': False, 'gauge': gauge,
                       'reason': 'The 7-day outlook for this gauge has not been loaded in '
                                 'this session yet. Open the outlook loader to fetch it.'}
    detail['outlook'] = outlook
    return jsonify({"success": True, **detail})


@app.route('/api/reservoir-status', methods=['GET'])
@login_required
def api_reservoir_status():
    """Reservoir context for the nearest dam to the given coordinates.

    Reads a local snapshot (data/reservoir/reservoir_levels.csv). With no snapshot
    the response says so plainly instead of inventing a level.
    """
    try:
        lat = float(request.args.get('lat', ''))
        lon = float(request.args.get('lon', ''))
        if math.isnan(lat) or math.isinf(lat) or math.isnan(lon) or math.isinf(lon):
            raise ValueError
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid lat/lon coordinates."}), 400
    payload = reservoir_feed.status_for(lat, lon)
    return jsonify(dict(payload, success=True))


@app.route('/api/data-status')
@login_required
def api_data_status():
    """Freshness of every external dependency, so stale feeds are visible.

    Pattern adopted from neervazhvu.org: their issue tracker showed scraped feeds
    going stale silently, so each feed reports its age instead of failing quietly.
    """
    def file_age(path):
        if not os.path.exists(path):
            return {'present': False}
        modified = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)
        return {'present': True,
                'updated_at': modified.strftime('%Y-%m-%d %H:%M:%SZ'),
                'age_hours': round((datetime.now(timezone.utc) - modified).total_seconds() / 3600, 1)}

    outlook_cache = {}
    now = datetime.now(timezone.utc)
    for name, entry in _RIVER_CACHE.items():
        outlook_cache[name] = {'fetched_at': entry['payload'].get('fetched_at'),
                               'age_minutes': round((now - entry['fetched_at']).total_seconds() / 60, 1)}
    return jsonify({
        "success": True,
        "sources": {
            'model': {
                'file': 'models/flood_model.pkl', **file_age(MODEL_PATH),
                'active_model': ACTIVE_MODEL_NAME},
            'state_profiles': {
                'file': 'data/dated/state_profiles.json',
                'status': STATE_PROFILE_SOURCE, **file_age(project_path('data', 'dated', 'state_profiles.json'))},
            'station_thresholds': {
                'gauges': len(STATION_THRESHOLDS), 'status': STATION_THRESHOLDS_STATUS,
                **file_age(project_path('data', 'dated', 'station_thresholds.json'))},
            'river_forecast_cache': outlook_cache or {'note': 'no outlook requested yet'},
        },
        "external": {
            'weather_forecast': 'fetched by the browser from open-meteo.com (client-side)',
            'river_discharge_forecast': 'fetched server-side from the Open-Meteo Flood API, '
                                        'cached %d s per gauge' % RIVER_OUTLOOK_CACHE_TTL,
            'reverse_geocoding': 'fetched by the browser from bigdatacloud.net (client-side)',
            'rate_limits': 'the free Open-Meteo tier throttles bursts; collectors back off on HTTP 429',
        },
    })

# Prediction Interfaces (RBAC Guarded)
@app.route('/Predict')
@login_required
@role_required(['Admin', 'Meteorologist', 'Local Authority', 'Normal User'])
def predict():
    """Renders early warning inputs interface"""
    return render_template('index.html', states=STATES)

@app.route('/chance')
@login_required
@role_required(['Admin', 'Meteorologist', 'Local Authority', 'Normal User'])
def chance():
    """Renders danger warnings result"""
    try:
        prob_num = max(0.0, min(100.0, float(request.args.get('prob', '100.0'))))
        prob = f"{prob_num:.1f}"
    except (TypeError, ValueError):
        prob = "100.0"
    return render_template('chance.html', prob=prob)

@app.route('/no_chance')
@login_required
@role_required(['Admin', 'Meteorologist', 'Local Authority', 'Normal User'])
def no_chance():
    """Renders safe status result"""
    try:
        prob_num = max(0.0, min(100.0, float(request.args.get('prob', '0.0'))))
        prob = f"{prob_num:.1f}"
    except (TypeError, ValueError):
        prob = "0.0"
    return render_template('no_chance.html', prob=prob)

# Decision cutoffs, measured on REAL reported floods (Dartmouth/GFD catalog, 2018
# out-of-time year, 66 flood days - run evaluate_on_real_floods.py): cutoff 0.12
# gives precision 0.88 / recall 0.44, against 0.93 / 0.38 at the old 0.25. The
# recall-first point is 0.05 (0.46 / 0.46). Re-measure after any model change.
FLOOD_DECISION_THRESHOLD = float(os.environ.get('FLOOD_DECISION_THRESHOLD', '0.12'))
RISK_WATCH_THRESHOLD = float(os.environ.get('RISK_WATCH_THRESHOLD', '0.06'))
RISK_WARN_THRESHOLD = float(os.environ.get('RISK_WARN_THRESHOLD', '0.25'))

# 'global' keeps the cutoff measured on real reported floods; 'state' opts into
# the per-state cost-weighted cutoffs from calibrate_decision_policy.py.
DECISION_POLICY_MODE = os.environ.get('DECISION_POLICY', 'global').strip().lower()
DECISION_POLICY = load_decision_policy()


_REGIONAL_CALIBRATOR = None
_REGIONAL_CALIBRATOR_CHECKED = False


def regional_calibrator():
    """The per-state calibrator, loaded once, and only if it was actually promoted.

    regional_calibrator.py writes models/regional_calibrator.pkl together with a report
    whose ``promoted`` flag is set by the ablation gate. When the gate refused it (and it
    did: per-state curves improved proxy holdout calibration but degraded real-flood
    ranking), this returns None and the locked sigmoid stays in charge.
    """
    global _REGIONAL_CALIBRATOR, _REGIONAL_CALIBRATOR_CHECKED
    if _REGIONAL_CALIBRATOR_CHECKED:
        return _REGIONAL_CALIBRATOR
    _REGIONAL_CALIBRATOR_CHECKED = True
    try:
        import regional_calibrator as regional
        calibrator = regional.RegionalCalibrator.load(REGIONAL_CALIBRATOR_PATH)
        if calibrator is not None and (calibrator.report or {}).get('promoted'):
            _REGIONAL_CALIBRATOR = calibrator
            print('Regional per-state calibrator active')
        elif calibrator is not None:
            print('Regional calibrator present but not promoted; using the locked sigmoid')
    except Exception as err:  # a missing or unreadable artifact must never break serving
        print(f'Regional calibrator unavailable: {err}')
        _REGIONAL_CALIBRATOR = None
    return _REGIONAL_CALIBRATOR


def calibrate_probability(raw_probability, state):
    """Apply the per-state calibrator when it is active; otherwise pass the value through.

    ``state`` may be None or an unseen name: the calibrator routes those to its global
    curve, and with no active calibrator this is the identity function.
    """
    calibrator = regional_calibrator()
    if calibrator is None:
        return raw_probability
    return float(calibrator.apply(raw_probability, state)[0])


def resolve_decision_policy(state):
    """Return (threshold, source, conformal_half_width) for this state."""
    conformal = DECISION_POLICY.get('conformal') or {}
    try:
        half_width = float(conformal.get('half_width') or 0.0)
    except (TypeError, ValueError):
        half_width = 0.0
    if DECISION_POLICY_MODE == 'state':
        entry = (DECISION_POLICY.get('states') or {}).get(state) or {}
        try:
            cutoff = float(entry.get('cost_cutoff'))
        except (TypeError, ValueError):
            cutoff = None
        if cutoff is not None and 0.0 < cutoff < 1.0:
            return cutoff, 'state-cost', half_width
    return FLOOD_DECISION_THRESHOLD, 'global', half_width

BASE_MODEL_FEATURES = [
    'Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity',
    'Temperature', 'River Water Level', 'Drainage Capacity', 'Water Flow',
    'Reservoir Level', 'Soil Moisture'
]


def _model_feature_list(meta):
    """The feature order the scaler was fitted with, read from model_meta.json.

    A model promoted with HydroBASINS upstream features needs 18 columns in the exact
    training order; hardcoding 10 would silently mismatch (or 500) at inference time.
    """
    sequence = (meta or {}).get('features_sequence') or []
    sequence = [str(name) for name in sequence if name]
    if len(sequence) < len(BASE_MODEL_FEATURES):
        return list(BASE_MODEL_FEATURES)
    return sequence


MODEL_FEATURES = _model_feature_list(MODEL_METADATA)
MODEL_USES_UPSTREAM = any(name in upstream_features.FEATURES for name in MODEL_FEATURES)

INPUT_BOUNDS = {
    'Annual_Rainfall': (0.0, 10000.0),
    'Seasonal_Rainfall': (0.0, 10000.0),
    'Cloud_Cover': (0.0, 100.0),
    'Humidity': (0.0, 100.0),
    'Temperature': (-30.0, 65.0),
    'River_Water_Level': (0.0, 40.0),
    'Drainage_Capacity': (0.0, 100.0),
    # Large rivers exceed 30,000 m3/s in monsoon (Brahmaputra at Tezpur: ~33,000),
    # so the old 10,000 cap rejected real observations.
    'Water_Flow': (0.0, 250000.0),
    'Reservoir_Level': (0.0, 120.0),
    'Soil_Moisture': (0.0, 100.0),
}


_COORDINATE_PATTERN = re.compile(
    r'^\s*(-?\d{1,2}(?:\.\d+)?)\s*°?\s*([NSns])?\s*[, ]\s*'
    r'(-?\d{1,3}(?:\.\d+)?)\s*°?\s*([EWew])?\s*$')


def _station_state_map():
    """station name -> state, from the profile references."""
    return {reference.get('station'): state
            for state, reference in (_STATE_PROFILE_REFERENCES or {}).items()
            if reference.get('station')}


def nearest_reference_state(lat, lon, max_distance_km=350.0):
    """Nearest STATE REFERENCE gauge's state for a coordinate pair.

    Only reference gauges count: the nearest of all 56 gauges is often a
    non-reference station with no state attached (e.g. Guwahati city resolves to
    the Guwahati gauge, not to Assam's reference at Tezpur).
    """
    station_states = _station_state_map()
    best_state, best_distance = None, None
    for name, gauge in STATION_THRESHOLDS.items():
        state = station_states.get(name)
        if not state:
            continue
        gap = distance_km(lat, lon, gauge['lat'], gauge['lon'])
        if best_distance is None or gap < best_distance:
            best_state, best_distance = state, gap
    if best_state is None or best_distance > max_distance_km:
        return None, None
    return best_state, round(best_distance, 0)


def resolve_state_label(label):
    """Turn whatever the caller sent as State/Location into (state, display, source).

    The map picker and geolocator submit labels like '17.7397°N, 83.3134°E'
    or 'Kathmandu, Nepal', so anything that is not a state name must still work:

    - a state name (case-insensitive) -> that state
    - coordinates with a gauge within 350 km -> that gauge's state
    - anything else -> 'Custom Region', keeping the caller's label for display
    """
    text = str(label or '').strip()[:80]
    if not text:
        return 'Custom Region', 'Custom Region', 'custom'
    matches = [name for name in STATES if name.lower() == text.lower()]
    if matches:
        return matches[0], matches[0], 'state'
    if text != 'Custom Region':
        coordinate = _COORDINATE_PATTERN.match(text)
        if coordinate:
            latitude = float(coordinate.group(1))
            if (coordinate.group(2) or '').upper() == 'S':
                latitude = -latitude
            longitude = float(coordinate.group(3))
            if (coordinate.group(4) or '').upper() == 'W':
                longitude = -longitude
            if -90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0:
                state, _name = nearest_reference_state(latitude, longitude)
                if state:
                    return state, state, 'coordinates'
                return 'Custom Region', text, 'coordinates'
    return 'Custom Region', text, 'custom'


def location_gauge(location):
    """The mapped gauge that represents a location, or None for an arbitrary click.

    States resolve through the same in-state reference used by the outlook; a raw
    "lat, lon" string resolves to the nearest mapped gauge within the snap distance.
    """
    text = str(location or '').strip()
    if not text:
        return None
    gauge = state_gauge(text)
    if gauge:
        return gauge
    coordinate = _COORDINATE_PATTERN.match(text)
    if coordinate:
        latitude = float(coordinate.group(1))
        if (coordinate.group(2) or '').upper() == 'S':
            latitude = -latitude
        longitude = float(coordinate.group(3))
        if (coordinate.group(4) or '').upper() == 'W':
            longitude = -longitude
        return live_features.nearest_gauge(latitude, longitude)
    # a plain state or city name: only accept it when an in-state gauge exists
    return state_gauge(text)


def _parse_prediction_inputs(raw):
    """Parse and validate finite numeric weather/hydrology fields.

    Returns (inputs, state_key, display_label, source). state_key drives policy,
    contacts and baselines; display_label is what history shows.
    """
    parsed = {}
    for key, (low, high) in INPUT_BOUNDS.items():
        val = float(raw.get(key))
        if math.isnan(val) or math.isinf(val):
            raise ValueError(f"{key} must be a finite number.")
        if val < low or val > high:
            raise ValueError(f"{key} must be between {low} and {high}.")
        parsed[key] = val
    raw_location = raw.get('State') or raw.get('Location') or ''
    state_key, display, source = resolve_state_label(raw_location)
    return parsed, state_key, display, source


def _run_inference_and_log(inputs_dict, location, user_id, log_run=True, decision_threshold=None):
    """Run model scaling + inference and optionally log the run to SQLite."""
    if decision_threshold is None:
        decision_threshold = FLOOD_DECISION_THRESHOLD
    upstream = {'features': {}, 'context': 'not_used', 'station': None, 'reason': None}
    if MODEL_USES_UPSTREAM:
        # same HydroBASINS-weighted series and the same feature function as training;
        # missing upstream data stays NaN (XGBoost handles it) - never 0.0
        station = location_gauge(location)
        upstream = live_features.upstream_features_for(station)
    row = live_features.feature_vector(inputs_dict, upstream, MODEL_FEATURES)
    input_df = pd.DataFrame([[row[name] for name in MODEL_FEATURES]], columns=MODEL_FEATURES)
    input_scaled = scaler.transform(input_df)
    input_scaled_df = pd.DataFrame(input_scaled, columns=MODEL_FEATURES)

    if hasattr(model, 'predict_proba'):
        probabilities = model.predict_proba(input_scaled_df)[0]
        flood_probability = float(probabilities[1]) * 100.0
        prediction = 1 if (flood_probability / 100.0) > decision_threshold else 0
    else:
        prediction = int(model.predict(input_scaled_df)[0])
        flood_probability = 100.0 if prediction == 1 else 0.0

    prob_val = round(flood_probability, 1)
    confidence = "High" if prob_val > 85 or prob_val < 15 else "Medium"

    if log_run:
        conn = None
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            pred_status = "Flood Risk" if prediction == 1 else "Stable"
            now = datetime.now()
            # psycopg only reports a generated id through RETURNING, so the id comes
            # from db.insert_id instead of a bare lastrowid (which was None on Postgres
            # and made the predictions insert below fail silently).
            weather_data_id = database.insert_id(conn, '''
                INSERT INTO weather_data (
                    User_ID, Annual_Rainfall, Seasonal_Rainfall, Cloud_Cover, Humidity, Temperature,
                    River_Water_Level, Drainage_Capacity, Water_Flow, Reservoir_Level, Soil_Moisture,
                    Date, Time, Location, Prediction_Status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                user_id,
                inputs_dict['Annual_Rainfall'],
                inputs_dict['Seasonal_Rainfall'],
                inputs_dict['Cloud_Cover'],
                inputs_dict['Humidity'],
                inputs_dict['Temperature'],
                inputs_dict['River_Water_Level'],
                inputs_dict['Drainage_Capacity'],
                inputs_dict['Water_Flow'],
                inputs_dict['Reservoir_Level'],
                inputs_dict['Soil_Moisture'],
                now.strftime('%Y-%m-%d'),
                now.strftime('%H:%M:%S'),
                location,
                pred_status
            ), column='Weather_Data_ID')
            cursor.execute('''
                INSERT INTO predictions (
                    User_ID, Weather_Data_ID, Prediction, Probability, Confidence
                ) VALUES (?, ?, ?, ?, ?)
            ''', (user_id, weather_data_id, prediction, prob_val, confidence))
            conn.commit()
        except Exception as db_err:
            print(f"Database logging failure: {db_err}")
        finally:
            if conn is not None:
                conn.close()

    _run_inference_and_log.last_upstream = upstream
    return prediction, prob_val, confidence


@app.route('/api/predict', methods=['POST'])
@login_required
@role_required(['Admin', 'Meteorologist', 'Local Authority', 'Normal User'])
def api_predict():
    """Asynchronous AJAX endpoint for model run and optional DB persistent logging"""
    if model is None or scaler is None:
        return jsonify({"success": False, "error": "Machine learning pipeline is not loaded."}), 500

    try:
        data = json_body()
        inputs_dict, state_key, display_label, location_source = _parse_prediction_inputs(data)
        log_run = as_bool(data.get('log_run'), default=True)
    except (TypeError, ValueError, AttributeError) as e:
        return jsonify({"success": False, "error": f"Invalid input formats: {e}"}), 400

    decision_threshold, threshold_source, conformal_half_width = resolve_decision_policy(state_key)

    try:
        prediction, prob_val, confidence = _run_inference_and_log(
            inputs_dict, display_label, session['user_id'], log_run=log_run,
            decision_threshold=decision_threshold
        )
    except Exception as e:
        return jsonify({"success": False, "error": f"Model inference error: {e}"}), 500

    explanation = generate_explanation(inputs_dict, prediction, prob_val)
    baseline_annual = STATE_RAINFALL_BASELINES.get(state_key, 1500.0)
    baseline_seasonal = baseline_annual * 0.75
    entered_seasonal = inputs_dict['Seasonal_Rainfall']
    deviation = ((entered_seasonal - baseline_seasonal) / baseline_seasonal) * 100

    if deviation > 25:
        deviation_category = "Excessive Monsoon"
    elif deviation > 10:
        deviation_category = "Above Normal"
    elif deviation > -10:
        deviation_category = "Normal"
    elif deviation > -25:
        deviation_category = "Below Normal"
    else:
        deviation_category = "Deficit"

    probability_fraction = prob_val / 100.0
    if probability_fraction >= RISK_WARN_THRESHOLD:
        risk_band = "warn"
    elif probability_fraction >= RISK_WATCH_THRESHOLD:
        risk_band = "watch"
    else:
        risk_band = "normal"

    contacts = STATE_EMERGENCY_CONTACTS.get(state_key, STATE_EMERGENCY_CONTACTS['Default'])
    return jsonify({
        "success": True,
        "prediction": prediction,
        # `probability` stays a percentage (the UI appends '%'): 1.5 means 1.5%, not a
        # probability above one. Every field below states its unit explicitly so a client can
        # never compare a percentage against a 0-1 threshold by accident.
        "probability": prob_val,
        "probability_unit": "percent",
        "probability_fraction": round(prob_val / 100.0, 4),
        "risk_band": risk_band,
        "decision_threshold": round(decision_threshold, 3),
        "decision_threshold_unit": "fraction",
        "decision_threshold_percent": round(decision_threshold * 100.0, 2),
        "upstream_context": getattr(_run_inference_and_log, 'last_upstream', {}).get(
            'context', 'not_used'),
        "upstream_station": getattr(_run_inference_and_log, 'last_upstream', {}).get('station'),
        "upstream_reason": getattr(_run_inference_and_log, 'last_upstream', {}).get('reason'),
        "decision_threshold_source": threshold_source,
        "conformal_lower": round(max(0.0, prob_val / 100.0 - conformal_half_width) * 100.0, 1),
        "conformal_upper": round(min(1.0, prob_val / 100.0 + conformal_half_width) * 100.0, 1),
        "conformal_unit": "percent",
        "state": state_key,
        "location_source": location_source,
        "explanation": explanation,
        "confidence": confidence,
        "model_name": ACTIVE_MODEL_NAME,
        "model_uses_location": False,
        "deviation_percentage": round(deviation, 1),
        "deviation_category": deviation_category,
        "baseline_annual": baseline_annual,
        "baseline_seasonal": round(baseline_seasonal, 1),
        "emergency_helpline": contacts['helpline'],
        "emergency_shelters": contacts['shelters']
    })


@app.route('/predict_submit', methods=['POST'])
@login_required
@role_required(['Admin', 'Meteorologist', 'Local Authority', 'Normal User'])
def predict_submit():
    """Traditional form submission endpoint with DB persistent logging"""
    if model is None or scaler is None:
        return "Error: Machine learning pipeline is not loaded.", 500

    try:
        inputs_dict, state_key, display_label, location_source = _parse_prediction_inputs(request.form)
    except (TypeError, ValueError) as err:
        flash(f"Please check the submitted values: {err}", "error")
        return redirect(url_for('predict'))

    try:
        prediction, prob_val, _ = _run_inference_and_log(
            inputs_dict, display_label, session['user_id'], log_run=True,
            decision_threshold=resolve_decision_policy(state_key)[0]
        )
    except Exception:
        return redirect(url_for('predict'))

    if prediction == 1:
        return redirect(url_for('chance', prob=prob_val))
    return redirect(url_for('no_chance', prob=prob_val))

if __name__ == '__main__':
    # Debug mode must be opt-in: the Werkzeug debugger allows remote code execution.
    debug_enabled = os.environ.get('FLASK_DEBUG', '0') == '1'
    bind_host = os.environ.get('HOST', '127.0.0.1')
    bind_port = int(os.environ.get('PORT', '5001'))
    print(f" * Starting on http://{bind_host}:{bind_port} (debug={debug_enabled})")
    app.run(host=bind_host, port=bind_port, debug=debug_enabled)


# --- TEMPORARY: one-shot import of the legacy SQLite data. Removed after the migration. ---
@app.route('/admin/legacy-import', methods=['POST'])
def legacy_import():
    expected = os.environ.get('LEGACY_IMPORT_TOKEN', '')
    provided = request.headers.get('X-Legacy-Import-Token', '')
    if not expected or not provided or not secrets.compare_digest(expected, provided):
        return jsonify({"success": False, "error": "not found"}), 404
    import migrate_legacy_data as legacy_migration
    source = project_path('data', 'legacy', 'flood_data.bin')
    if not os.path.exists(source):
        parent = os.path.dirname(source)
        return jsonify({"success": False, "error": "legacy file missing", "source": source,
                        "parent_exists": os.path.isdir(parent),
                        "siblings": sorted(os.listdir(parent))[:10] if os.path.isdir(parent) else []}), 500
    url = os.environ.get('DATABASE_URL_UNPOOLED') or os.environ.get('DATABASE_URL', '')
    if not url:
        return jsonify({"success": False, "error": "no database configured"}), 500
    if request.args.get('mode') == 'status':
        connection = database.connect()
        try:
            users = connection.execute(
                'SELECT User_ID, Email, Role FROM users ORDER BY User_ID').fetchall()
            # CaseInsensitiveRow is a mapping: list(row) yields keys, so name the fields
            users = [[u['User_ID'], u['Email'], u['Role']] for u in users]
            counts = {}
            for table in ('predictions', 'weather_data', 'alert_subscriptions'):
                counts[table] = connection.execute(
                    f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            ranges = {}
            for table, column in (('predictions', 'Prediction_ID'),
                                  ('weather_data', 'Weather_Data_ID'),
                                  ('users', 'User_ID')):
                row = connection.execute(
                    f'SELECT MIN({column}), MAX({column}) FROM {table}').fetchone()
                ranges[table] = [row[0], row[1]]
            return jsonify({"success": True, "users": users, "counts": counts,
                            "id_ranges": ranges})
        finally:
            database.close_quietly(connection)

    if request.args.get('purge_qa') == '1':
        import migrate_legacy_data as legacy_migration
        connection = database.connect()
        try:
            counts = legacy_migration.purge_test_accounts(connection, database.IS_POSTGRES)
            return jsonify({"success": True, "purged": counts})
        finally:
            database.close_quietly(connection)

    lines = []
    apply = request.args.get('apply') == '1'
    # Run through the application's own connection: the migration must land in exactly the
    # database the app reads and writes, not a similarly-named branch behind another variable.
    connection = database.connect()
    try:
        # the deployed filesystem is read-only; sqlite needs to open a writable copy
        import shutil
        import tempfile
        writable = os.path.join(tempfile.gettempdir(), 'legacy_import.db')
        shutil.copyfile(source, writable)
        lines.append(f'copied {os.path.getsize(writable)} bytes to {writable}')
        totals = legacy_migration.migrate(writable, url, apply=apply, out=lines.append,
                                          connection=connection,
                                          is_postgres=database.IS_POSTGRES)
        return jsonify({"success": True, "applied": apply, "code": legacy_migration.CODE_VERSION,
                        "totals": totals, "log": lines})
    except Exception as err:
        return jsonify({"success": False, "error": f"{type(err).__name__}: {err}",
                        "log": lines}), 500
    finally:
        database.close_quietly(connection)
