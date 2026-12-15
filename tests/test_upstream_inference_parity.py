"""Training-time vs inference-time parity for the HydroBASINS upstream features.

A model is only safe to promote if serving computes the same numbers it was fitted on. These
tests build the same daily rain series twice - once through the training path
(``catchment_rainfall.build_basin_station`` + ``upstream_features.station_features``) and
once through the live path (``live_features.upstream_features_for``) - and demand identical
values, including the NaN behaviour when the upstream API is unavailable.
"""
from __future__ import annotations

import json
import os
import sys

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import catchment_rainfall as rain
import live_features
import upstream_features as features


def _write_cells(cell_dir, points, days, seed=7):
    """Deterministic daily precipitation per grid cell, written to the disk cache."""
    os.makedirs(cell_dir, exist_ok=True)
    rng = np.random.default_rng(seed)
    dates = pd.date_range(end=days['end'], periods=days['count'], freq='D')
    for index, point in enumerate(points):
        key = rain.cell_key(point['lat'], point['lon'])
        frame = pd.DataFrame({'date': dates,
                              'precip_mm': rng.gamma(0.6, 9.0, len(dates)).round(3)})
        frame.to_csv(os.path.join(cell_dir, f'{key}.csv'), index=False)
    return dates


@pytest.fixture()
def mapped_gauge(tmp_path, monkeypatch):
    """A gauge with two near and one far upstream point, cells cached on disk."""
    station = {'station': 'Testville', 'lat': 26.10, 'lon': 91.70, 'hybas_id': 1,
               'near_points': [{'lat': 26.40, 'lon': 91.80, 'weight': 0.6},
                               {'lat': 26.70, 'lon': 92.10, 'weight': 0.4}],
               'far_points': [{'lat': 27.10, 'lon': 92.60, 'weight': 1.0}]}
    cell_dir = tmp_path / 'cells'
    # the gauge's own cell is also needed: it is the ratio denominator
    points = station['near_points'] + station['far_points'] + [
        {'lat': station['lat'], 'lon': station['lon']}]
    dates = _write_cells(str(cell_dir), points, {'end': pd.Timestamp('2024-08-31'),
                                                 'count': 60})
    mapping_path = tmp_path / 'mapping.json'
    mapping_path.write_text(json.dumps({'stations': {'Testville': station}}), encoding='utf-8')

    monkeypatch.setattr(rain, 'CELL_DIR', str(cell_dir))
    monkeypatch.setattr(live_features, 'MAPPING', str(mapping_path))
    monkeypatch.setattr(live_features, '_MAPPING_CACHE', None)
    live_features.clear_cache()
    yield {'station': station, 'mapping_path': str(mapping_path),
           'cell_dir': str(cell_dir), 'asof': dates.max().date()}
    live_features.clear_cache()


def test_training_and_serving_features_are_bit_identical(mapped_gauge):
    asof = mapped_gauge['asof']
    station = mapped_gauge['station']
    start = (pd.Timestamp(asof) - pd.Timedelta(days=live_features.LOOKBACK_DAYS)).date().isoformat()

    # ---- training path: exactly what build_dated_dataset/ablation fed the model
    keys = {rain.cell_key(p['lat'], p['lon'])
            for p in station['near_points'] + station['far_points']}
    frames = {key: rain.load_cell(key, start, asof.isoformat()) for key in keys}
    near, _ = rain.weighted_series(station['near_points'], frames, start, asof.isoformat())
    far, _ = rain.weighted_series(station['far_points'], frames, start, asof.isoformat())
    training_frame = pd.DataFrame({'date': near.index,
                                   'up_near_rain_mm': near.round(3).to_numpy(),
                                   'up_far_rain_mm': far.round(3).to_numpy()})
    local_key = rain.cell_key(station['lat'], station['lon'])
    local_cell = rain.load_cell(local_key, start, asof.isoformat())
    assert local_cell is not None
    local = pd.DataFrame({'Date': local_cell['date'].sort_values().to_numpy(),
                          'local_rain_3d': local_cell.sort_values('date')['precip_mm']
                          .rolling(3, min_periods=1).sum().to_numpy()})
    training = features.station_features(training_frame, local=local)
    training_row = training[training['date'] == pd.Timestamp(asof)].iloc[0]

    # ---- serving path
    live = live_features.upstream_features_for('Testville', asof=asof, allow_fetch=False)
    assert live['context'] == 'gauge', live
    for name in features.FEATURES:
        expected = float(training_row[name])
        got = live['features'][name]
        if np.isnan(expected):
            assert np.isnan(got), f'{name}: training NaN but serving {got}'
        else:
            assert got == pytest.approx(expected, abs=1e-9), f'{name} differs at inference'

    # the serving frame is the same series, not a re-derivation
    served = live_features.station_upstream_frame('Testville', asof=asof, allow_fetch=False)
    pd.testing.assert_series_equal(
        served.set_index('date')['up_near_rain_mm'],
        training_frame.set_index('date')['up_near_rain_mm'], check_names=False)


