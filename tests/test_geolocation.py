"""Geolocation fallback tests: hermetic, no live network.

The failure this covers: the button sent `fetch('https://freeipapi.com/api/json')` from the
browser, so CORS, ad-blockers or a per-IP free-tier limit produced one opaque message. The
fix moves the lookup server-side, drops loopback/private addresses before calling a provider,
and keeps the GPS failure reason actionable.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import urllib.error

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault('SECRET_KEY', 'test-secret-key-for-geolocation-tests')
os.environ['RATE_LIMIT_DISABLED'] = '1'

import app as application


class FakeResponse:
    def __init__(self, payload, status=200):
        self._body = json.dumps(payload).encode('utf-8') if not isinstance(payload, bytes) else payload
        self.status = status
        self.headers = {'Content-Type': 'application/json'}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def client():
    application.app.config.update(TESTING=True)
    with application.app.test_client() as test_client:
        yield test_client


def _recording_opener(responses):
    """opener(request, timeout) that pops canned responses and records requested URLs."""
    calls = []

    def opener(request, timeout=None):
        calls.append({'url': request.full_url, 'timeout': timeout})
        item = responses.pop(0) if responses else RuntimeError('exhausted')
        if isinstance(item, Exception):
            raise item
        return FakeResponse(item)

    return opener, calls


# --------------------------------------------------------------- security headers


def test_permissions_policy_allows_geolocation_for_self(client):
    response = client.get('/healthz')
    policy = response.headers.get('Permissions-Policy', '')
    assert 'geolocation=(self)' in policy, policy
    assert 'geolocation=()' not in policy
    assert 'geolocation=*' not in policy


def test_csp_no_longer_needs_third_party_ip_api(client):
    csp = client.get('/healthz').headers.get('Content-Security-Policy', '')
    assert "connect-src" in csp
    assert "freeipapi.com" not in csp, 'the browser-side IP call was replaced by /api/geolocate'


# ------------------------------------------------------------- provider behaviour


def test_loopback_client_ip_is_not_sent_to_provider():
    opener, calls = _recording_opener([
        {'success': True, 'latitude': 28.61, 'longitude': 77.21, 'city': 'Delhi',
         'region': 'Delhi'}])
    result, attempts = application.ip_geolocate('', opener=opener)
    assert result['lat'] == pytest.approx(28.61)
    assert result['source'] == 'ip'
    assert result['provider'] == 'ipwho.is'
    assert '127.0.0.1' not in calls[0]['url']
    assert attempts == [{'provider': 'ipwho.is', 'status': 'ok'}]


def test_private_ips_are_detected():
    for address in ('127.0.0.1', '::1', '10.1.2.3', '192.168.0.9', '172.20.1.1',
                    '169.254.10.1', '', 'localhost'):
        assert application._is_private_ip(address), address
    for address in ('8.8.8.8', '203.0.113.7', '2405:201:1::1'):
        assert not application._is_private_ip(address), address


def test_forwarded_ip_passes_through_when_proxy_is_trusted(client, monkeypatch):
    monkeypatch.setattr(application, 'TRUST_PROXY', True)
    captured = {}

    def fake_geolocate(ip, timeout=4.0, opener=None):
        captured['ip'] = ip
        return ({'lat': 19.07, 'lon': 72.87, 'city': 'Mumbai', 'state': 'Maharashtra',
                 'source': 'ip', 'provider': 'geojs'}, [])

    monkeypatch.setattr(application, 'ip_geolocate', fake_geolocate)
    response = client.get('/api/geolocate',
                          headers={'X-Forwarded-For': '203.0.113.7, 10.0.0.1'})
    assert response.status_code == 200
    assert captured['ip'] == '203.0.113.7'
    assert response.get_json()['ip_source'] == 'x-forwarded-for'


def test_forwarded_header_is_ignored_without_trust_proxy(client, monkeypatch):
    monkeypatch.setattr(application, 'TRUST_PROXY', False)
    captured = {}

    def fake_geolocate(ip, timeout=4.0, opener=None):
        captured['ip'] = ip
        return ({'lat': 1.0, 'lon': 2.0, 'source': 'ip'}, [])

    monkeypatch.setattr(application, 'ip_geolocate', fake_geolocate)
    response = client.get('/api/geolocate', headers={'X-Forwarded-For': '203.0.113.7'})
    # the spoofed header must not be believed, and the loopback client must not be sent
    # upstream as a literal address (providers answer "private range" for it)
    assert captured['ip'] == ''
    assert response.get_json()['client_ip'] == '127.0.0.1'
    assert response.get_json()['ip_source'] == 'remote_addr'


def test_primary_provider_rate_limit_falls_back_to_secondary():
    rate_limited = urllib.error.HTTPError('https://ipwho.is/', 429, 'Too Many Requests',
                                          {}, io.BytesIO(b''))
    opener, calls = _recording_opener([
        rate_limited,
        {'latitude': '22.57', 'longitude': '88.36', 'city': 'Kolkata',
         'region': 'West Bengal'}])
    result, attempts = application.ip_geolocate('203.0.113.7', opener=opener)
    assert result['city'] == 'Kolkata'
    assert result['provider'] == 'geojs'
    assert attempts[0]['status'] == 'failed' and '429' in attempts[0]['error']
    assert len(calls) == 2


def test_timeout_on_every_provider_returns_structured_error(client, monkeypatch):
    def fake_geolocate(ip, timeout=4.0, opener=None):
        return None, [{'provider': 'ipwho.is', 'status': 'failed', 'error': 'timeout'},
                      {'provider': 'geojs', 'status': 'failed', 'error': 'timeout'},
                      {'provider': 'ipinfo', 'status': 'failed', 'error': 'timeout'}]

    monkeypatch.setattr(application, 'ip_geolocate', fake_geolocate)
    response = client.get('/api/geolocate')
    assert response.status_code == 502
    body = response.get_json()
    assert body['success'] is False
    assert body['error_code'] == 'providers_unavailable'
    assert body['attempts'] and len(body['attempts']) == 3
    assert 'manually' in body['error'].lower()


def test_invalid_provider_coordinates_are_rejected():
    with pytest.raises(ValueError):
        application._parse_ip_provider('ipwho', {'success': True, 'latitude': 999,
                                                 'longitude': 0})
    with pytest.raises(ValueError):
        application._parse_ip_provider('ipwho', {'success': False, 'message': 'reserved range'})
    with pytest.raises(ValueError):
        application._parse_ip_provider('ipinfo', {'city': 'Delhi'})
    assert application._parse_ip_provider(
        'ipinfo', {'loc': '28.61,77.21', 'city': 'Delhi', 'region': 'Delhi'})[0] == 28.61


def test_geolocate_route_reports_rate_limit(client, monkeypatch):
    monkeypatch.setattr(application, 'rate_limit_exceeded', lambda *a, **k: 42)
    response = client.get('/api/geolocate')
    assert response.status_code == 429
    assert response.get_json()['error_code'] == 'rate_limited'


def test_frontend_uses_server_route_and_keeps_gps_reason():
    source = io.open(os.path.join(ROOT, 'static', 'js', 'main.js'), encoding='utf-8').read()
    assert "fetch('/api/geolocate'" in source
    assert 'freeipapi.com' not in source
    assert re.search(r'timeout:\s*10000', source)
    assert re.search(r'maximumAge:\s*300000', source)
    assert 'enableHighAccuracy: false' in source
    # the reason must be surfaced, not swallowed into one generic string
    assert 'permission for location was denied' in source
    assert 'the location request timed out' in source
