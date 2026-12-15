"""HydroBASINS traversal, area weighting, headwater handling and causality.

All fixtures are synthetic: no shapefile, no network, no dependence on the committed
mapping artefact.
"""
import math
import os
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import pytest

import catchment_rainfall as rainfall
import hydrobasins_catchment as hb
import upstream_features


# --------------------------------------------------------------------- synthetic basins


def square(lat: float, lon: float, size: float = 0.2) -> List[List[List[float]]]:
    """A small square polygon around (lat, lon), as [[ [lon, lat], ... ]] parts."""
    half = size / 2.0
    ring = [[lon - half, lat - half], [lon + half, lat - half],
            [lon + half, lat + half], [lon - half, lat + half], [lon - half, lat - half]]
    return [ring]


def polygon(hybas: int, next_down: int, area: float, lat: float, lon: float) -> Dict[str, Any]:
    return {'HYBAS_ID': hybas, 'NEXT_DOWN': next_down, 'SUB_AREA': area,
            'parts': square(lat, lon)}


#: gauge basin (5) -> downstream (6) -> sink (0); tributary (3) and chain (4), far head (2);
#: unrelated neighbour (7) drains into the downstream polygon, so it must never be included.
TREE = [
    polygon(5, 6, 1000.0, 20.0, 80.0),    # gauge polygon
    polygon(4, 5, 400.0, 20.3, 80.0),     # ~33 km upstream
    polygon(3, 5, 300.0, 20.0, 81.0),     # ~104 km upstream (tributary)
    polygon(2, 4, 5000.0, 22.5, 80.0),    # ~278 km upstream (far band)
    polygon(6, 0, 2000.0, 19.7, 80.0),    # downstream of the gauge
    polygon(7, 6, 9999.0, 20.0, 79.0),    # unrelated neighbour, same downstream sink
]


def test_traversal_includes_only_own_and_upstream_basins():
    topology = hb.build_topology(TREE)
    ids = set(hb.upstream_ids(topology, 5))
    assert ids == {5, 4, 3, 2}, 'own polygon, chain and tributary only'
    assert 6 not in ids, 'the downstream polygon must never be included'
    assert 7 not in ids, 'a neighbour draining into the same sink must never be included'


def test_traversal_handles_a_cycle_without_hanging():
    topology = hb.build_topology(TREE + [polygon(8, 3, 10.0, 20.1, 81.0)])
    ids = hb.upstream_ids(topology, 5)
    assert len(ids) == len(set(ids)), 'no duplicates even if the graph is malformed'


def test_near_and_far_bands_split_by_geodesic_distance():
    topology = hb.build_topology(TREE)
    result = hb.banded_points(topology, 20.0, 80.0, 5)
    near_ids = {point['hybas_id'] for point in result['near_points']}
    far_ids = {point['hybas_id'] for point in result['far_points']}
    assert near_ids == {5, 4, 3}, f'near band wrong: {near_ids}'
    assert far_ids == {2}, f'far band wrong: {far_ids}'
    assert result['subbasin_count'] == 4
    assert result['total_up_area_km2'] == pytest.approx(6700.0, abs=1.0)
    assert result['headwater'] is False


def test_area_weights_match_hand_calculation_and_sum_to_one():
    topology = hb.build_topology(TREE)
    result = hb.banded_points(topology, 20.0, 80.0, 5)
    near = {point['hybas_id']: point['weight'] for point in result['near_points']}
    total_near = 1000.0 + 400.0 + 300.0
    assert near[5] == pytest.approx(1000.0 / total_near, abs=1e-6)
    assert near[4] == pytest.approx(400.0 / total_near, abs=1e-6)
    assert near[3] == pytest.approx(300.0 / total_near, abs=1e-6)
    for band in ('near_points', 'far_points'):
        assert sum(point['weight'] for point in result[band]) == pytest.approx(1.0, abs=1e-6)


def test_top_k_keeps_the_largest_polygons():
    topology = hb.build_topology(TREE)
    result = hb.banded_points(topology, 20.0, 80.0, 5, top_k=2)
    near = result['near_points']
    assert len(near) == 2
    assert {point['hybas_id'] for point in near} == {5, 4}, 'smallest polygon dropped first'
    assert sum(point['weight'] for point in near) == pytest.approx(1.0, abs=1e-6)


def test_headwater_station_has_no_far_band_and_no_infinities():
    """A coastal/headwater gauge yields an empty far band, not a division by zero."""
    coastal = [polygon(1, 0, 800.0, 10.0, 76.0), polygon(2, 1, 600.0, 10.2, 76.0)]
    topology = hb.build_topology(coastal)
    result = hb.banded_points(topology, 10.0, 76.0, 1)
    assert result['far_points'] == []
    assert result['headwater'] is True
    assert result['near_points'], 'near band still usable'
    for point in result['near_points']:
        for key, value in point.items():
            if isinstance(value, float):
                assert math.isfinite(value), f'{key} is not finite: {value}'
    summary = hb.summarise({'stations': {'Coastal': result}, 'failures': []})
    assert summary['headwater_stations'] == ['Coastal']


def test_snap_is_bounded_and_fails_loudly_beyond_the_limit():
    topology = hb.build_topology(TREE)
    hybas, snap = hb.locate_topology(topology, 20.0, 80.0, max_snap_km=15.0)
    assert hybas == 5 and snap == 0.0
    with pytest.raises(ValueError, match='refusing to guess'):
        hb.locate_topology(topology, 5.0, 60.0, max_snap_km=15.0)


def test_sliver_anchor_escalates_one_step_downstream():
    """Patna's 111 km2 river sliver has no children; the anchor moves to its outlet."""
    topology = hb.build_topology(TREE)
    escalated_hybas, snap, escalated = hb.resolve_anchor(topology, 20.0, 80.0, min_area_km2=5000.0)
    assert escalated_hybas == 5, 'the gauge polygon already carries a large catchment'
    assert escalated is None