def test_feature_order_follows_model_metadata():
    import app as application
    meta = {'features_sequence': application.BASE_MODEL_FEATURES + features.FEATURES}
    ordered = application._model_feature_list(meta)
    assert ordered[:10] == application.BASE_MODEL_FEATURES
    assert ordered[10:] == features.FEATURES
    # a legacy 10-feature meta must keep working unchanged
    assert application._model_feature_list({'features_sequence': []}) == \
        application.BASE_MODEL_FEATURES
    assert application._model_feature_list(None) == application.BASE_MODEL_FEATURES


def test_missing_upstream_context_stays_nan_never_zero(mapped_gauge, monkeypatch):
    asof = mapped_gauge['asof']

    def boom(*args, **kwargs):
        raise urllib_timeout()

    monkeypatch.setattr(rain, 'fetch_cells', boom)
    live_features.clear_cache()
    result = live_features.upstream_features_for('Testville', asof=asof, allow_fetch=True)

    assert result['context'] in ('gauge', 'local_only')
    if result['context'] == 'local_only':
        for name in features.FEATURES:
            value = result['features'][name]
            assert value != 0.0, f'{name} must never be invented as 0.0'
            assert np.isnan(value), f'{name} must be NaN when upstream data is missing'


def test_unknown_gauge_is_local_only_with_explicit_reason():
    live_features.clear_cache()
    result = live_features.upstream_features_for(None)
    assert result['context'] == 'local_only'
    assert result['reason']
    assert all(np.isnan(value) for value in result['features'].values())
    assert all(value != 0.0 for value in result['features'].values())


def test_feature_vector_places_nan_for_unavailable_upstream():
    import app as application
    model_features = application.BASE_MODEL_FEATURES + features.FEATURES
    base = {name: 1.0 for name in application.BASE_MODEL_FEATURES}
    upstream = {'features': {name: np.nan for name in features.FEATURES},
                'context': 'local_only'}
    row = live_features.feature_vector(base, upstream, model_features)
    assert list(row) == model_features
    assert row['Annual Rainfall'] == 1.0
    assert np.isnan(row['up_near_rain_3d'])
    # XGBoost accepts NaN; the scaler must not receive an invented 0 in its place
    assert row['up_near_rain_3d'] != 0.0


def test_nearest_gauge_respects_the_snap_distance(mapped_gauge):
    assert live_features.nearest_gauge(26.11, 91.71) == 'Testville'
    assert live_features.nearest_gauge(26.11, 91.71, max_km=2.0) == 'Testville'
    assert live_features.nearest_gauge(12.0, 78.0) is None       # far away
    assert live_features.nearest_gauge(26.11, 91.71, max_km=0.01) is None


def test_cache_returns_the_same_row_without_refetching(mapped_gauge, monkeypatch):
    asof = mapped_gauge['asof']
    first = live_features.upstream_features_for('Testville', asof=asof, allow_fetch=False)

    calls = {'n': 0}
    original = live_features.station_upstream_frame

    def counting(*args, **kwargs):
        calls['n'] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(live_features, 'station_upstream_frame', counting)
    second = live_features.upstream_features_for('Testville', asof=asof, allow_fetch=False)
    assert calls['n'] == 0, 'a cached row must not re-read the cells'
    assert second['features'] == first['features']
    # and an expired TTL must recompute
    live_features.upstream_features_for('Testville', asof=asof, allow_fetch=False, ttl=0.0)
    assert calls['n'] == 1


class urllib_timeout(TimeoutError):
    """Stand-in for a provider timeout inside the fetch chain."""
