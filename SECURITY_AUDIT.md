# Security & Code Review — Flood Prediction

Date: 2026-12-14 · Scope: `app.py`, `db_setup.py`, `train.py`, `train_improved.py`, `preprocess.py`, `locustfile.py`, `templates/`, `static/js/`, `tests/`

## Fixed

| # | Severity | Issue | Fix |
|---|---|---|---|
| 1 | Critical | The dev server ran with the interactive debugger enabled and bound to all network interfaces; that console can run code on the host | Debug is off unless `FLASK_DEBUG=1`; the bind address is `127.0.0.1` unless `HOST` is set |
| 2 | Critical | Hardcoded fallback `SECRET_KEY` in source, so anyone with the repo can forge session cookies | `SECRET_KEY` from env, else a random key persisted in git-ignored `.secret_key` |
| 3 | High | No CSRF protection on any POST route or form | `before_request` guard rejects state-changing requests whose `Origin`/`Referer` host differs |
| 4 | High | No brute-force protection on `/login` and `/register` | Per-IP sliding-window limiter (10 logins / 5 min, 10 registrations / 10 min) |
| 5 | High | Foreign keys were declared but never enforced (`PRAGMA foreign_keys` was 0), so `ON DELETE CASCADE` / `SET NULL` were silently ignored | `PRAGMA foreign_keys=ON` on every connection and in `db_setup.py` |
| 6 | High | Stale session roles: a demoted or deleted admin kept privileges until logout | `role_required` re-reads the role from the database and clears dead sessions |
| 7 | Medium | `request.get_json(force=True)` in the JSON APIs answered 500/415 for bad bodies | `json_body()` helper returns 400 on malformed or empty bodies |
| 8 | Medium | `log_run = bool(data.get('log_run', True))` logged writes even when the client sent the string `"false"` | `as_bool()` parses booleans explicitly |
| 9 | Medium | Model and DB paths were CWD-relative, so starting the app from another directory failed | All asset paths anchored to `BASE_DIR` |
| 10 | Medium | `check_password_hash` on a corrupt hash raised an exception and returned 500 | `verify_password()` returns `False` safely |
| 11 | Medium | Weak password policy (6 chars, no composition check), no email validation, unbounded field lengths | 8+ chars with a letter and a digit, email regex, length caps |
| 12 | Medium | Seeded `admin@flood.com` / `admin` default account | `ADMIN_EMAIL` / `ADMIN_PASSWORD` env, else a random password printed once |
| 13 | Medium | Unlimited request body size (memory-exhaustion DoS) | `MAX_CONTENT_LENGTH` = 1 MB |
| 14 | Low | Missing CSP and Permissions-Policy; signed-in pages were cacheable | CSP, `Permissions-Policy`, `Cache-Control: no-store` for signed-in responses |
| 15 | Low | `train.py` wrote `"best_model": best_model_name` while saving a different model, so the UI reported the wrong model | Metadata now names the model actually written |
| 16 | Low | `predict_submit` swallowed validation errors with a silent redirect | Flash message explaining the rejected value |
| 17 | Low | Alert `channels` accepted control characters | Printable-character filter |
| 18 | Low | Hardcoded load-test sign-in details in `locustfile.py` | `LOADTEST_EMAIL` / `LOADTEST_PASSWORD` env vars |
| 19 | Low | `db_setup.py` shipped with a UTF-8 BOM and created no indexes | Clean file, indexes created, `PRAGMA foreign_keys=ON` |
| 20 | Low | `requirements.txt` missed `requests`, `psutil`, `locust`, `playwright` used by the bundled scripts | Added, marked as tooling |

## Verified

- 27 tests pass (`python -m pytest tests -q`), including the new `tests/test_security.py`, which covers the CSRF guard, response headers, malformed JSON, 401 handling, login throttling and the password policy.
- Live smoke test on port 5099: login, dashboard, `/Predict`, `/history`, `/model-dashboard`, `/profile`, `/manage-users`, CSV export, favicon, `/api/predict`, `/api/chat`, `/api/cascade-simulate` and `/api/elevation` all returned the expected status codes with the new security headers. No tracebacks in the server log.
- `node --check` passes for `static/js/main.js` and `static/js/location.js`. Every server-sourced string written with `innerHTML` goes through `escapeHtml`; Jinja autoescaping is on and no template uses `|safe`.

