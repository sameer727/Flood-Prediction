"""Live upstream-reservoir-free upstream *rainfall* features at inference time.

Training builds ``up_near_rain_*`` / ``up_far_rain_*`` / ``up_basin_api_7d`` /
``up_to_local_rain_ratio`` from the HydroBASINS-weighted rain series of each gauge
(``catchment_rainfall.build_basin_station`` + ``upstream_features.station_features``).
Serving must compute the *same* numbers from the *same* functions, or a promoted model would
be fed a different distribution than it was fitted on.

This module is that bridge:

* it resolves the nearest mapped gauge for a coordinate,
* reads the cached 0.15-degree ERA5 grid cells first and only then hits Open-Meteo,
* caches the resulting feature row in memory with a TTL so a page load never fans out,
* returns ``NaN`` (never ``0.0``) when the upstream series is unavailable, plus an explicit
  ``upstream_context`` so the API can say whether the answer used basin data.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

import catchment_rainfall as rain
import hydrobasins_catchment as hb
import upstream_features as features

ROOT = os.path.dirname(os.path.abspath(__file__))
MAPPING = os.path.join(ROOT, 'data', 'hydrobasins', 'station_upstream_basins.json')

#: How long a computed feature row is reused before the cells are re-read.
CACHE_TTL_SECONDS = float(os.environ.get('UPSTREAM_CACHE_TTL', '21600'))
#: Days of history needed for the 14-day far band, the 21-day API decay and today's ratio.
LOOKBACK_DAYS = int(os.environ.get('UPSTREAM_LOOKBACK_DAYS', '45'))
#: A click further than this from every mapped gauge is served as local-only.
SNAP_KM = float(os.environ.get('UPSTREAM_SNAP_KM', '40'))

_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_MAPPING_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


def load_mapping(path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """station -> mapping entry (cached; the artifact is committed and static)."""
    global _MAPPING_CACHE
    path = path or MAPPING
    if _MAPPING_CACHE is not None and path == MAPPING:
        return _MAPPING_CACHE
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    stations = payload.get('stations') or {}
    if path == MAPPING:
        _MAPPING_CACHE = stations
    return stations


def nearest_gauge(lat: float, lon: float, max_km: float = SNAP_KM,
                  mapping: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[str]:
    """Nearest mapped gauge within ``max_km``, or None (never a distant proxy)."""
    stations = mapping if mapping is not None else load_mapping()
    best_name, best_gap = None, float('inf')
    for name, entry in stations.items():
        if entry.get('lat') is None or entry.get('lon') is None:
            continue
        gap = hb.distance_km(lat, lon, float(entry['lat']), float(entry['lon']))
        if gap < best_gap:
            best_name, best_gap = name, gap
    if best_name is None or best_gap > max_km:
        return None
    return best_name


def _required_keys(entry: Dict[str, Any]) -> Tuple[List[str], Dict[str, Tuple[float, float]]]:
    keys: List[str] = []
    coords: Dict[str, Tuple[float, float]] = {}
    for band in ('near_points', 'far_points'):
        for point in entry.get(band) or []:
            key = rain.cell_key(point['lat'], point['lon'])
            if key not in coords:
                keys.append(key)
                coords[key] = (float(point['lat']), float(point['lon']))
    return keys, coords


def load_frames(keys: Sequence[str], start: str, end: str,
                allow_fetch: bool = True) -> Dict[str, pd.DataFrame]:
    """Cached cells first; a network fetch only for what is missing and allowed."""
    frames: Dict[str, pd.DataFrame] = {}
    missing: List[str] = []
    for key in keys:
        try:
            cached = rain.load_cell(key, start, end)
        except ValueError:
            cached = None  # a corrupt cache entry is refetched, never used
        if cached is not None:
            frames[key] = cached
        else:
            missing.append(key)
    if missing and allow_fetch:
        coords = {key: _coords_for(key, keys) for key in missing}
        try:
            fetched = rain.fetch_cells(missing, {k: v for k, v in coords.items() if v},
                                       start, end, pause=0.2, retries=1)
            frames.update(fetched)
        except Exception:  # rate limit, offline: fall through with what we have
            pass
    return frames


def _coords_for(key: str, keys: Sequence[str]) -> Optional[Tuple[float, float]]:
    lat_text, lon_text = key.split('_')
    return float(lat_text), float(lon_text)


def station_upstream_frame(station: str, asof: Optional[_dt.date] = None,
                           lookback_days: int = LOOKBACK_DAYS,
                           allow_fetch: bool = True,
                           mapping: Optional[Dict[str, Dict[str, Any]]] = None
                           ) -> Optional[pd.DataFrame]:
    """Daily near/far upstream rain for one gauge, exactly as training built it."""
    stations = mapping if mapping is not None else load_mapping()
    entry = stations.get(station)
    if not entry:
        return None
    asof = asof or _dt.date.today()
    start = (asof - _dt.timedelta(days=lookback_days)).isoformat()
    end = asof.isoformat()
    keys, _coords = _required_keys(entry)
    if not keys:
        return None
    frames = load_frames(keys, start, end, allow_fetch=allow_fetch)
    if not frames:
        return None
    near, _near_missing = rain.weighted_series(entry.get('near_points') or [], frames, start, end)
    if entry.get('far_points'):
        far, _far_missing = rain.weighted_series(entry['far_points'], frames, start, end)
    else:
        far = pd.Series(np.nan, index=near.index, dtype='float64')
    return pd.DataFrame({'date': near.index,
                         'up_near_rain_mm': near.round(3).to_numpy(),
                         'up_far_rain_mm': far.round(3).to_numpy()})


def local_rain_frame(station: str, asof: Optional[_dt.date] = None,
                     lookback_days: int = LOOKBACK_DAYS, allow_fetch: bool = True,
                     mapping: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[pd.DataFrame]:
    """The gauge's own 3-day rain, the denominator of ``up_to_local_rain_ratio``."""
    stations = mapping if mapping is not None else load_mapping()
    entry = stations.get(station)
    if not entry or entry.get('lat') is None:
        return None
    asof = asof or _dt.date.today()
    start = (asof - _dt.timedelta(days=lookback_days)).isoformat()
    key = rain.cell_key(float(entry['lat']), float(entry['lon']))
    frames = load_frames([key], start, asof.isoformat(), allow_fetch=allow_fetch)
    frame = frames.get(key)
    if frame is None:
        return None
    series = frame.set_index('date')['precip_mm'].astype('float64')
    return pd.DataFrame({'Date': series.index,
                         'local_rain_3d': series.rolling(3, min_periods=1).sum().to_numpy()})


