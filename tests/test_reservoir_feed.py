"""Reservoir snapshot feed and endpoint."""
import app
import reservoir_feed

SNAPSHOT = """date,reservoir,latitude,longitude,level_pct,storage_bcm
2026-12-10,Tezpur Dam,26.62,92.79,40.0,0.80
2026-12-14,Tezpur Dam,26.62,92.79,88.4,1.20
2026-12-14,Far Away Dam,10.00,76.30,95.0,2.00
2026-12-14,Broken Row,not-a-number,92.00,50.0,0.10
"""


def _write(tmp_path):
    path = tmp_path / 'reservoir_levels.csv'
    path.write_text(SNAPSHOT, encoding='utf-8')
    return str(path)


def test_band_thresholds():
    assert reservoir_feed.band_for_level(30)[0] == 'normal'
    assert reservoir_feed.band_for_level(70)[0] == 'watch'
    assert reservoir_feed.band_for_level(92)[0] == 'warn'
    assert reservoir_feed.band_for_level('nonsense')[0] == 'normal'


def test_load_levels_keeps_latest_and_skips_broken_rows(tmp_path):
    levels = reservoir_feed.load_levels(_write(tmp_path))
    assert 'Broken Row' not in levels, 'a non-numeric coordinate must be skipped'
    assert levels['Tezpur Dam']['date'] == '2026-12-14'
    assert levels['Tezpur Dam']['level_pct'] == 88.4
    assert len(levels) == 2, 'one row per reservoir after dropping the broken one'


def test_nearest_reservoir_respects_the_radius(tmp_path):
    levels = reservoir_feed.load_levels(_write(tmp_path))
    entry, gap = reservoir_feed.nearest_reservoir(26.6, 92.8, levels=levels)
    assert entry['name'] == 'Tezpur Dam' and gap is not None and gap < 50
    entry, gap = reservoir_feed.nearest_reservoir(23.0, 72.5, levels=levels)
    assert entry is None and gap is None, 'nothing within 200 km near Ahmedabad'


def test_status_for_absent_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv('RESERVOIR_PATH', str(tmp_path / 'missing.csv'))
    payload = reservoir_feed.status_for(26.6, 92.8)
    assert payload['available'] is False and 'ingest_hint' in payload


def test_reservoir_endpoint_uses_the_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv('RESERVOIR_PATH', _write(tmp_path))
    client = app.app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = 1
        session['role'] = 'Admin'
        session['email'] = 't@example.com'
    body = client.get('/api/reservoir-status?lat=26.6&lon=92.8').get_json()
    assert body['available'] is True
    assert body['reservoir'] == 'Tezpur Dam' and body['band'] == 'warn'
    assert client.get('/api/reservoir-status?lat=abc&lon=1').status_code == 400