## Recommended next (not changed)

1. Serve behind HTTPS, set `SESSION_COOKIE_SECURE=1`, and add HSTS at the proxy.
2. The rate limiter keeps its counters in process memory; move to Redis or Flask-Limiter before running several workers.
3. SQLite with WAL suits a single node; consider PostgreSQL for multi-instance deployment.
4. Model quality, not a code defect: `TRAINING_REPORT.md` records that the training data lacks geographic and temporal validation, and extreme synthetic inputs still score low flood probability. Validate against real gauge data before operational use.
5. Add email verification and a password-reset flow.

## Second pass (deployment and tooling)

| # | Severity | Issue | Fix |
|---|---|---|---|
| 21 | Medium | Load-test scripts hardcoded `C:\Users\Lenovo\...` paths and `.venv/Scripts/python.exe`, so they only worked on one machine | Paths derive from `__file__`, the interpreter falls back to `sys.executable` (`PYTHON_EXE` overrides) |
| 22 | Medium | `run_load_test.py` hardcoded the admin sign-in in four places | `LOADTEST_EMAIL` / `LOADTEST_PASSWORD` env vars |
| 23 | Medium | The new per-IP throttling made the load tests fatal (every virtual user shares one address), and behind a reverse proxy all clients share the proxy address | `RATE_LIMIT_DISABLED` for load-test servers only, configurable `LOGIN_*` / `REGISTER_*` limits, `TRUST_PROXY=1` enables `ProxyFix` so limits key on the real client |
| 24 | Low | No HSTS option; `gunicorn` is listed but cannot run on Windows | `HSTS=1` toggle, `waitress` added with a Windows serving note |
| 25 | Low | Generated load-test output (`locust_report.html`, `flask_server.log`, `screenshots/`, `reports/`) was untracked but not ignored | Added to `.gitignore`; reports now default to `reports/loadtest` |

### Verified in the second pass

- `pytest tests -q` → 30 passed (three new tests: limiter disable switch, HSTS toggle, ProxyFix default).
- Live check with `HSTS=1`: `Strict-Transport-Security: max-age=31536000; includeSubDomains` present.
- Live check of throttling: attempts 1-10 accepted, 11 and 12 flashed "Too many sign-in attempts".
- Live check with `RATE_LIMIT_DISABLED=1`: 14 attempts, no throttling (as intended for load tests).
- `py_compile` clean for `app.py`, `run_load_test.py`, `run_locust_load_test.py`, all load-test processes stopped afterwards.

### Still needs your decision (not code defects)

- **Email verification / password reset**: needs an SMTP provider and sender address before it can be wired up.
- **PostgreSQL migration**: only worth it when you run more than one instance; SQLite + WAL is correct for a single node.
- **Model retraining**: `TRAINING_REPORT.md` records that training used a random row holdout with no geographic or temporal split and no real gauge validation. That is a data problem I cannot fix from the code side.

## Third pass: accounts, PostgreSQL, model behaviour

| # | Item | Implementation |
|---|---|---|
| 26 | Email confirmation | `POST /register` issues a single-use token (SHA-256 hash stored in `auth_tokens`, 48 h), `/verify-email/<token>` marks the address confirmed, `/resend-verification` resends from the profile page, `REQUIRE_VERIFIED_EMAIL=1` makes it mandatory |
| 27 | Password reset | `/forgot-password` always answers the same way, `/reset-password/<token>` accepts one 1 h token, applies the same password policy, and refuses reuse or expiry |
| 28 | Mail delivery | `mailer.py` over SMTP (`SMTP_HOST/PORT/USER/PASSWORD/FROM/TLS`); with no host configured the message and link go to the server log so nothing silently fails |
| 29 | PostgreSQL | `db.py` selects the backend from `DATABASE_URL`, translates `?` placeholders, returns dict rows, skips SQLite pragmas, and wraps `psycopg` so the rest of the code is unchanged; `db_setup.py` emits dialect-correct DDL |
| 30 | Model sanity | `train_improved.py` applies physical `monotone_constraints` (default on) and optional isotonic calibration; `diagnose_probability.py` reports calibration, per-feature response and threshold trade-offs. See `MODEL_QUALITY.md` |
| 31 | Auth throttling | Both new endpoints are rate limited (5 requests / 15 min per IP) |

