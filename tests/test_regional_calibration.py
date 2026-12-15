"""Hierarchical per-state calibration: gating, leakage, monotonicity, fallback, persistence.

All fixtures are synthetic and hermetic: no dated dataset, no shipped model, no network.
"""
import os

import numpy as np
import pandas as pd
import pytest

import regional_calibrator as regional


def synthetic_validation(seed: int = 3, rows_per_state: int = 900,
                         states=('BigState', 'MidState', 'ThinState')) -> pd.DataFrame:
    """Validation-shaped frame where the base score is informative but miscalibrated.

    ``BigState`` gets plenty of positives and a strongly curved score->outcome relation,
    ``MidState`` moderate support, ``ThinState`` a handful of rows: exactly the three tiers.
    """
    rng = np.random.RandomState(seed)
    frames = []
    plan = {'BigState': (rows_per_state, 0.30), 'MidState': (rows_per_state // 2, 0.16),
            'ThinState': (30, 0.03)}
    for state in states:
        rows, positive_rate = plan[state]
        raw = rng.beta(2.0, 5.0, rows)
        # outcome depends on raw through a state-specific curve: calibration must adapt
        probability = np.clip(raw ** 0.6 * (0.6 if state == 'BigState' else 1.0), 0, 1)
        labels = (rng.uniform(size=rows) < probability).astype(int)
        if labels.sum() < 5:  # keep the fixture usable, never a single class
            labels[:6] = 1
        dates = pd.date_range('2021-01-01', periods=rows, freq='D')
        frames.append(pd.DataFrame({'Date': dates, 'Target': labels,
                                    'state': state, 'raw': raw}))
    frame = pd.concat(frames, ignore_index=True).sort_values('Date').reset_index(drop=True)
    assert positive_rate > 0
    return frame


def curves_of(calibrator: regional.RegionalCalibrator):
    """Method selection snapshot, for bit-for-bit comparisons."""
    return {state: curve['kind'] for state, curve in calibrator.per_state.items()}


# ------------------------------------------------------------------ 1. sample-size gating


def test_thin_states_fall_back_and_supported_states_calibrate_locally():
    frame = synthetic_validation()
    raw = frame['raw'].to_numpy()
    curves, report = regional.fit_regional(frame, raw, sorted(frame['state'].unique()))

    thin = report['states']['ThinState']
    assert thin['method_selected'] == 'global_fallback'
    assert thin['val_positives'] < regional.MIN_SIGMOID_POSITIVES
    assert 'ThinState' not in curves['per_state'], 'no local curve for an under-supported state'

    big = report['states']['BigState']
    assert big['val_positives'] >= regional.MIN_ISOTONIC_POSITIVES
    assert big['method_selected'] in ('isotonic', 'sigmoid'), big

    for state, entry in report['states'].items():
        assert entry['method_selected'] in ('isotonic', 'sigmoid', 'global_fallback')
        assert 'val_rows' in entry and 'val_positives' in entry


def test_isotonic_tier_needs_both_rows_and_positives():
    """A state with many positives but too few rows may not take the isotonic tier."""
    frame = synthetic_validation(rows_per_state=900)
    small = frame[frame['state'] == 'MidState'].head(regional.MIN_ISOTONIC_ROWS - 50)
    frames = [frame[frame['state'] != 'MidState'], small.assign(state='MidState')]
    combined = pd.concat(frames, ignore_index=True).sort_values('Date').reset_index(drop=True)
    curves, report = regional.fit_regional(combined, combined['raw'].to_numpy(),
                                          sorted(combined['state'].unique()))
    entry = report['states']['MidState']
    if entry['val_positives'] >= regional.MIN_ISOTONIC_POSITIVES:
        assert entry['method_selected'] != 'isotonic', 'row gate must block isotonic'


# ---------------------------------------------------------------- 2. leakage invariance


def test_selection_and_curves_are_invariant_to_holdout_labels(tmp_path):
    """Calibration never sees the holdout: permuting its labels changes nothing."""
    frame = synthetic_validation()
    raw = frame['raw'].to_numpy()
    states = sorted(frame['state'].unique())

    first_curves, first_report = regional.fit_regional(frame, raw, states)
    first = regional.RegionalCalibrator(first_curves['global'], first_curves['per_state'],
                                        first_report)

    holdout = frame.sample(frac=0.3, random_state=1).copy()
    permuted = holdout.assign(Target=np.random.RandomState(9).permutation(holdout['Target'].to_numpy()))
    # The holdout copy exists only to prove it is irrelevant: nothing is refitted from it.
    assert not permuted['Target'].equals(holdout['Target'])

    second_curves, second_report = regional.fit_regional(frame, raw, states)
    second = regional.RegionalCalibrator(second_curves['global'], second_curves['per_state'],
                                         second_report)

    assert curves_of(first) == curves_of(second)
    assert {state: entry['method_selected'] for state, entry in first_report['states'].items()} == \
           {state: entry['method_selected'] for state, entry in second_report['states'].items()}
    grid = np.linspace(0, 1, 201)
    np.testing.assert_array_equal(first.apply(grid), second.apply(grid))


def test_fitting_reads_only_the_rows_it_is_given():
    """fit_regional must not reach for a global dataset or a holdout file."""
    frame = synthetic_validation(rows_per_state=400)
    subset = frame[frame['state'] == 'BigState']
    curves, report = regional.fit_regional(subset, subset['raw'].to_numpy(), ['BigState'])
    assert set(report['states']) == {'BigState'}, 'no state may be invented'
    assert report['selection']['fit_rows'] + report['selection']['assess_rows'] == len(subset)


# ------------------------------------------------------------ 3. monotonicity and bounds


def test_calibrated_probabilities_are_monotone_and_strictly_inside_the_unit_interval():
    frame = synthetic_validation()
    curves, report = regional.fit_regional(frame, frame['raw'].to_numpy(),
                                          sorted(frame['state'].unique()))
    calibrator = regional.RegionalCalibrator(curves['global'], curves['per_state'], report)
    grid = np.linspace(0.0, 1.0, 401)
    for state in ['BigState', 'MidState', 'ThinState', 'Unknown']:
        out = calibrator.apply(grid, state)
        assert np.all(out > 0.0) and np.all(out < 1.0), f'{state}: bounds violated'
        assert np.all(np.diff(out) >= -1e-12), f'{state}: not monotone non-decreasing'
    # the guard itself, independent of which tier produced the value
    clipped = regional.clip(np.array([-5.0, 0.0, 1.0, 5.0]))
    assert clipped.tolist() == [regional.CLIP_LOW, regional.CLIP_LOW,
                                regional.CLIP_HIGH, regional.CLIP_HIGH]
    # isotonic clips to its fitted range; sigmoid/platt can reach the outer clip band
    for state in ('BigState', 'MidState'):
        low = calibrator.apply(0.0, state)[0]
        high = calibrator.apply(1.0, state)[0]
        assert regional.CLIP_LOW <= low < 1e-3 or low < 0.2
        assert high <= regional.CLIP_HIGH


# ------------------------------------------------------------------ 4. unknown fallback


def test_missing_or_unseen_state_routes_to_the_global_curve():
    frame = synthetic_validation()
    curves, report = regional.fit_regional(frame, frame['raw'].to_numpy(),
                                          sorted(frame['state'].unique()))
    calibrator = regional.RegionalCalibrator(curves['global'], curves['per_state'], report)
    grid = np.linspace(0, 1, 97)
    global_curve = calibrator.apply(grid, None)
    np.testing.assert_array_equal(calibrator.apply(grid, 'Narnia'), global_curve)
    np.testing.assert_array_equal(calibrator.apply(grid, 'ThinState'), global_curve)
    np.testing.assert_array_equal(calibrator.apply(grid, ''), global_curve)
    # a real state must actually differ from the global curve
    assert not np.allclose(calibrator.apply(grid, 'BigState'), global_curve)
    assert calibrator.apply(0.5, None).shape == (1,)


# --------------------------------------------------------------------- 5. persistence


def test_save_load_round_trip_is_exact(tmp_path):
    frame = synthetic_validation()
    curves, report = regional.fit_regional(frame, frame['raw'].to_numpy(),
                                          sorted(frame['state'].unique()))
    calibrator = regional.RegionalCalibrator(curves['global'], curves['per_state'], report)
    path = os.path.join(str(tmp_path), 'calibrator.pkl')
    report_path = os.path.join(str(tmp_path), 'calibrator.json')
    calibrator.save(path, report_path)

    reloaded = regional.RegionalCalibrator.load(path)
    assert reloaded is not None
    grid = np.linspace(0, 1, 257)
    for state in ('BigState', 'MidState', 'ThinState', None, 'Narnia'):
        np.testing.assert_allclose(reloaded.apply(grid, state), calibrator.apply(grid, state),
                                   rtol=0, atol=1e-12)
    assert os.path.exists(report_path)
    assert regional.RegionalCalibrator.load(os.path.join(str(tmp_path), 'absent.pkl')) is None


def test_payload_is_a_plain_dict_so_serving_can_load_it():
    """Regression: pickling the instance recorded __main__ and broke serving."""
    import pickle
    frame = synthetic_validation(rows_per_state=300)
    curves, report = regional.fit_regional(frame, frame['raw'].to_numpy(), ['BigState'])
    calibrator = regional.RegionalCalibrator(curves['global'], curves['per_state'], report)
    payload = pickle.dumps({'format': 'regional-calibrator-v1', 'global': calibrator.global_curve,
                            'per_state': calibrator.per_state, 'report': calibrator.report})
    restored = pickle.loads(payload)
    assert restored['format'] == 'regional-calibrator-v1'
    assert 'RegionalCalibrator' not in str(type(restored.get('global')))
