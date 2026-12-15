"""Hierarchical per-state probability calibration with a safe fallback.

Isotonic regression overfits hard on states with only a handful of validation flood days,
so calibrator type is chosen per state from three tiers:

    Tier A  per-state isotonic   >= 30 validation positives and >= 300 validation rows, and
                                 it must beat the global calibrator on held-out validation
    Tier B  per-state sigmoid    >= 15 validation positives (2 parameters, no step overfit)
    Tier C  global sigmoid       everything else: thin states, unsupported states, unseen
                                 states, and any state whose local curve degrades validation

Zero-leakage contract
---------------------
* The base model is the shipped one (trained on the first 60% of the timeline only).
* Every calibrator is fitted on the 60-75% validation window. The 75-100% holdout and all
  real-flood evaluation data are read only by ``--ablate`` and never by fitting.
* Type selection uses a **chronological half-split inside the validation window**: the
  first half fits each candidate, the second half scores it (Brier). Selection therefore
  never sees the holdout, and never scores a candidate on the rows it was fitted on.
* The chosen candidate is then refitted on the full validation window (standard practice:
  select on a chronological split, fit on all validation data).

Probabilities are clipped to ``[1e-4, 1 - 1e-4]`` so nothing collapses to a brittle 0/1.

Usage:
    python regional_calibrator.py                 # fit and save the artifact
    python regional_calibrator.py --ablate        # fit, then run the promotion gate
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression

import calibration_metrics

ROOT = os.path.dirname(os.path.abspath(__file__))
DATED = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
STATION_STATES = os.path.join(ROOT, 'data', 'dated', 'station_states.csv')
MODEL_DIR = os.path.join(ROOT, 'models')
ARTIFACT = os.path.join(MODEL_DIR, 'regional_calibrator.pkl')
REPORT = os.path.join(MODEL_DIR, 'regional_calibrator_report.json')
ABLATION = os.path.join(ROOT, 'data', 'dated', 'regional_calibration_ablation.json')

TRAIN_END = 0.60
VALIDATION_END = 0.75
MIN_ISOTONIC_POSITIVES = 30
MIN_ISOTONIC_ROWS = 300
MIN_SIGMOID_POSITIVES = 15
MIN_ASSESS_ROWS = 20
MIN_ASSESS_POSITIVES = 3
CLIP_LOW = 1e-4
CLIP_HIGH = 1.0 - 1e-4
MID_BAND = (0.10, 0.70)

#: Gate values from the locked holdout (MODEL_QUALITY.md section 15).
GATE_BRIER = 0.0391
GATE_ECE = 0.0184
GFD_GATE_AUC = 0.870
GFD_GATE_PR = 0.435


# ------------------------------------------------------------------ score plumbing


def load_base_scores(model_dir: str = MODEL_DIR) -> Tuple[Callable[[pd.DataFrame], np.ndarray],
                                                        Callable[[pd.DataFrame], np.ndarray]]:
    """Return (raw tree score, locked calibrated score) functions for the same artifact."""
    model = joblib.load(os.path.join(model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(model_dir, 'scaler.save'))
    frozen = getattr(model, 'estimator', model)
    base = getattr(frozen, 'estimator', frozen)
    features = list(getattr(base, 'feature_names_in_', []))

    def scored(frame: pd.DataFrame) -> np.ndarray:
        matrix = scaler.transform(frame[features])
        return scored_matrix(matrix)

    def scored_matrix(matrix: np.ndarray) -> np.ndarray:
        return base.predict_proba(matrix)[:, 1]

    def locked(frame: pd.DataFrame) -> np.ndarray:
        return model.predict_proba(scaler.transform(frame[features]))[:, 1]

    return scored, locked


def temporal_slices(frame: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """The exact chronological split used by training: 0-60 / 60-75 / 75-100 by date."""
    ordered = frame.sort_values('Date').reset_index(drop=True)
    total = len(ordered)
    return (ordered.iloc[:int(total * TRAIN_END)],
            ordered.iloc[int(total * TRAIN_END):int(total * VALIDATION_END)],
            ordered.iloc[int(total * VALIDATION_END):])


def station_state_map(path: str = STATION_STATES) -> Dict[str, str]:
    frame = pd.read_csv(path)
    return {str(row['station']): str(row['state'])
            for row in frame.to_dict('records') if row.get('state')}


def clip(probabilities: np.ndarray) -> np.ndarray:
    """Keep every probability strictly inside (0, 1)."""
    return np.clip(np.asarray(probabilities, dtype='float64'), CLIP_LOW, CLIP_HIGH)


# -------------------------------------------------------------------- calibrator shapes


def fit_platt(raw: np.ndarray, labels: np.ndarray) -> Dict[str, Any]:
    """Platt scaling: a 2-parameter logistic fit of the raw score (sklearn's sigmoid)."""
    model = LogisticRegression(C=1e6, solver='lbfgs', max_iter=1000)
    model.fit(np.asarray(raw).reshape(-1, 1), np.asarray(labels).astype(int))
    return {'kind': 'platt', 'model': model}


def fit_isotonic(raw: np.ndarray, labels: np.ndarray) -> Dict[str, Any]:
    model = IsotonicRegression(out_of_bounds='clip', y_min=0.0, y_max=1.0)
    model.fit(np.asarray(raw, dtype='float64'), np.asarray(labels, dtype='float64'))
    return {'kind': 'isotonic', 'model': model}


def apply_curve(curve: Dict[str, Any], raw: np.ndarray) -> np.ndarray:
    raw = np.asarray(raw, dtype='float64')
    if curve['kind'] == 'platt':
        return clip(curve['model'].predict_proba(raw.reshape(-1, 1))[:, 1])
    return clip(curve['model'].predict(raw))


# ------------------------------------------------------------------ hierarchical fitting


def _scores(labels: Sequence[int], probabilities: np.ndarray) -> Dict[str, float]:
    labels = np.asarray(labels, dtype=int)
    if len(labels) == 0 or len(set(labels.tolist())) < 2:
        return {'brier': float('nan'), 'ece': float('nan')}
    return {'brier': round(calibration_metrics.brier_score(labels, probabilities), 5),
            'ece': round(calibration_metrics.expected_calibration_error(labels, probabilities), 5)}


def fit_regional(val_frame: pd.DataFrame, raw_val: np.ndarray,
                 states: Sequence[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Fit the global calibrator and pick a tier per state. Nothing outside ``val_frame``.

    ``val_frame`` must carry Date, Target and state. Selection uses a chronological
    half-split of that window; the final curves are refitted on the whole window.
    """
    ordered = val_frame.assign(raw=raw_val).sort_values('Date').reset_index(drop=True)
    half = len(ordered) // 2
    fit_part = ordered.iloc[:half]
    assess_part = ordered.iloc[half:]

    global_curve = fit_platt(fit_part['raw'].to_numpy(), fit_part['Target'].to_numpy())
    global_assess = _scores(assess_part['Target'].to_numpy(),
                            apply_curve(global_curve, assess_part['raw'].to_numpy()))

    report: Dict[str, Any] = {
        'selection': {
            'method': 'chronological half-split inside the validation window',
            'fit_rows': int(len(fit_part)), 'assess_rows': int(len(assess_part)),
            'fit_window': [str(fit_part['Date'].min().date()), str(fit_part['Date'].max().date())],
            'assess_window': [str(assess_part['Date'].min().date()), str(assess_part['Date'].max().date())],
            'global_assess': global_assess,
        },
        'states': {},
    }
    curves: Dict[str, Dict[str, Any]] = {}

    for state in states:
        state_fit = fit_part[fit_part['state'] == state]
        state_assess = assess_part[assess_part['state'] == state]
        fit_positives = int(state_fit['Target'].sum())
        assess_positives = int(state_assess['Target'].sum())
        val_rows = int((ordered['state'] == state).sum())
        val_positives = int(ordered.loc[ordered['state'] == state, 'Target'].sum())

        entry: Dict[str, Any] = {
            'val_rows': val_rows, 'val_positives': val_positives,
            'fit_rows': int(len(state_fit)), 'fit_positives': fit_positives,
            'assess_rows': int(len(state_assess)), 'assess_positives': assess_positives,
        }

        candidates: List[Tuple[str, Dict[str, Any], Dict[str, float]]] = []
        can_assess = (len(state_assess) >= MIN_ASSESS_ROWS
                      and assess_positives >= MIN_ASSESS_POSITIVES)
        if can_assess and fit_positives >= MIN_ISOTONIC_POSITIVES and len(state_fit) >= MIN_ISOTONIC_ROWS:
            curve = fit_isotonic(state_fit['raw'].to_numpy(), state_fit['Target'].to_numpy())
            candidates.append(('isotonic', curve, _scores(state_assess['Target'].to_numpy(),
                                                          apply_curve(curve, state_assess['raw'].to_numpy()))))
        if can_assess and fit_positives >= MIN_SIGMOID_POSITIVES:
            curve = fit_platt(state_fit['raw'].to_numpy(), state_fit['Target'].to_numpy())
            candidates.append(('sigmoid', curve, _scores(state_assess['Target'].to_numpy(),
                                                         apply_curve(curve, state_assess['raw'].to_numpy()))))

        selected = 'global_fallback'
        chosen_curve = None
        best = global_assess['brier']
        for name, curve, assess in sorted(candidates, key=lambda item: 0 if item[0] == 'sigmoid' else 1):
            if assess['brier'] == assess['brier'] and assess['brier'] <= best:  # <= keeps ties simple
                selected, chosen_curve, best = name, curve, assess['brier']
                entry['selection_assess'] = assess
                break

        if selected != 'global_fallback' and chosen_curve is not None:
            # refit the chosen family on the full validation window for that state
            state_all = ordered[ordered['state'] == state]
            curves[state] = (fit_isotonic(state_all['raw'].to_numpy(), state_all['Target'].to_numpy())
                             if selected == 'isotonic'
                             else fit_platt(state_all['raw'].to_numpy(), state_all['Target'].to_numpy()))
            entry['method_selected'] = selected
        else:
            entry['method_selected'] = 'global_fallback'
            entry['reason'] = ('insufficient validation support' if not candidates
                               else 'local curve did not beat the global calibrator')
        report['states'][state] = entry

    # report before/after on the full validation window (the numbers the gate quotes)
    global_all = apply_curve(global_curve, ordered['raw'].to_numpy())
    report['validation_overall'] = {
        'before': _scores(ordered['Target'].to_numpy(), ordered['raw'].to_numpy()),
        'after_global': _scores(ordered['Target'].to_numpy(), global_all),
    }
    hierarchical = apply_hierarchical(global_curve, curves, ordered)
    report['validation_overall']['after_hierarchical'] = _scores(ordered['Target'].to_numpy(), hierarchical)
    for state, entry in report['states'].items():
        rows = ordered[ordered['state'] == state]
        before = apply_curve(global_curve, rows['raw'].to_numpy())
        after = apply_hierarchical(global_curve, curves, rows)
        entry['val_brier_before'] = _scores(rows['Target'].to_numpy(), before)['brier']
        entry['val_brier_after'] = _scores(rows['Target'].to_numpy(), after)['brier']
        entry['val_ece_before'] = _scores(rows['Target'].to_numpy(), before)['ece']
        entry['val_ece_after'] = _scores(rows['Target'].to_numpy(), after)['ece']

    return {'global': global_curve, 'per_state': curves}, report


def apply_hierarchical(global_curve: Dict[str, Any], curves: Dict[str, Dict[str, Any]],
                       frame: pd.DataFrame) -> np.ndarray:
    """Apply the per-state curve where one exists, the global curve everywhere else."""
    raw = frame['raw'].to_numpy()
    output = apply_curve(global_curve, raw)
    for state, curve in curves.items():
        mask = (frame['state'] == state).to_numpy()
        if mask.any():
            output[mask] = apply_curve(curve, raw[mask])
    return clip(output)


# ----------------------------------------------------------------------- serving object


class RegionalCalibrator:
    """Serving wrapper: raw tree score + station state -> calibrated probability."""

    def __init__(self, global_curve: Dict[str, Any], per_state: Dict[str, Dict[str, Any]],
                 report: Optional[Dict[str, Any]] = None):
        self.global_curve = global_curve
        self.per_state = per_state
        self.report = report or {}

    def apply(self, raw: np.ndarray | float, state: Optional[str] = None) -> np.ndarray:
        """Unknown, missing or uncovered states route cleanly to the global calibrator."""
        array = np.atleast_1d(np.asarray(raw, dtype='float64'))
        curve = self.per_state.get(state) if isinstance(state, str) else None
        if curve is None:
            return apply_curve(self.global_curve, array)
        return apply_curve(curve, array)

    def apply_frame(self, frame: pd.DataFrame) -> np.ndarray:
        """Vectorised apply for a frame carrying ``raw`` and ``state`` columns."""
        return apply_hierarchical(self.global_curve, self.per_state, frame)

    def save(self, path: str = ARTIFACT, report_path: str = REPORT) -> None:
        """Persist a portable payload rather than the class instance.

        Pickling the instance would record the module the class happened to be defined
        in (``__main__`` when the CLI saved it) and the serving process could not
        unpickle it. A dict of sklearn curves plus metadata always loads.
        """
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {'format': 'regional-calibrator-v1',
                   'global': self.global_curve,
                   'per_state': self.per_state,
                   'report': self.report}
        with open(path, 'wb') as handle:
            pickle.dump(payload, handle)
        if self.report:
            with open(report_path, 'w', encoding='utf-8', newline='\n') as handle:
                json.dump(self.report, handle, indent=2)

    @staticmethod
    def load(path: str = ARTIFACT) -> Optional['RegionalCalibrator']:
        if not os.path.exists(path):
            return None
        with open(path, 'rb') as handle:
            payload = pickle.load(handle)
        if not isinstance(payload, dict) or 'global' not in payload:
            raise ValueError(f'{path}: unexpected calibrator payload')
        return RegionalCalibrator(payload['global'], payload.get('per_state') or {},
                                  payload.get('report') or {})


def build(dated_path: str = DATED, model_dir: str = MODEL_DIR,
          station_states: str = STATION_STATES,
          states: Optional[Sequence[str]] = None) -> RegionalCalibrator:
    """Fit the hierarchical calibrator from the shipped model and the validation window."""
    frame = pd.read_csv(dated_path, parse_dates=['Date'])
    mapping = station_state_map(station_states)
    frame['state'] = frame['Station'].map(mapping)
    _train, validation, _test = temporal_slices(frame)
    validation = validation.dropna(subset=['state']).reset_index(drop=True)
    if validation.empty:
        raise SystemExit('validation window is empty - check the dated dataset')
    scoring, _locked = load_base_scores(model_dir)
    raw = scoring(validation)
    ordered_states = list(states) if states else sorted(validation['state'].unique())
    curves, report = fit_regional(validation, raw, ordered_states)
    report['fitted_on'] = 'validation window (60-75% of the timeline) only'
    report['base_model'] = os.path.relpath(os.path.join(model_dir, 'flood_model.pkl'), ROOT)
    report['clip'] = [CLIP_LOW, CLIP_HIGH]
    return RegionalCalibrator(curves['global'], curves['per_state'], report)


# --------------------------------------------------------------------------- ablation


def mid_band_scores(labels: np.ndarray, probabilities: np.ndarray,
                    band: Tuple[float, float] = MID_BAND) -> Dict[str, Any]:
    """Brier/ECE restricted to the mid band, where optimism usually hides."""
    mask = (probabilities >= band[0]) & (probabilities <= band[1])
    if not mask.any():
        return {'rows': 0, 'brier': None, 'ece': None}
    return {'rows': int(mask.sum()),
            'brier': round(calibration_metrics.brier_score(labels[mask], probabilities[mask]), 5),
            'ece': round(calibration_metrics.expected_calibration_error(labels[mask], probabilities[mask]), 5)}


def ablate(dated_path: str = DATED, model_dir: str = MODEL_DIR,
           station_states: str = STATION_STATES) -> Dict[str, Any]:
    """Compare the locked global sigmoid against the hierarchical calibrator."""
    calibrator = build(dated_path, model_dir, station_states)
    frame = pd.read_csv(dated_path, parse_dates=['Date'])
    frame['state'] = frame['Station'].map(station_state_map(station_states))
    _train, validation, test = temporal_slices(frame)
    scoring, locked = load_base_scores(model_dir)

    def evaluate(part: pd.DataFrame) -> Dict[str, Any]:
        part = part.dropna(subset=['state'])
        raw = scoring(part)
        before = locked(part)
        after = calibrator.apply_frame(part.assign(raw=raw))
        labels = part['Target'].astype(int).to_numpy()
        result = {'rows': int(len(part)), 'positives': int(labels.sum()),
                  'before': _scores(labels, before), 'after': _scores(labels, after),
                  'mid_band_before': mid_band_scores(labels, before),
                  'mid_band_after': mid_band_scores(labels, after)}
        from sklearn.metrics import average_precision_score, roc_auc_score
        if len(set(labels.tolist())) > 1:
            result['roc_auc_before'] = round(float(roc_auc_score(labels, before)), 4)
            result['roc_auc_after'] = round(float(roc_auc_score(labels, after)), 4)
            result['pr_auc_before'] = round(float(average_precision_score(labels, before)), 4)
            result['pr_auc_after'] = round(float(average_precision_score(labels, after)), 4)
        return result

    holdout = evaluate(test)
    # Per-state holdout table, only for states that got a local curve.
    per_state = {}
    for state, curve in calibrator.per_state.items():
        rows = test[test['state'] == state]
        if len(rows) < MIN_ASSESS_ROWS:
            continue
        raw = scoring(rows)
        labels = rows['Target'].astype(int).to_numpy()
        per_state[state] = {
            'method': calibrator.report['states'][state]['method_selected'],
            'holdout_rows': int(len(rows)),
            'holdout_positives': int(labels.sum()),
            'brier_before': _scores(labels, locked(rows))['brier'],
            'brier_after': _scores(labels, apply_curve(curve, raw))['brier'],
            'ece_before': _scores(labels, locked(rows))['ece'],
            'ece_after': _scores(labels, apply_curve(curve, raw))['ece'],
        }
    improved = sum(1 for row in per_state.values()
                   if row['brier_after'] < row['brier_before'])
    degraded = sum(1 for row in per_state.values()
                   if row['brier_after'] > row['brier_before'])

    # Real-flood benchmarks are read-only: the calibrators were fitted on the validation
    # window long before this runs, and decision thresholds are never re-tuned here.
    real_floods = real_flood_benchmarks(calibrator, model_dir)

    reasons: List[str] = []
    promote = True
    if not (holdout['after']['brier'] < GATE_BRIER):
        promote = False
        reasons.append(f"holdout Brier {holdout['after']['brier']} not below the gate {GATE_BRIER}")
    if not (holdout['after']['ece'] < GATE_ECE):
        promote = False
        reasons.append(f"holdout ECE {holdout['after']['ece']} not below the gate {GATE_ECE}")
    if degraded > improved:
        promote = False
        reasons.append(f'{degraded} states degraded against {improved} improved on holdout')
    # Ranking guard: a per-state map is monotone inside its state but not across states, so
    # pooling can lose ranking. The app and the atlas still rank states against each other.
    if holdout.get('roc_auc_before') and holdout['roc_auc_after'] < holdout['roc_auc_before'] - 0.005:
        promote = False
        reasons.append(f"pooled holdout ROC AUC fell from {holdout['roc_auc_before']:.4f} to "
                       f"{holdout['roc_auc_after']:.4f} (per-state maps are not monotone across states)")
    gfd = real_floods.get('gfd_2018') or {}
    if gfd.get('roc_auc_after') and (gfd['roc_auc_after'] < GFD_GATE_AUC
                                     or gfd['pr_auc_after'] < GFD_GATE_PR):
        promote = False
        reasons.append(f"2018 GFD reference broke: {gfd['roc_auc_after']} / {gfd['pr_auc_after']}")
    canonical = real_floods.get('canonical_2019_plus') or {}
    if canonical.get('roc_auc_after') and canonical['roc_auc_after'] < canonical['roc_auc_before'] - 0.005:
        promote = False
        reasons.append('canonical 2019+ ROC AUC degraded on real floods')

    report = {
        'holdout': holdout,
        'real_floods': real_floods,
        'per_state_holdout': per_state,
        'states_improved': improved,
        'states_degraded': degraded,
        'gate': {'brier': GATE_BRIER, 'ece': GATE_ECE},
        'promoted': promote,
        'reasons': reasons,
        'calibrator_report': calibrator.report,
    }
    os.makedirs(os.path.dirname(ABLATION), exist_ok=True)
    with open(ABLATION, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(report, handle, indent=2)
    return report


def real_flood_benchmarks(calibrator: RegionalCalibrator, model_dir: str = MODEL_DIR) -> Dict[str, Any]:
    """2018 GFD and canonical 2019+ scores for both calibrations (read-only).

    Nothing here is fitted: the calibrators were built on the validation window, and the
    decision thresholds are read from decision_policy.json.
    """
    import evaluate_on_real_floods as evaluation
    from sklearn.metrics import average_precision_score, roc_auc_score

    scoring, locked = load_base_scores(model_dir)
    frame = pd.read_csv(DATED, parse_dates=['Date'])
    frame['state'] = frame['Station'].map(station_state_map())
    policy = evaluation.load_policy()
    out: Dict[str, Any] = {}

    fixture = pd.read_csv(evaluation.LABELLED, parse_dates=['Date'])
    fixture = fixture[(fixture['Date'] >= '2018-01-01') & (fixture['Date'] <= '2018-12-31')]
    rows = fixture.merge(frame[['Station', 'Date', 'state']], on=['Station', 'Date'], how='left')
    if len(rows) and rows['Target'].nunique() > 1:
        raw = scoring(rows)
        before, after = locked(rows), calibrator.apply_frame(rows.assign(raw=raw))
        labels = rows['Target'].astype(int).to_numpy()
        out['gfd_2018'] = {
            'rows': int(len(rows)), 'positives': int(labels.sum()),
            'roc_auc_before': round(float(roc_auc_score(labels, before)), 4),
            'roc_auc_after': round(float(roc_auc_score(labels, after)), 4),
            'pr_auc_before': round(float(average_precision_score(labels, before)), 4),
            'pr_auc_after': round(float(average_precision_score(labels, after)), 4),
            'brier_before': _scores(labels, before)['brier'],
            'brier_after': _scores(labels, after)['brier'],
            'ece_before': _scores(labels, before)['ece'],
            'ece_after': _scores(labels, after)['ece'],
        }

    state_stations = evaluation.load_state_stations()
    raw_all = scoring(frame)
    before_all = locked(frame)
    after_all = calibrator.apply_frame(frame.assign(raw=raw_all))
    for label, (start, end) in (('canonical_2019_plus', ('2019-01-01', '2024-12-31')),
                                ('canonical_holdout', ('2022-07-25', '2024-12-31'))):
        events, _imprecise = evaluation.load_canonical_events(evaluation.CANONICAL, start, end, True)
        before_frame = pd.DataFrame({'Station': frame['Station'], 'Date': frame['Date'],
                                     'probability': before_all})
        after_frame = pd.DataFrame({'Station': frame['Station'], 'Date': frame['Date'],
                                    'probability': after_all})
        matched_before, _ = evaluation.match_events_to_station_days(events, before_frame, state_stations)
        matched_after, _ = evaluation.match_events_to_station_days(events, after_frame, state_stations)
        metrics_before = evaluation.evaluate_matched(matched_before, before_frame, policy)
        metrics_after = evaluation.evaluate_matched(matched_after, after_frame, policy)
        if not metrics_before or not metrics_after:
            continue
        out[label] = {
            'events': metrics_before['events'],
            'roc_auc_before': metrics_before['roc_auc'], 'roc_auc_after': metrics_after['roc_auc'],
            'pr_auc_before': metrics_before['pr_auc'], 'pr_auc_after': metrics_after['pr_auc'],
            'brier_before': metrics_before['at_global_cutoff']['brier'],
            'brier_after': metrics_after['at_global_cutoff']['brier'],
            'ece_before': metrics_before['at_global_cutoff']['ece'],
            'ece_after': metrics_after['at_global_cutoff']['ece'],
            'f2_before': metrics_before['at_global_cutoff']['f2'],
            'f2_after': metrics_after['at_global_cutoff']['f2'],
            'event_recall_before': metrics_before['event_recall'],
            'event_recall_after': metrics_after['event_recall'],
        }
    return out


def print_ablation(report: Dict[str, Any]) -> None:
    holdout = report['holdout']
    print('=' * 92)
    print('HOLDOUT (75-100% of the timeline) - locked global sigmoid vs hierarchical per-state')
    print('=' * 92)
    print(f"rows {holdout['rows']:,} | positives {holdout['positives']:,}")
    print(f"  Brier  {holdout['before']['brier']:.5f} -> {holdout['after']['brier']:.5f}"
          f"   ECE {holdout['before']['ece']:.5f} -> {holdout['after']['ece']:.5f}")
    if 'roc_auc_before' in holdout:
        print(f"  AUC    {holdout['roc_auc_before']:.4f} -> {holdout['roc_auc_after']:.4f}"
              f"   PR  {holdout['pr_auc_before']:.4f} -> {holdout['pr_auc_after']:.4f}")
    mb = holdout['mid_band_before'], holdout['mid_band_after']
    print(f"  mid-band [0.10, 0.70] rows {mb[0]['rows']:,}: "
          f"Brier {mb[0]['brier']} -> {mb[1]['brier']} | ECE {mb[0]['ece']} -> {mb[1]['ece']}")
    print(f"\n  states improved {report['states_improved']} | degraded {report['states_degraded']}")
    if report['per_state_holdout']:
        print('  state                method     rows   pos  brier before -> after   ece before -> after')
        for state, row in sorted(report['per_state_holdout'].items()):
            print('  %-20s %-10s %5d %5d   %.5f -> %.5f   %.5f -> %.5f' % (
                state, row['method'], row['holdout_rows'], row['holdout_positives'],
                row['brier_before'], row['brier_after'], row['ece_before'], row['ece_after']))
    real = report.get('real_floods') or {}
    gfd = real.get('gfd_2018')
    if gfd:
        print(f"\n2018 GFD reference: AUC {gfd['roc_auc_before']:.3f} -> {gfd['roc_auc_after']:.3f} | "
              f"PR {gfd['pr_auc_before']:.3f} -> {gfd['pr_auc_after']:.3f} | "
              f"Brier {gfd['brier_before']:.5f} -> {gfd['brier_after']:.5f} | "
              f"ECE {gfd['ece_before']:.5f} -> {gfd['ece_after']:.5f}")
    for label in ('canonical_2019_plus', 'canonical_holdout'):
        entry = real.get(label)
        if not entry:
            continue
        print(f"{label}: AUC {entry['roc_auc_before']:.3f} -> {entry['roc_auc_after']:.3f} | "
              f"PR {entry['pr_auc_before']:.3f} -> {entry['pr_auc_after']:.3f} | "
              f"Brier {entry['brier_before']:.5f} -> {entry['brier_after']:.5f} | "
              f"ECE {entry['ece_before']:.5f} -> {entry['ece_after']:.5f} | "
              f"F2 {entry['f2_before']:.3f} -> {entry['f2_after']:.3f} | "
              f"event recall {entry['event_recall_before']:.3f} -> {entry['event_recall_after']:.3f}")
    print('\npromotion: ' + ('PROMOTE' if report['promoted'] else 'DO NOT PROMOTE'))
    for reason in report['reasons']:
        print(f'  - {reason}')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dated', default=DATED)
    parser.add_argument('--model-dir', default=MODEL_DIR)
    parser.add_argument('--ablate', action='store_true')
    args = parser.parse_args(argv)

    calibrator = build(args.dated, args.model_dir)
    calibrator.save()
    report = calibrator.report
    tiers: Dict[str, int] = {}
    for entry in report['states'].values():
        tiers[entry['method_selected']] = tiers.get(entry['method_selected'], 0) + 1
    print(f'wrote {ARTIFACT} and {REPORT}')
    print('tiers: ' + ', '.join(f'{key}={value}' for key, value in sorted(tiers.items())))
    print('validation overall: ' + ', '.join(
        f'{key}={value["brier"]}/{value["ece"]}'
        for key, value in report['validation_overall'].items()) + ' (brier/ece)')
    if args.ablate:
        print()
        verdict = ablate(args.dated, args.model_dir)
        print_ablation(verdict)
        # The serving path activates only when the gate passes; record the verdict in the
        # artifact so a stale "promoted" flag can never survive a re-run.
        calibrator.report['promoted'] = bool(verdict['promoted'])
        calibrator.report['promotion_reasons'] = verdict['reasons']
        calibrator.save()
    else:
        calibrator.report.setdefault('promoted', False)
        calibrator.save()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
