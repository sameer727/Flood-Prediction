"""One honest payload for the model-transparency dashboard.

Every number on the dashboard comes from here, and every number here comes from a committed
artifact or the disk. Nothing is typed into the template or the JS, so the page cannot drift
away from what the repository actually measured (it already had: the older page rendered a
`model_report.json` snapshot that still claimed 56 gauges and 17 state policies).

Missing optional artifacts degrade to ``null`` (and the UI says "not measured") instead of
inventing a value or raising a 500.
"""
from __future__ import annotations

import glob
import json
import os
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.abspath(__file__))

PATHS = {
    'model_report': os.path.join(ROOT, 'data', 'dated', 'model_report.json'),
    'policy': os.path.join(ROOT, 'data', 'dated', 'decision_policy.json'),
    'profiles': os.path.join(ROOT, 'data', 'dated', 'state_profiles.json'),
    'events': os.path.join(ROOT, 'data', 'processed', 'flood_events_ingestion_report.json'),
    'reservoirs': os.path.join(ROOT, 'data', 'hydrobasins', 'reservoir_gauge_links.json'),
    'canonical_eval': os.path.join(ROOT, 'data', 'processed', 'real_flood_eval.json'),
    'reliability': os.path.join(ROOT, 'data', 'dated', 'calibration_reliability.json'),
    'meta': os.path.join(ROOT, 'models', 'model_meta.json'),
    'telemetry': os.path.join(ROOT, 'data', 'processed', 'reservoir_telemetry_canonical.csv'),
    'upstream_mapping': os.path.join(ROOT, 'data', 'hydrobasins',
                                     'station_upstream_basins.json'),
    'upstream_parts': os.path.join(ROOT, 'data', 'dated', 'upstream_rain_parts'),
    'upstream_cells': os.path.join(ROOT, 'data', 'dated', 'upstream_rain_cells'),
    'collection_manifest': os.path.join(ROOT, 'data', 'dated', 'collection_manifest.json'),
}

CAVEATS = [
    'The training label is a discharge proxy (each gauge\'s own 95th percentile), not a '
    'reported flood. Only the yardstick cards use real reported events.',
    'The model sees rainfall, modelled discharge and soil moisture. It cannot see a glacial '
    'lake outburst: the 2023-10-04 Sikkim (Teesta) event is missed by design, at p~0.014.',
    'Conformal intervals are split-conformal on the validation window; the empirical '
    'coverage on the untouched holdout is reported next to the nominal target, never instead.',
    'Upstream watershed rainfall is collected only for part of the country so far; the '
    'freshness panel shows the exact count and no upstream feature is imputed as zero.',
]


def _read(path_key: str) -> Optional[Dict[str, Any]]:
    path = PATHS.get(path_key)
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except (json.JSONDecodeError, OSError):
        return None


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number  # drop NaN