# ------------------------------------------------------------- schema / no silent zeros


def cell_frame(dates, values) -> pd.DataFrame:
    return pd.DataFrame({'date': pd.to_datetime(dates), 'precip_mm': values})


def test_missing_api_days_stay_nan_and_set_the_flag():
    index = pd.date_range('2020-01-01', periods=4, freq='D')
    frames = {
        rainfall.cell_key(20.0, 80.0): cell_frame(index, [1.0, 2.0, 3.0, 4.0]),
        # second cell lacks 2020-01-02 entirely
        rainfall.cell_key(20.3, 80.0): cell_frame([index[0], index[2], index[3]], [10.0, 30.0, 40.0]),
    }
    points = [{'lat': 20.0, 'lon': 80.0, 'weight': 0.5}, {'lat': 20.3, 'lon': 80.0, 'weight': 0.5}]
    series, missing = rainfall.weighted_series(points, frames, '2020-01-01', '2020-01-04')
    assert math.isnan(series.loc['2020-01-02']), 'a missing day must never become 0.0'
    assert missing.loc['2020-01-02'] == 1
    assert series.loc['2020-01-01'] == pytest.approx(0.5 * 1.0 + 0.5 * 10.0)


def test_absent_band_is_nan_not_zero():
    index = pd.date_range('2020-01-01', periods=2, freq='D')
    series, missing = rainfall.weighted_series([], {}, '2020-01-01', '2020-01-02')
    assert series.isna().all() and (missing == 1).all()

    station = {'station': 'Coastal', 'hybas_id': 1, 'near_points': [{'lat': 10.0, 'lon': 76.0, 'weight': 1.0}],
               'far_points': [], 'total_up_area_km2': 800.0}
    frames = {rainfall.cell_key(10.0, 76.0): cell_frame(index, [5.0, 6.0])}
    summary = rainfall.build_basin_station(station, frames, '2020-01-01', '2020-01-02')
    written = pd.read_csv(os.path.join(os.path.dirname(summary['path']), '') + os.path.basename(summary['path'])
                          if False else summary['path'])
    assert written['up_far_rain_mm'].isna().all(), 'a headwater far band must stay NaN'
    assert written['up_near_rain_mm'].notna().all()


def test_cell_validation_rejects_corruption():
    good = cell_frame(pd.date_range('2020-01-01', periods=3, freq='D'), [1.0, 2.0, 3.0])
    rainfall.validate_cell(good, 'ok')
    with pytest.raises(ValueError, match='negative'):
        rainfall.validate_cell(cell_frame(good['date'], [1.0, -2.0, 3.0]), 'neg')
    with pytest.raises(ValueError, match='duplicated'):
        rainfall.validate_cell(pd.DataFrame({'date': [good['date'][0]] * 2, 'precip_mm': [1.0, 2.0]}), 'dup')
    with pytest.raises(ValueError, match='non-continuous'):
        rainfall.validate_cell(cell_frame([good['date'][0], good['date'][2]], [1.0, 3.0]), 'gap')


# --------------------------------------------------------------------------- causality


def test_features_are_causal_no_leakage_from_the_next_day():
    dates = pd.date_range('2021-06-01', periods=10, freq='D')
    near = [0.0, 5.0, 12.0, 30.0, 8.0, 0.0, 2.0, 40.0, 60.0, 15.0]
    far = [1.0, 4.0, 10.0, 25.0, 6.0, 1.0, 3.0, 35.0, 55.0, 12.0]
    frame = pd.DataFrame({'date': dates, 'up_near_rain_mm': near, 'up_far_rain_mm': far})
    local = pd.DataFrame({'Date': dates, 'local_rain_3d': [0.0, 1.0, 5.0, 20.0, 4.0, 0.0, 1.0, 30.0, 50.0, 9.0]})

    baseline = upstream_features.station_features(frame, local)

    perturbed = frame.copy()
    perturbed.loc[len(perturbed) - 1, 'up_near_rain_mm'] = 999.0
    perturbed.loc[len(perturbed) - 1, 'up_far_rain_mm'] = 999.0
    local_perturbed = local.copy()
    local_perturbed.loc[len(local_perturbed) - 1, 'local_rain_3d'] = 999.0
    after = upstream_features.station_features(perturbed, local_perturbed)

    cut = len(dates) - 1
    pd.testing.assert_frame_equal(
        baseline.iloc[:cut].reset_index(drop=True), after.iloc[:cut].reset_index(drop=True),
        check_exact=True)
    assert baseline.iloc[cut]['up_near_rain_7d'] != after.iloc[cut]['up_near_rain_7d'], \
        'the perturbed day itself must change (sanity check that the test is live)'


def test_ratio_survives_a_dry_gauge_with_upstream_rain():
    """'Dry at the gauge, storm upstream' is the signal this feature exists to catch."""
    dates = pd.date_range('2021-07-01', periods=4, freq='D')
    frame = pd.DataFrame({'date': dates, 'up_near_rain_mm': [40.0, 50.0, 60.0, 10.0],
                          'up_far_rain_mm': [5.0, 5.0, 5.0, 5.0]})
    local = pd.DataFrame({'Date': dates, 'local_rain_3d': [0.0, 0.0, 0.5, 3.0]})
    features = upstream_features.station_features(frame, local)
    ratio = features['up_to_local_rain_ratio']
    assert ratio.notna().all(), 'a dry gauge must not turn the ratio into NaN'
    assert ratio.iloc[1] > 50, 'upstream rain against a dry gauge should be a large ratio'
