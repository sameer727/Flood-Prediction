"""Calibration and detection metrics shared by every evaluation path.

Probabilities are only useful if they mean something, so every report carries:

- Brier score        mean squared error of the probability (lower is better)
- ECE                expected calibration error over fixed bins (lower is better)
- reliability table  per-bin predicted vs observed rate, for the dashboard
- F2                 recall-weighted score (a missed flood costs more than noise)
- missed-flood rate  share of real flood days the policy did not alert on
"""
import numpy as np


def brier_score(labels, probabilities):
    """Mean squared error between the probability and the outcome."""
    y = np.asarray(labels, dtype=float)
    p = np.asarray(probabilities, dtype=float)
    if len(y) == 0:
        return float('nan')
    return float(np.mean((p - y) ** 2))


def reliability_table(labels, probabilities, bins=10):
    """Per-bin predicted mean against observed rate, plus bin counts."""
    y = np.asarray(labels, dtype=float)
    p = np.asarray(probabilities, dtype=float)
    edges = np.linspace(0.0, 1.0, bins + 1)
    rows = []
    for index in range(bins):
        low, high = edges[index], edges[index + 1]
        # the last bin is closed on the right so p == 1.0 is counted
        inside = (p >= low) & ((p < high) if index < bins - 1 else (p <= high))
        count = int(inside.sum())
        if count == 0:
            rows.append({'low': round(low, 2), 'high': round(high, 2),
                         'count': 0, 'predicted': None, 'observed': None})
            continue
        rows.append({'low': round(low, 2), 'high': round(high, 2), 'count': count,
                     'predicted': round(float(p[inside].mean()), 4),
                     'observed': round(float(y[inside].mean()), 4)})
    return rows


def expected_calibration_error(labels, probabilities, bins=10):
    """Count-weighted mean gap between the predicted and observed rate."""
    table = reliability_table(labels, probabilities, bins=bins)
    total = sum(row['count'] for row in table)
    if total == 0:
        return float('nan')
    gap = 0.0
    for row in table:
        if row['count'] == 0:
            continue
        gap += row['count'] / total * abs(row['predicted'] - row['observed'])
    return float(gap)


def f2_score(labels, predictions):
    """Recall-weighted F2 (beta=2); undefined cases return 0.0."""
    y = np.asarray(labels, dtype=int)
    selected = np.asarray(predictions, dtype=bool)
    tp = int((selected & (y == 1)).sum())
    fp = int((selected & (y == 0)).sum())
    fn = int(((~selected) & (y == 1)).sum())
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    if precision + recall == 0:
        return 0.0
    return float(5 * precision * recall / (4 * precision + recall))


def missed_flood_rate(labels, predictions):
    """Share of real flood days that were not alerted on."""
    y = np.asarray(labels, dtype=int)
    selected = np.asarray(predictions, dtype=bool)
    positives = int((y == 1).sum())
    if positives == 0:
        return float('nan')
    missed = int(((~selected) & (y == 1)).sum())
    return float(missed / positives)


def summarise(labels, probabilities, cutoff):
    """One row of every metric at a given cutoff."""
    p = np.asarray(probabilities, dtype=float)
    selected = p >= cutoff
    return {
        'cutoff': round(float(cutoff), 3),
        'brier': round(brier_score(labels, p), 4),
        'ece': round(expected_calibration_error(labels, p), 4),
        'f2': round(f2_score(labels, selected), 4),
        'missed_flood_rate': round(missed_flood_rate(labels, selected), 4),
    }