def _upstream_freshness(mapping: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Backfill progress straight from disk: parts written and grid cells cached."""
    stations = (mapping or {}).get('stations') or {}
    parts = len(glob.glob(os.path.join(PATHS['upstream_parts'], '*.csv')))
    needed: set = set()
    for entry in stations.values():
        for band in ('near_points', 'far_points'):
            for point in entry.get(band) or []:
                snapped_lat = round(round(float(point['lat']) / 0.15) * 0.15, 4)
                snapped_lon = round(round(float(point['lon']) / 0.15) * 0.15, 4)
                needed.add(f'{snapped_lat:.4f}_{snapped_lon:.4f}')
    cached = 0
    for key in needed:
        if os.path.exists(os.path.join(PATHS['upstream_cells'], f'{key}.csv')):
            cached += 1
    return {
        'gauges_with_parts': parts,
        'gauges_total': len(stations),
        'cells_needed': len(needed),
        'cells_cached': cached,
        'cells_missing': max(len(needed) - cached, 0),
        'complete': bool(needed) and cached == len(needed),
    }


def _reservoir_freshness(links: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    diagnostics = (links or {}).get('diagnostics') or {}
    live_rows = 0
    path = PATHS['telemetry']
    if os.path.exists(path):
        with open(path, encoding='utf-8') as handle:
            live_rows = max(sum(1 for _ in handle) - 1, 0)
    return {
        'reservoirs_mapped': diagnostics.get('reservoirs_mapped_to_basin'),
        'reservoirs_linked': diagnostics.get('reservoirs_linked'),
        'gauges_with_reservoir': diagnostics.get('gauges_with_reservoir'),
        'telemetry_rows': live_rows,
        'live_feeds': 0,
        'manual_contract': True,
    }


def _state_rows(profiles: Optional[Dict[str, Any]], policy: Optional[Dict[str, Any]],
                links: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    references = (profiles or {}).get('references') or {}
    policy_states = (policy or {}).get('states') or {}
    unsupported = (policy or {}).get('unsupported_states') or {}
    gauges = (links or {}).get('gauges') or {}
    rows: List[Dict[str, Any]] = []
    for state, reference in sorted(references.items()):
        entry = policy_states.get(state) or {}
        gauge = reference.get('station')
        link = gauges.get(gauge) or {}
        capped = bool(entry.get('fitted_cutoff'))
        status = 'Fallback'
        if reference.get('supported') is False:
            status = 'Unsupported'
        elif reference.get('status') == 'far_proxy':
            status = 'Far proxy'
        elif reference.get('supported'):
            status = 'Supported'
        rows.append({
            'state': state,
            'gauge': gauge,
            'status': status,
            'distance_km': _num(reference.get('distance_km')),
            'station_days': reference.get('station_days'),
            'cost_cutoff': _num(entry.get('cost_cutoff')),
            'f2_cutoff': _num(entry.get('f2_cutoff')),
            'validation_positives': entry.get('flood_days'),
            'precision': _num(entry.get('precision')),
            'recall': _num(entry.get('recall')),
            'cutoff_capped': capped,
            'fitted_cutoff': _num(entry.get('fitted_cutoff')),
            'cutoff_source': entry.get('cutoff_source'),
            'upstream_dams': link.get('reservoir_count', 0),
            'upstream_capacity_bcm': _num(link.get('total_upstream_capacity_bcm')),
            'unsupported_reason': (unsupported.get(state) or {}).get('reason'),
        })
    return rows


def build_payload() -> Dict[str, Any]:
    report = _read('model_report') or {}
    policy = _read('policy') or {}
    profiles = _read('profiles') or {}
    events = _read('events') or {}
    links = _read('reservoirs') or {}
    canonical = _read('canonical_eval') or {}
    reliability = _read('reliability') or {}
    meta = _read('meta') or {}

    gfd = report.get('real_floods_gfd_only') or {}
    curated = report.get('real_floods_with_curated') or {}
    holdout = policy.get('holdout') or {}
    at_cutoff = holdout.get('at_cutoff') or {}
    conformal = policy.get('conformal') or {}
    reported_calibration = reliability.get('reported') or {}

    canonical_windows = canonical.get('windows') or {}
    canonical_main = canonical_windows.get('2019+ matched real floods') or {}
    canonical_metrics = canonical_main.get('metrics') or {}

    yardsticks = {
        'gfd_2018': {
            'available': bool(gfd),
            'window': gfd.get('window'),
            'flood_days': gfd.get('flood_days'),
            'roc_auc': _num(gfd.get('roc_auc')),
            'pr_auc': _num(gfd.get('pr_auc')),
            'base_rate': _num(gfd.get('base_rate')),
            'brier': _num(reported_calibration.get('brier')),
            'ece': _num(reported_calibration.get('ece')),
            'cutoffs': gfd.get('cutoffs') or [],
            'source': 'data/dated/model_report.json + data/dated/calibration_reliability.json',
        },
        'holdout': {
            'available': bool(holdout),
            'window': holdout.get('window'),
            'rows': holdout.get('rows'),
            'flood_days': holdout.get('flood_days'),
            'f2': _num(at_cutoff.get('f2')),
            'missed_flood_rate': _num(at_cutoff.get('missed_flood_rate')),
            'brier': _num(at_cutoff.get('brier')),
            'ece': _num(at_cutoff.get('ece')),
            'cutoff': _num(at_cutoff.get('cutoff')),
            'conformal_half_width': _num(conformal.get('half_width')),
            'conformal_nominal': _num(conformal.get('coverage')),
            'conformal_empirical': _num(holdout.get('conformal_empirical_coverage')),
            'source': 'data/dated/decision_policy.json (holdout block, never used for fitting)',
        },
        'canonical': {
            'available': bool(canonical_metrics),
            'window': canonical_main.get('window'),
            'events_in_window': canonical_main.get('events_in_window'),
            'events_matched': canonical_main.get('events_matched'),
            'event_recall': _num(canonical_metrics.get('event_recall')),
            'roc_auc': _num(canonical_metrics.get('roc_auc')),
            'pr_auc': _num(canonical_metrics.get('pr_auc')),
            'cutoff_metrics': canonical_metrics.get('at_global_cutoff') or {},
            'labelled_events': events.get('events_out'),
            'events_valid': events.get('rows_valid'),
            'events_rejected': events.get('rows_rejected'),
            'ingested_at': events.get('generated_at'),
            'events_by_source': events.get('events_by_source') or {},
            'source': 'data/processed/real_flood_eval.json + flood_events_ingestion_report.json',
        },
    }

    calibration = {
        'available': bool(reliability.get('proxy')),
        'label_kind': reliability.get('label_kind'),
        'window': reliability.get('window'),
        'rows': reliability.get('rows'),
        'bins': (reliability.get('proxy') or {}).get('reliability') or [],
        'brier': _num((reliability.get('proxy') or {}).get('brier')),
        'ece': _num((reliability.get('proxy') or {}).get('ece')),
        'reported': reliability.get('reported'),
        'conformal': conformal,
        'policy_conformal_empirical': _num(holdout.get('conformal_empirical_coverage')),
    }

    states = _state_rows(profiles, policy, links)
    supported = [row for row in states if row['status'] in ('Supported', 'Far proxy')]
    freshness = {
        'states_mapped': len(supported),
        'states_total': len(states),
        'far_proxy_states': sum(1 for row in states if row['status'] == 'Far proxy'),
        'gauges_total': profiles.get('stations'),
        'station_days': profiles.get('station_days'),
        'upstream': _upstream_freshness(_read('upstream_mapping')),
        'reservoir': _reservoir_freshness(links),
        'ingestion': {
            'events': events.get('events_out'),
            'rows_valid': events.get('rows_valid'),
            'rows_rejected': events.get('rows_rejected'),
            'generated_at': events.get('generated_at'),
        },
        'report_snapshot': {
            'generated_at': report.get('generated_at'),
            'stations': (report.get('dataset') or {}).get('stations'),
            'station_days': (report.get('dataset') or {}).get('station_days'),
            'note': 'model_report.json is a snapshot; counts above it are read live',
        },
    }

    return {
        'success': True,
        'generated_at': max(filter(None, [
            report.get('generated_at'), policy.get('generated_from'), events.get('generated_at'),
            reliability.get('window') and 'calibration-artifact',
        ]), default=None),
        'model': {
            'name': meta.get('best_model') or report.get('active_model'),
            'features': meta.get('features_sequence') or report.get('model_features') or [],
            'feature_count': len(meta.get('features_sequence')
                                 or report.get('model_features') or []),
            'trained_at': meta.get('trained_at_utc'),
            'calibration': meta.get('calibration'),
            'split': meta.get('split'),
            'selection_metric': meta.get('selection_metric'),
        },
        'yardsticks': yardsticks,
        'calibration': calibration,
        'states': states,
        'freshness': freshness,
        'caveats': list(CAVEATS),
        'sources': {name: os.path.relpath(path, ROOT) for name, path in PATHS.items()
                    if os.path.exists(path)},
        'missing_artifacts': [name for name, path in PATHS.items()
                              if not os.path.exists(path)],
        'curated_fixture': {
            'available': bool(curated),
            'window': curated.get('window'),
            'roc_auc': _num(curated.get('roc_auc')),
            'pr_auc': _num(curated.get('pr_auc')),
            'flood_days': curated.get('flood_days'),
        },
    }