### Verified in the third pass

- `pytest tests -q` -> 38 passed (8 new auth-flow tests on a temporary database: token issue,
  single use, expiry, weak/mismatched password, unknown token, login gating, identical
  responses for unknown addresses).
- Live run against a scratch SQLite database: registration -> confirmation link in the log ->
  `/verify-email/<token>` sets `Email_Verified=1`; `/forgot-password` -> reset link ->
  new password accepted, old tokens rejected on reuse.
- Fresh `python db_setup.py` creates all six tables (including `auth_tokens`) and seeds the
  admin account from `ADMIN_PASSWORD`.
- `psycopg` 3.3.10 imports and the PostgreSQL branch fails cleanly when the server is absent.
  A live PostgreSQL server was **not** available here, so the PostgreSQL path is code-reviewed
  and import-tested only.
- Training pipeline exercised end to end on a 40,000-row sample with `--calibrate` into a
  temporary output folder: monotone constraints and isotonic calibration both applied, and
  the diagnostics showed 0 of 10 features flagged non-monotone (was 9 of 10).

## Pass 3 - 2026-12-15 (source-first review, disprove pass on every candidate)

Method: every candidate was hunted in source, then an attempt was made to refute it before it
was accepted. Rejections below survived as rejections only after that pass.

### Confirmed and fixed

| Finding | Boundary / result | Fix |
|---|---|---|
| POST /api/predict and /predict_submit had no rate limit, unlike every peer endpoint (login, register, geolocate, river-outlook, alerts) | An authenticated user could drive unbounded model inference on a shared runtime - a per-user CPU/quota attack on the owner's bill | 60 runs / 300 s per IP, answered 429, using the existing bucket mechanism |
| model_dashboard rendered invented fallback metrics (Accuracy 0.9773, "Random Forest" 0.9770) when models/model_meta.json was missing | Fabricated numbers presented as measurements to an admin - a data-integrity violation of the project's own honesty standard | Missing or unreadable metadata now answers 503 with the real reason; nothing is invented |
| The model dashboard showed "Overall Accuracy 95.13%" and, in the comparison table, "97.02%" with no explanation | Two real numbers measured on different splits read as a contradiction, training the operator to distrust the page | Headline is now labelled "out-of-time test split (49,896 unseen days)"; the table names its validation split; the "1,000,000-row dataset" subtitle was replaced with the audited dataset description |

### Hardened (defence in depth over an existing control)

mailer.send_email now rejects any recipient containing CR/LF at the last decision point.
Registration already blocks this (EMAIL_RE = ^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$ - verified against
"a@b.com
Bcc: victim@x" and CRLF variants), but the stored address is read back from the
database on every send, so the invariant is now enforced where the header is written.

### Rejected after the disprove pass

| Candidate | Why it is not a finding |
|---|---|
| SQL injection | Every user-supplied value is parameterised; dynamic identifiers appear only with constant table/column names (db.py helpers) |
| Stored / reflected XSS | Jinja autoescape is on, zero safe-filters, the chat endpoint answers JSON and main.js writes it through textContent |
| SSRF via elevation / river forecast / IP geolocation | All outbound URLs use fixed hosts; coordinates are numerically bounded and %.4f-formatted; the geolocation providers are a fixed constant list |
| CSV formula injection in /history/export | _csv_safe neutralises leading = + - @ TAB CR on the user-controlled fields (Location, User_Name) |
| Session fixation | session.clear() runs before the new identity is assigned on login |
| IDOR on history | Non-privileged queries are scoped WHERE p.User_ID = ? from the session; Admin/DMO access to all rows is the documented role design |
| CSRF | block_cross_site_writes rejects cross-origin POST/PUT/PATCH/DELETE for every route; origin-less requests cannot carry a victim's ambient cookies |
| SMTP header injection at registration | Blocked by EMAIL_RE at the source (tested above) |
| Open redirect on verify-email | Redirect targets are url_for endpoints only, never user input |

### Deferred (documented, not fixed)

POST /api/dispatch-alert duplicate-dispatch check is check-then-insert; two concurrent requests
could both pass. The alert is simulated and the impact is a duplicate bookkeeping row, not a real
dispatch. The clean fix is UNIQUE (Prediction_ID) on alert_dispatches, which is a schema change on
the live database - scheduled for the next schema revision, not improvised here.
