"""Live end-to-end verification against the production deployment."""
import http.cookiejar
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = 'https://flood-prediction-lemon.vercel.app'
EMAIL = f'qa.risingwaters.{int(time.time())}@example.com'
PASSWORD = 'QaCheck#2026x'

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def call(path, data=None, method=None, json_body=None):
    headers = {'User-Agent': 'Mozilla/5.0 risingwaters-e2e', 'Origin': BASE,
               'Referer': BASE + '/'}
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    if json_body is not None:
        body = json.dumps(json_body).encode()
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(BASE + path, data=body, headers=headers, method=method)
    start = time.perf_counter()
    try:
        with opener.open(request, timeout=45) as response:
            return response.status, response.read(), (time.perf_counter() - start) * 1000
    except urllib.error.HTTPError as error:
        return error.code, error.read(), (time.perf_counter() - start) * 1000


def report(label, ok, detail=''):
    print(f'{"PASS" if ok else "FAIL"}  {label:<38} {detail}')
    return ok


results = []

# 1. public pages
for path in ('/', '/login', '/register'):
    status, body, ms = call(path)
    results.append(report(f'public {path}', status == 200 and b'Rising Waters' in body,
                          f'{status} {len(body)}B {ms:.0f}ms'))

# 2. registration
status, body, ms = call('/register', {
    'User_Name': 'QA Verification',
    'Email': EMAIL,
    'Password': PASSWORD,
    'Confirm_Password': PASSWORD,
    'Role': 'Normal User',
    'Phone_Number': '',
    'Organization': 'Automated QA',
})
results.append(report('register', status in (200, 302), f'{status} {ms:.0f}ms'))

# 3. login
status, body, ms = call('/login', {'Email': EMAIL, 'Password': PASSWORD})
logged_in = status == 200 and b'Log In' not in body[:4000]
results.append(report('login', logged_in, f'{status} {ms:.0f}ms'))

# 4. authenticated pages
for path in ('/dashboard', '/Predict', '/history'):
    status, body, ms = call(path)
    ok = status == 200 and b'Rising Waters' in body and b'Log In' not in body[:3000]
    results.append(report(f'auth page {path}', ok, f'{status} {len(body)}B {ms:.0f}ms'))

# 5. prediction through the real API
payload = {
    'Annual_Rainfall': 2400, 'Seasonal_Rainfall': 1800, 'Cloud_Cover': 80,
    'Humidity': 88, 'Temperature': 27, 'River_Water_Level': 7.5,
    'Drainage_Capacity': 1200, 'Water_Flow': 950, 'Reservoir_Level': 82,
    'Soil_Moisture': 0.42, 'State': 'Assam', 'log_run': True,
}
status, body, ms = call('/api/predict', json_body=payload)
prediction = {}
if status == 200:
    prediction = json.loads(body)
units_ok = (prediction.get('probability_unit') == 'percent'
            and prediction.get('decision_threshold_unit') == 'fraction'
            and 0 <= prediction.get('probability', -1) <= 100
            and prediction.get('conformal_unit') == 'percent')
results.append(report('POST /api/predict', status == 200 and prediction.get('success') is True,
                      f'{status} {ms:.0f}ms'))
results.append(report('probability units + bounds', units_ok,
                      f"p={prediction.get('probability')}% "
                      f"frac={prediction.get('probability_fraction')} "
                      f"thr={prediction.get('decision_threshold')} "
                      f"band={prediction.get('risk_band')} pred={prediction.get('prediction')}"))

# 6. alert subscription
status, body, ms = call('/api/alerts/subscribe', json_body={'state': 'Assam', 'min_band': 'watch'})
subscribe_ok = status in (200, 201)
results.append(report('alert subscribe', subscribe_ok, f'{status}'))

status, body, _ = call('/api/alerts/mine')
mine = json.loads(body) if status == 200 else {}
results.append(report('alert list contains Assam', status == 200 and 'Assam' in json.dumps(mine),
                      f'{status} {json.dumps(mine)[:100]}'))

# 7. logout, then a brand-new session (this is the persistence test)
call('/logout')
jar.clear()
status, body, _ = call('/dashboard')
results.append(report('logged-out user redirected from /dashboard',
                      status in (200, 302) and (b'Log In' in body[:3000] or status == 302),
                      f'{status}'))

fresh = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(fresh))
status, body, ms = call('/login', {'Email': EMAIL, 'Password': PASSWORD})
relogin_ok = status == 200 and b'Log In' not in body[:4000]
results.append(report('re-login in a NEW session (persistence)', relogin_ok, f'{status} {ms:.0f}ms'))

if relogin_ok:
    status, body, _ = call('/history')
    text = body.decode('utf-8', 'replace')
    kept = 'Assam' in text or 'Flood Risk' in text or 'Stable' in text
    results.append(report('prediction history survived logout/login', status == 200 and kept,
                          f'{status} {len(body)}B'))
    status, body, _ = call('/api/alerts/mine')
    mine2 = json.loads(body) if status == 200 else {}
    results.append(report('alert subscription survived logout/login',
                          'Assam' in json.dumps(mine2), json.dumps(mine2)[:80]))

print(f'\nQA account: {EMAIL}')
print(f'RESULT: {sum(1 for r in results if r)}/{len(results)} checks passed')
sys.exit(0 if all(results) else 1)
