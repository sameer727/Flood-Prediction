# 🌊 ML-Based Flood Prediction & Early Warning System

A production-ready Web Application and Machine Learning pipeline designed to predict flood risks and provide early warnings based on meteorological and hydrological data. Built with Python, Flask, and XGBoost, the application is optimized for Serverless deployment on Vercel and version-tracked on GitHub.

---

## 🚀 Live Demo & Deployment
- **Render Live URL**: [https://flood-prediction-4rwg.onrender.com/](https://flood-prediction-4rwg.onrender.com/)
- **Model Size**: Optimized down to **~483KB** (480x reduction) to fit within serverless hosting size constraints.
- **Database**: Configured with an ephemeral SQLite fallback `/tmp/flood_prediction.db` for serverless environments (like Vercel/Render) and fully optimized with WAL mode and local persistent storage.

---

## 🛠️ Tech Stack & Architecture

- **Backend**: Python 3.12+ / Flask (Jinja2 Templates)
- **Database**: SQLite (Local & Serverless Ephemeral)
- **Machine Learning**: 
  - Model: XGBoost Classifier
  - Processing: Pandas, NumPy, Scikit-Learn
  - Feature Scaling: StandardScaler
- **Frontend**: Vanilla HTML5, CSS3, and JS (Custom UI with interactive prediction forms and data dashboards)

---

## 📈 Machine Learning Pipeline

The application features a training and evaluation pipeline (`train.py`) that compares multiple classifiers:
1. **Decision Tree Classifier** (Accuracy: ~94.98%)
2. **Random Forest Classifier** (Accuracy: ~97.60%)
3. **XGBoost Classifier** (Accuracy: ~97.14%)

### Model Selection
For local development, the best model is Random Forest. However, due to Vercel's strict **250MB** uncompressed size limit, the Random Forest model's size (234MB) is prohibitive.
We selected **XGBoost** as the production classifier, reducing model file size to **483KB** (a 480x reduction) while retaining **97.14%** accuracy.

---

## 🖥️ Application Features

### 🔐 User Authentication & RBAC
- Role-Based Access Control (RBAC) supporting **Admin**, **Meteorologist**, **Local Authority**, and **Normal User**.
- Secure password hashing using `werkzeug.security`.

### 🔮 Interactive Predictions
- Input weather parameters (Rainfall, Temperature, Soil Moisture, River Levels, etc.).
- Real-time model inference showing prediction status, probability, confidence level, and Explainable AI (XAI) text outputs explaining why the prediction was made.

### 📊 Admin Portal & History Logs
- View past weather predictions logged in the database.
- Admin-only access to model performance comparisons, including ROC curves and feature importances.

---

## 📥 Local Setup & Installation

### 1. Clone & Set Up Environment
```bash
# Clone the repository
git clone https://github.com/sameer727/Flood-Prediction.git
cd Flood-Prediction

# Create a virtual environment
python -m venv .venv

# Activate the virtual environment
# On Windows:
.venv\Scripts\activate
# On macOS/Linux:
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt
```

### 2. Initialize Database & Train Model
```bash
# Run database setup to seed the admin account
# (set ADMIN_EMAIL / ADMIN_PASSWORD first, otherwise a random password is printed once)
python db_setup.py

# Retrain the model and generate production model files (audited pipeline)
python train_improved.py
```

### 3. Run Locally
```bash
python app.py
```
Visit the app at `http://127.0.0.1:5001`.

### 4. Production serving

`gunicorn` does not run on Windows. Use waitress there:

```bash
waitress-serve --host 127.0.0.1 --port 5001 app:app
```

On Linux/Render, run `gunicorn -w 4 -b 0.0.0.0:5001 app:app` and set
`TRUST_PROXY=1 SESSION_COOKIE_SECURE=1 HSTS=1` behind the TLS terminator.

Load tests (`run_load_test.py`, `run_locust_load_test.py`) start their own server with
`RATE_LIMIT_DISABLED=1`; never set that on a public deployment.

### 5. Run the tests
```bash
python -m pytest tests -q
```

---

## ⚙️ Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `SECRET_KEY` | generated into `.secret_key` | Flask session signing key. Set this in production so sessions survive restarts. |
| `SESSION_COOKIE_SECURE` | `0` | Set to `1` when serving over HTTPS so cookies are `Secure`. |
| `DATABASE_PATH` | `data/flood_prediction.db` | SQLite database location. |
| `HOST` / `PORT` | `127.0.0.1` / `5001` | Bind address used by `python app.py`. |
| `FLASK_DEBUG` | `0` | Debug mode is off unless explicitly set to `1`. |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | random | Credentials seeded by `db_setup.py`. |
| `LOADTEST_EMAIL` / `LOADTEST_PASSWORD` | `admin@flood.com` / `admin` | Sign-in details used by the load-test scripts. |
| `RATE_LIMIT_DISABLED` | `0` | Set to `1` to disable per-IP throttling (load tests only). |
| `LOGIN_RATE_LIMIT` / `LOGIN_RATE_WINDOW` | `10` / `300` | Sign-in attempts allowed per IP per window (seconds). |
| `REGISTER_RATE_LIMIT` / `REGISTER_RATE_WINDOW` | `10` / `600` | Registration attempts allowed per IP per window. |
| `TRUST_PROXY` | `0` | Set to `1` behind one reverse proxy so `X-Forwarded-For/Proto/Host` are honoured (rate limiting and redirects then use the real client). |
| `HSTS` | `0` | Set to `1` once the site is HTTPS-only to send `Strict-Transport-Security`. |
| `PYTHON_EXE` | current interpreter | Interpreter the load-test scripts use to launch the app. |
| `DATABASE_URL` | — | `postgresql://user:pass@host/db` switches the app to PostgreSQL; unset means SQLite. |
| `SMTP_HOST` / `SMTP_PORT` | — / `587` | Mail server for confirmation and reset emails. Unset = links are written to the server log. |
| `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_FROM` | — | Mail account and sender address. |
| `SMTP_TLS` | `1` | STARTTLS on connect. |
| `REQUIRE_VERIFIED_EMAIL` | `0` | `1` blocks sign-in until the address is confirmed. |
| `EMAIL_VERIFY_TTL` / `PASSWORD_RESET_TTL` | `172800` / `3600` | Token lifetimes in seconds. |
| `FLOOD_DECISION_THRESHOLD` | `0.5` | Probability cutoff that turns a score into a flood/no-flood call. Lower it (0.4) for recall-first operation. |
| `RISK_WATCH_THRESHOLD` / `RISK_WARN_THRESHOLD` | `0.4` / `0.7` | Bands reported as `risk_band` in `/api/predict`. |

---

## 📧 Accounts: confirmation and password reset

- Registration sends a single-use confirmation link (`/verify-email/<token>`, 48 h).
  Unconfirmed accounts can still sign in (unless `REQUIRE_VERIFIED_EMAIL=1`) and are
  reminded on the profile page, where the link can be resent.
- "Forgot your password?" (`/forgot-password`) sends a reset link
  (`/reset-password/<token>`, 1 h, single use). The response is identical for unknown
  addresses, so the form cannot be used to discover which emails have accounts.
- Tokens are random 32-byte values; only their SHA-256 hash is stored, in `auth_tokens`.
- With `SMTP_HOST` unset, no mail is sent - the message and link go to the server log,
  which is enough for local development and tests.

```bash
# example (Gmail app password, Mailgun, SES SMTP, ...)
SMTP_HOST=smtp.example.com SMTP_PORT=587 SMTP_USER=alerts@example.com SMTP_PASSWORD=... SMTP_FROM="Rising Waters <alerts@example.com>" python app.py
```

## 🐘 PostgreSQL

SQLite stays the default. Set `DATABASE_URL` to move to PostgreSQL; the application keeps
its existing SQL, and `db.py` translates placeholders and rows for both backends.

```bash
export DATABASE_URL="postgresql://flood:secret@localhost:5432/flood"
python db_setup.py      # creates the tables and seeds the admin account
python app.py
```

## 📊 Model quality

`MODEL_QUALITY.md` documents why an extreme scenario can still show a low percentage, and
the fixes that are now in the trainer: physical monotonicity constraints (on by default)
and isotonic calibration (`--calibrate`). Measure any change with:

```bash
python train_improved.py --calibrate            # sigmoid (default) or --calibrate isotonic
python diagnose_probability.py     # calibration table, feature response, thresholds
```

### Region profiles

`GET /api/state-profiles` returns a peak-monsoon starting profile for each of the 30 supported
states (derived from state rainfall normals). The prediction page loads it once and fills the ten
inputs whenever a state is chosen, from the dropdown or the quick-select grid.

The model itself takes **no location input** - `/api/predict` returns
`model_uses_location: false` - so identical numbers always yield identical probabilities,
whichever state is selected. `MODEL_QUALITY.md` section 7 explains the history and the fix.

For an honest out-of-time measurement there is also a dated, station-level dataset built from
free Open-Meteo APIs (meteorology + modelled river discharge, 12 Indian river cities):

```bash
python build_dated_dataset.py --start 2019-01-01 --end 2024-12-31   # writes data/dated/
python train_improved.py --data data/dated/flood_dated.csv --output candidate_models     --calibrate --keep-duplicates --temporal-split
python train_improved.py --data data/dated/flood_dated.csv --output candidate_group     --calibrate --keep-duplicates --group-column Station
```

Its label is a discharge-percentile proxy, not an observed flood report, so treat the scores as
a methodology check. Measured results are in `MODEL_QUALITY.md` sections 6 and 8.

The production model in `models/` is trained on this data (58 stations, 199,584 station-days,
temporal split, out-of-time ROC AUC 0.950). Regenerate the whole chain with:

```bash
python build_dated_dataset.py --start 2015-01-01 --end 2024-12-31     # resumable collection
python derive_state_profiles.py --quantile 0.95 --max-distance-km 350  # state starting values
python train_improved.py --data data/dated/flood_dated.csv --calibrate --keep-duplicates --temporal-split
```

`evaluate_on_real_floods.py` scores any model folder against **reported** floods from the
Dartmouth/GFD catalog (the proxy label is only a proxy). The decision thresholds in the app are
tuned on that evaluation: cutoff 0.12 gives precision 0.88 / recall 0.44 on real 2018 floods.

For GPU tuning there is a ready Colab notebook: `colab/Train_Flood_Model.ipynb`. It uploads
`train_improved.py` and the dataset CSV, runs an Optuna search (default 40 trials, time-boxed),
refits with early stopping, calibrates, and prints the reference-model comparison plus a
threshold table. Download the bundle it produces, drop the three files into `models/`, then
verify locally with the test suite and `diagnose_probability.py` before keeping it.

## 🔐 Security Notes

- Session cookies are `HttpOnly` + `SameSite=Lax`; `Secure` is enabled with `SESSION_COOKIE_SECURE=1`.
- No secret key is hardcoded: `SECRET_KEY` is read from the environment or generated once into `.secret_key` (git-ignored).
- State-changing requests are rejected when the `Origin`/`Referer` header points at another host (CSRF guard).
- `/login` and `/register` are rate limited per client IP.
- Roles are re-read from the database on every privileged request, so revoked access cannot persist in an old session.
- Passwords require at least 8 characters with a letter and a digit; hashes are verified defensively.
- All numeric prediction inputs are range-checked and rejected when not finite; CSV exports neutralise spreadsheet formulas.
- Responses carry `Content-Security-Policy`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` and `Permissions-Policy`; authenticated responses are `no-store`.
- In development, keep `FLASK_DEBUG=0`: the Werkzeug debugger allows remote code execution.
- Behind a reverse proxy, terminate TLS upstream and forward only from trusted addresses (rate limiting keys on the socket peer address).

---

## 📄 License
This project is open-source and available under the MIT License.