def _future_row(predictors: pd.DataFrame, asof: _dt.date) -> Dict[str, float]:
    """Map the causal feature frame onto the named feature dict for one day.

    ``upstream_features.station_features`` computes rolling sums over the frame it is given.
    Training calls it on a frame that continues to the end of the dataset, so a row's value
    depends only on days <= t (all windows look backwards). Serving reproduces that by
    padding the frame with NaN days after ``asof`` - NaN does not change a backward window,
    and it keeps the same code path rather than a second implementation.
    """
    target = pd.Timestamp(asof)
    if target not in set(predictors['date']):
        return {}
    padded = predictors
    if predictors['date'].max() < target:
        extra = pd.DataFrame({'date': pd.date_range(predictors['date'].max(), target, freq='D')[1:]})
        padded = pd.concat([predictors, extra], ignore_index=True)
    row = padded[padded['date'] == target].iloc[0]
    return {name: (float(row[name]) if name in row and pd.notna(row[name]) else float('nan'))
            for name in features.FEATURES}


def upstream_features_for(station: Optional[str], asof: Optional[_dt.date] = None,
                          allow_fetch: bool = True, ttl: Optional[float] = None
                          ) -> Dict[str, Any]:
    """Cached feature dict for a gauge, with an explicit context for the API response."""
    ttl = CACHE_TTL_SECONDS if ttl is None else ttl
    asof = asof or _dt.date.today()
    key = f'{station}|{asof.isoformat()}|{int(allow_fetch)}'

    with _LOCK:
        cached = _CACHE.get(key)
        if cached and (time.monotonic() - cached[0]) < ttl:
            return dict(cached[1])

    empty = {name: float('nan') for name in features.FEATURES}
    result: Dict[str, Any] = {'features': empty, 'context': 'local_only',
                              'station': station, 'asof': asof.isoformat(),
                              'reason': 'no mapped gauge within the snap distance'}
    if station:
        frame = station_upstream_frame(station, asof, allow_fetch=allow_fetch)
        local = local_rain_frame(station, asof, allow_fetch=allow_fetch)
        if frame is not None and len(frame):
            computed = features.station_features(frame, local=local)
            values = _future_row(computed, asof)
            if values and any(pd.notna(value) for value in values.values()):
                result = {'features': values, 'context': 'gauge', 'station': station,
                          'asof': asof.isoformat(), 'reason': None}
            else:
                result['reason'] = 'upstream rain series did not cover today'
        else:
            result['reason'] = 'upstream rain unavailable (cells not cached and fetch failed)'

    with _LOCK:
        _CACHE[key] = (time.monotonic(), dict(result))
    return result


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def feature_vector(base: Dict[str, float], upstream: Dict[str, Any],
                   model_features: Sequence[str]) -> Dict[str, float]:
    """Model-ready row: base features by name, upstream ones from the cached dict, else NaN."""
    row: Dict[str, float] = {}
    for name in model_features:
        if name in features.FEATURES:
            row[name] = float(upstream['features'].get(name, float('nan')))
            continue
        # the request payload uses underscored keys ('Annual_Rainfall') while the model
        # was fitted on spaced column names ('Annual Rainfall')
        underscored = name.replace(' ', '_')
        if name in base:
            row[name] = float(base[name])
        elif underscored in base:
            row[name] = float(base[underscored])
        else:
            row[name] = float('nan')
    return row
