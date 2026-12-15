"""Score any model folder against real observed floods (Dartmouth/GFD catalog).

The discharge-percentile label is only a proxy, so model selection must be judged
on events people actually reported. This script joins the GFD event windows
(began-ended, centroid within 150 km of a gauge) to the collected station-day data
and reports, on a strictly out-of-time window (2018):

    ROC AUC, PR AUC, and the precision/recall trade-off per cutoff.

It also scores the canonical 2019+ real-flood corpus built by
``ingest_flood_reports.py`` in three windows (2019+, strictly held out
2022-07-25 -> 2024-12-31, and the 2018 GFD baseline), using the SHIPPED leak-free
model and the validation-fitted thresholds in ``decision_policy.json``. Nothing is
re-fitted here: thresholds are read, never tuned, so the real-flood numbers stay
comparable across model changes.

Usage:
    python evaluate_on_real_floods.py                 # scores models/, all windows
    python evaluate_on_real_floods.py --model-dir candidate_models
    python evaluate_on_real_floods.py --skip-canonical   # 2018 GFD table only
"""
import argparse
import json
import math
import os

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score, average_precision_score

import calibration_metrics

ROOT = os.path.dirname(os.path.abspath(__file__))
LABELLED = os.path.join(ROOT, 'data', 'dated', 'flood_real_labels.csv')
GFD = os.path.join(ROOT, 'data', 'global', 'gfd_events.csv')
CURATED = os.path.join(ROOT, 'data', 'global', 'flood_events_curated.csv')
#: Curated-inclusive labels get their own file so the GFD-only 2018 baseline fixture
#: can never be overwritten by an --include-curated rebuild (it once was, silently).
LABELLED_CURATED = os.path.join(ROOT, 'data', 'dated', 'flood_real_labels_curated.csv')
CANONICAL = os.path.join(ROOT, 'data', 'processed', 'flood_events_canonical.csv')
STATE_PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')
DECISION_POLICY = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
DATED = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
FEATURES = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
            'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']

#: Windows reported for the canonical corpus. The holdout start is the first day
#: after the training/validation timeline, so nothing was fitted on it.
CANONICAL_WINDOWS = {
    '2019+ matched real floods': ('2019-01-01', '2024-12-31'),
    '2022-07-25 -> 2024-12-31 (strict holdout)': ('2022-07-25', '2024-12-31'),
}
DEFAULT_LEAD_DAYS = 1
#: A state-level event may only be attributed to its reference gauge when that gauge
#: is reasonably close. Some references in state_profiles.json are far apart (Karnataka
#: -> Panaji 203 km, Sikkim -> Bhagalpur 296 km, both across a state border), so beyond
#: this limit the event is reported as unmatched instead of scoring the wrong river.
MAX_REFERENCE_DISTANCE_KM = 200.0


def load_curated_events():
    """Hand-curated flood events reported after the GFD catalog ends in 2018.

    These are compiled from public reporting and are PROVISIONAL: verify the dates
    against your own source before treating a score built on them as final. They
    exist so the labelled window can extend past the GFD 2018 cutoff, which is the
    main thing blocking alert-precision work.
    """
    if not os.path.exists(CURATED):
        return pd.DataFrame(columns=['began', 'ended', 'centroid_y', 'centroid_x'])
    curated = pd.read_csv(CURATED)
    return pd.DataFrame({
        'began': pd.to_datetime(curated['began'], errors='coerce'),
        'ended': pd.to_datetime(curated['ended'], errors='coerce'),
        'centroid_y': curated['latitude'].astype(float),
        'centroid_x': curated['longitude'].astype(float),
    }).dropna()


def rebuild_labels(frame, stations, radius_km=150.0, include_curated=False):
    """Attach real-event labels: 1 inside a reported event, 0 clear days, -1 ambiguous."""
    import build_dated_dataset as collector
    gfd = pd.read_csv(GFD)
    began = pd.to_datetime(gfd['dfo_began'], format='%m/%d/%y', errors='coerce')
    ended = pd.to_datetime(gfd['dfo_ended'], format='%m/%d/%y', errors='coerce')
    gfd = gfd.assign(began=began, ended=ended).dropna(subset=['began', 'ended'])
    belt = 'India|Bangladesh|Nepal|Pakistan|Myanmar|Thailand|Sri Lanka'
    events = gfd[gfd['dfo_country'].str.contains(belt, case=False, na=False)]
    events = events[(events.began >= '2015-01-01') & (events.began <= '2019-06-30')]
    events = events.rename(columns={'dfo_centroid_y': 'centroid_y', 'dfo_centroid_x': 'centroid_x'})
    events = events[['began', 'ended', 'centroid_y', 'centroid_x']]
    if include_curated:
        events = pd.concat([events, load_curated_events()], ignore_index=True)
        events = events.sort_values('began').reset_index(drop=True)

    coords = {name: (lat, lon) for name, lat, lon, _ in collector.STATIONS}
    labelled = []
    for name, group in frame.groupby('Station'):
        if name not in coords:
            continue
        lat, lon = coords[name]
        gaps = events.apply(lambda r: distance_km(lat, lon, r.centroid_y, r.centroid_x),
                            axis=1)
        near = events[gaps <= radius_km]
        q80 = group['Water Flow'].quantile(0.80)
        labels = pd.Series(-1, index=group.index)
        begins = near.began.values.astype('datetime64[D]')
        ended = near.ended.values.astype('datetime64[D]')
        for index, day in group['Date'].items():
            day_d = np.datetime64(pd.Timestamp(day), 'D')
            inside = bool(((day_d >= begins) & (day_d <= ended)).any())
            gap_days = int(np.min(np.abs((begins - day_d).astype(int)))) if len(begins) else 9999
            if inside:
                labels.loc[index] = 1
            elif (group.loc[index, 'Water Flow'] < q80) and gap_days > 30:
                labels.loc[index] = 0
        labelled.append(group.assign(Target=labels))
    out = pd.concat(labelled)
    return out[out.Target >= 0].copy()


def distance_km(lat_a, lon_a, lat_b, lon_b):
    phi_a, phi_b = math.radians(lat_a), math.radians(lat_b)
    dphi = math.radians(lat_b - lat_a)
    dlam = math.radians(lon_b - lon_a)
    half_phi = math.sin(dphi / 2.0)
    half_lambda = math.sin(dlam / 2.0)
    h = half_phi * half_phi + math.cos(phi_a) * math.cos(phi_b) * half_lambda * half_lambda
    return 2.0 * 6371.0 * math.asin(math.sqrt(h))


# ------------------------------------------------------- canonical 2019+ evaluation


def load_state_stations(path=STATE_PROFILES):
    """state -> {station, distance_km} from the state profiles file."""
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    references = payload.get('references') or {}
    return {state: {'station': values['station'],
                    'distance_km': float(values.get('distance_km') or 0.0),
                    'supported': values.get('supported', True)}
            for state, values in references.items()
            if isinstance(values, dict) and values.get('station')}


def load_policy(path=DECISION_POLICY):
    """Shipped thresholds. Read-only here: this function must never write."""
    if not os.path.exists(path):
        return {'overall': {}, 'states': {}}
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    return {'overall': payload.get('overall') or {},
            'states': payload.get('states') or {}}


def load_canonical_events(path=CANONICAL, start='2019-01-01', end='2024-12-31',
                          exact_only=True):
    """Canonical events inside a window, with the excluded counts that explain gaps.

    ``date_precision != 'exact'`` events are returned separately: they are real
    floods, but a month-only date cannot be scored as a daily label.
    """
    if not os.path.exists(path):
        return pd.DataFrame(), pd.DataFrame()
    events = pd.read_csv(path, dtype=str).fillna('')
    events['start_date'] = pd.to_datetime(events['start_date'], errors='coerce')
    events['end_date'] = pd.to_datetime(events['end_date'], errors='coerce')
    inside = events[(events.start_date >= start) & (events.start_date <= end)]
    if exact_only:
        exact = inside[inside['date_precision'] == 'exact']
        imprecise = inside[inside['date_precision'] != 'exact']
    else:
        exact, imprecise = inside, inside.iloc[0:0]
    return exact.sort_values('start_date').reset_index(drop=True), imprecise


def probabilities_for_stations(model_dir, stations, dated_path=DATED):
    """Model probability for every station-day of the requested gauges."""
    frame = pd.read_csv(dated_path, parse_dates=['Date'],
                        usecols=['Date', 'Station'] + FEATURES)
    frame = frame[frame['Station'].isin(set(stations))]
    model = joblib.load(os.path.join(model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(model_dir, 'scaler.save'))
    columns = list(getattr(model, 'feature_names_in_', FEATURES))
    frame['probability'] = model.predict_proba(scaler.transform(frame[columns]))[:, 1]
    return frame


def match_events_to_station_days(events, frame, state_stations,
                                 max_reference_km=MAX_REFERENCE_DISTANCE_KM):
    """Resolve each event to a gauge and the station-days it covers.

    Station-level events use their own ``station_id``; state-level events fall back
    to the state's reference gauge from the profiles file. An event with neither is
    reported as unmatched rather than silently dropped.
    """
    available = set(frame['Station'].unique())
    matched, unmatched = [], []
    for _, event in events.iterrows():
        station = (event.get('station_id') or '').strip()
        source = 'station_id'
        if not station or station not in available:
            fallback = state_stations.get(event['state']) or {}
            fallback_station = fallback.get('station')
            fallback_distance = float(fallback.get('distance_km') or 0.0)
            if fallback_station and fallback_station in available:
                # derive_state_profiles.py guarantees a supported reference sits inside
                # the state; the distance guard only backstops reference files written
                # before that rule existed.
                if fallback.get('supported') is not True and fallback_distance > max_reference_km:
                    unmatched.append({
                        'event_id': event['event_id'], 'state': event['state'],
                        'reason': f'state reference gauge {fallback_station} is '
                                  f'{fallback_distance:.0f} km away (> {max_reference_km:.0f} km) '
                                  '- refusing to attribute across a state border'})
                    continue
                station, source = fallback_station, 'state_reference'
            else:
                unmatched.append({'event_id': event['event_id'], 'state': event['state'],
                                  'reason': 'no active station for this state/date window'})
                continue
        days = frame[(frame['Station'] == station)
                     & (frame['Date'] >= event['start_date'])
                     & (frame['Date'] <= event['end_date'])]
        if days.empty:
            unmatched.append({'event_id': event['event_id'], 'state': event['state'],
                              'reason': f'no station-days for {station} in window'})
            continue
        matched.append({'event': event, 'station': station, 'station_source': source,
                        'days': days})
    return matched, unmatched


def evaluate_matched(matched, frame, policy, lead_days=DEFAULT_LEAD_DAYS):
    """Station-day metrics at the shipped cutoffs plus event-level recall.

    Cutoffs come from ``decision_policy.json`` (global and per state where the policy
    supports one). A per-state cutoff is only used when it exists; otherwise the
    global cutoff applies, so a thin state never gets a policy fitted here.
    """
    if not matched:
        return None
    global_cutoff = float((policy.get('overall') or {}).get('cost_cutoff') or 0.12)
    state_cutoffs = {state: float(entry['cost_cutoff'])
                     for state, entry in (policy.get('states') or {}).items()
                     if entry.get('cost_cutoff')}

    positives, per_state, events_caught, missed_events = [], {}, 0, []
    for item in matched:
        event, days = item['event'], item['days']
        state = event['state']
        cutoff = state_cutoffs.get(state, global_cutoff)
        alerts_exact = days[days['probability'] >= cutoff]
        lead_start = event['start_date'] - pd.Timedelta(days=lead_days)
        lead_days_rows = frame[(frame['Station'] == item['station'])
                               & (frame['Date'] >= lead_start)
                               & (frame['Date'] <= event['end_date'])]
        caught_with_lead = bool((lead_days_rows['probability'] >= cutoff).any())
        events_caught += int(caught_with_lead)
        if not caught_with_lead:
            missed_events.append({'event_id': event['event_id'], 'state': state,
                                  'start': event['start_date'].date().isoformat(),
                                  'station': item['station'],
                                  'peak_probability': round(float(days['probability'].max()), 3)})
        entry = per_state.setdefault(state, {'events': 0, 'caught': 0, 'flood_days': 0,
                                            'alerted_days': 0, 'probability_sum': 0.0})
        entry['events'] += 1
        entry['caught'] += int(caught_with_lead)
        entry['flood_days'] += len(days)
        entry['alerted_days'] += len(alerts_exact)
        entry['probability_sum'] += float(days['probability'].sum())
        positives.append(days)

    positive_rows = pd.concat(positives).drop_duplicates(subset=['Station', 'Date'])
    positive_index = set(zip(positive_rows['Station'], positive_rows['Date']))
    involved = positive_rows['Station'].unique()
    window_start = min(item['event']['start_date'] for item in matched) - pd.Timedelta(days=7)
    window_end = max(item['event']['end_date'] for item in matched) + pd.Timedelta(days=7)
    background = frame[(frame['Station'].isin(involved))
                       & (frame['Date'] >= window_start) & (frame['Date'] <= window_end)]
    background = background[[(station, date) not in positive_index
                             for station, date in zip(background['Station'], background['Date'])]]

    scored = pd.concat([
        positive_rows.assign(label=1),
        background.assign(label=0),
    ], ignore_index=True)
    labels = scored['label'].to_numpy()
    probabilities = scored['probability'].to_numpy()

    def row(cutoff):
        metrics = calibration_metrics.summarise(labels, probabilities, cutoff)
        selected = probabilities >= cutoff
        tp = int((selected & (labels == 1)).sum())
        fp = int((selected & (labels == 0)).sum())
        fn = int(((~selected) & (labels == 1)).sum())
        metrics.update({
            'precision': round(tp / (tp + fp), 3) if tp + fp else 0.0,
            'recall': round(tp / (tp + fn), 3) if tp + fn else 0.0,
            'alerts': tp + fp,
        })
        return metrics

    states_table = {}
    for state, entry in sorted(per_state.items()):
        states_table[state] = {
            'events': entry['events'],
            'events_caught': entry['caught'],
            'event_recall': round(entry['caught'] / entry['events'], 3),
            'flood_days': entry['flood_days'],
            'alerted_days': entry['alerted_days'],
            'mean_probability_on_flood_days': round(entry['probability_sum'] / entry['flood_days'], 3),
            'cutoff': round(state_cutoffs.get(state, global_cutoff), 3),
        }

    return {
        'roc_auc': round(float(roc_auc_score(labels, probabilities)), 3)
        if len(set(labels)) > 1 else float('nan'),
        'pr_auc': round(float(average_precision_score(labels, probabilities)), 3)
        if len(set(labels)) > 1 else float('nan'),
        'rows': int(len(scored)),
        'positive_rows': int(len(positive_rows)),
        'background_rows': int(len(background)),
        'events': len(matched),
        'events_caught': events_caught,
        'event_recall': round(events_caught / len(matched), 3),
        'event_recall_lead_0': round(sum(
            1 for item in matched
            if (item['days']['probability']
                >= state_cutoffs.get(item['event']['state'], global_cutoff)).any()) / len(matched), 3),
        'at_global_cutoff': row(global_cutoff),
        'global_cutoff': round(global_cutoff, 3),
        'per_state': states_table,
        'missed_events': missed_events[:25],
    }


def evaluate_canonical(model_dir=None, canonical_path=CANONICAL, dated_path=DATED,
                       policy_path=DECISION_POLICY, state_profiles=STATE_PROFILES,
                       exact_only=True, lead_days=DEFAULT_LEAD_DAYS, quiet=False):
    """Score the canonical 2019+ corpus in every configured window.

    Returns ``{'windows': {...}, 'diagnostics': {...}}``; nothing is written to disk,
    so the shipped policy file cannot be mutated by an evaluation run.
    """
    model_dir = model_dir or os.path.join(ROOT, 'models')
    policy = load_policy(policy_path)
    state_stations = load_state_stations(state_profiles)
    events_all, _ = load_canonical_events(canonical_path, exact_only=False)
    diagnostics = {
        'canonical_file': os.path.relpath(canonical_path, ROOT),
        'events_loaded': int(len(events_all)),
        'events_imprecise_excluded': int((events_all['date_precision'] != 'exact').sum())
        if len(events_all) else 0,
        'exact_only': exact_only,
        'lead_days': lead_days,
        'policy_fitted_on': 'validation window only (read from decision_policy.json)',
    }
    if not len(events_all):
        return {'windows': {}, 'diagnostics': diagnostics}

    stations_needed = {entry['station'] for entry in state_stations.values()}
    events_window, _ = load_canonical_events(canonical_path, exact_only=exact_only)
    for event in events_window.itertuples():
        station = (event.station_id or '').strip()
        if station:
            stations_needed.add(station)
    frame = probabilities_for_stations(model_dir, stations_needed, dated_path)

    windows = {}
    for name, (start, end) in CANONICAL_WINDOWS.items():
        events, imprecise = load_canonical_events(canonical_path, start, end, exact_only)
        matched, unmatched = match_events_to_station_days(events, frame, state_stations)
        result = evaluate_matched(matched, frame, policy, lead_days=lead_days)
        windows[name] = {
            'window': [start, end],
            'events_in_window': int(len(events)),
            'events_imprecise_excluded': int(len(imprecise)),
            'events_matched': len(matched),
            'events_unmatched': unmatched[:25],
            'unmatched_count': len(unmatched),
            'metrics': result,
        }
    diagnostics['stations_scored'] = int(frame['Station'].nunique())
    diagnostics['station_days_scored'] = int(len(frame))
    return {'windows': windows, 'diagnostics': diagnostics}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--model-dir', default=os.path.join(ROOT, 'models'))
    parser.add_argument('--labelled', default=LABELLED)
    parser.add_argument('--rebuild-labels', action='store_true',
                        help='Rebuild the real-flood fixture from the dated dataset, then exit.')
    parser.add_argument('--end-date', default=None,
                        help='Last day of the labelled window (default 2018-12-31 for GFD only, '
                             '2024-12-31 when curated events are included).')
    parser.add_argument('--include-curated', action='store_true',
                        help='Also use the hand-curated 2019+ events (provisional labels).')
    parser.add_argument('--skip-canonical', action='store_true',
                        help='Print only the 2018 GFD baseline table.')
    parser.add_argument('--canonical', default=CANONICAL,
                        help='Canonical corpus built by ingest_flood_reports.py.')
    parser.add_argument('--include-imprecise', action='store_true',
                        help='Score month_only / year_only events too (off by default).')
    parser.add_argument('--json-out', default=None,
                        help='Optionally write the canonical results as JSON.')
    args = parser.parse_args(argv)

    if args.rebuild_labels:
        dated = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
        frame = pd.read_csv(dated, parse_dates=['Date'])
        labelled = rebuild_labels(frame, None, include_curated=args.include_curated)
        if args.include_curated and args.labelled == LABELLED:
            args.labelled = LABELLED_CURATED
            print(f'curated-inclusive labels go to {os.path.basename(args.labelled)} '
                  '(the GFD-only baseline fixture stays untouched)')
        if args.end_date is None:
            args.end_date = '2024-12-31' if args.include_curated else '2018-12-31'
        labelled = labelled[labelled.Date <= args.end_date]
        labelled.to_csv(args.labelled, index=False)
        print('real-flood fixture rebuilt: %d rows | %d reported flood days | %s to %s' % (
            len(labelled), int(labelled.Target.sum()),
            labelled.Date.min().date(), labelled.Date.max().date()))
        return

    frame = pd.read_csv(args.labelled, parse_dates=['Date']).sort_values('Date')
    test = frame.iloc[int(len(frame) * .75):]
    X, y = test[FEATURES], test['Target'].astype(int)
    model = joblib.load(os.path.join(args.model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(args.model_dir, 'scaler.save'))
    prob = model.predict_proba(scaler.transform(X))[:, 1]

    print('real-flood evaluation (Dartmouth/GFD reported events)')
    print('window: %s to %s | rows %d | reported flood days %d' % (
        test.Date.min().date(), test.Date.max().date(), len(test), int(y.sum())))
    print('ROC AUC %.3f | PR AUC %.3f | Brier %.4f | ECE %.4f' % (
        roc_auc_score(y, prob), average_precision_score(y, prob),
        calibration_metrics.brier_score(y, prob),
        calibration_metrics.expected_calibration_error(y, prob)))
    print('cutoff  precision  recall  alerts  missed  F2     missed-flood-rate')
    for cutoff in (0.05, 0.08, 0.10, 0.12, 0.15, 0.20, 0.25, 0.30, 0.50):
        selected = prob >= cutoff
        tp = int((selected & (y == 1)).sum())
        fp = int((selected & (y == 0)).sum())
        fn = int(((~selected) & (y == 1)).sum())
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        print('  %.2f     %.3f     %.3f   %5d   %4d   %.3f   %.3f' % (
            cutoff, precision, recall, tp + fp, fn,
            calibration_metrics.f2_score(y, selected),
            calibration_metrics.missed_flood_rate(y, selected)))
    print('\nNotes: reports cover 2015-2018 only, so 2018 is the evaluation year. '
          'A flood REPORT is a harder target than a discharge percentile; treat these '
          'numbers as the honest yardstick for model changes.')

    if args.skip_canonical:
        return
    if not os.path.exists(args.canonical):
        print(f'\nNo canonical corpus at {args.canonical}. '
              'Run: python ingest_flood_reports.py --min-year 2019')
        return

    print('\n' + '=' * 78)
    print('2019+ CANONICAL REAL-FLOOD EVALUATION (thresholds read from decision_policy.json,')
    print('never re-fitted here; model = the shipped leak-free model)')
    print('=' * 78)
    results = evaluate_canonical(model_dir=args.model_dir, canonical_path=args.canonical,
                                 exact_only=not args.include_imprecise)
    diag = results['diagnostics']
    print(f"corpus: {diag['canonical_file']} | events loaded {diag['events_loaded']} | "
          f"imprecise excluded {diag['events_imprecise_excluded']} | "
          f"stations scored {diag.get('stations_scored', 0)}")
    for name, window in results['windows'].items():
        metrics = window['metrics']
        print(f"\n{name}  [{window['window'][0]} .. {window['window'][1]}]")
        print(f"  coverage: events in window {window['events_in_window']} | "
              f"matched {window['events_matched']} | "
              f"unmatched {window['unmatched_count']} | "
              f"imprecise excluded {window['events_imprecise_excluded']}")
        if not metrics:
            print('  no matched events - nothing to score')
            continue
        print(f"  rows {metrics['rows']} (flood station-days {metrics['positive_rows']}, "
              f"background {metrics['background_rows']})")
        row = metrics['at_global_cutoff']
        print(f"  ROC AUC {metrics['roc_auc']} | PR AUC {metrics['pr_auc']} | "
              f"F2 {row['f2']} | P {row['precision']} | R {row['recall']} | "
              f"missed-flood-rate {row['missed_flood_rate']}")
        print(f"  Brier {row['brier']} | ECE {row['ece']} | "
              f"event-level recall {metrics['event_recall']} "
              f"({metrics['events_caught']}/{metrics['events']}) | "
              f"recall @+-{diag['lead_days']}d lead {metrics['event_recall_lead_0']} exact-day")
        print(f"  global cutoff {metrics['global_cutoff']} | per-state table:")
        print('    state                 events caught  event_recall  flood_days  alerted  '
              'mean_p  cutoff')
        for state, entry in metrics['per_state'].items():
            print('    %-20s %6d %6d %13.3f %11d %8d %7.3f %7.3f' % (
                state, entry['events'], entry['events_caught'], entry['event_recall'],
                entry['flood_days'], entry['alerted_days'],
                entry['mean_probability_on_flood_days'], entry['cutoff']))
        if metrics['missed_events']:
            print(f"  missed events ({len(metrics['missed_events'])} shown):")
            for miss in metrics['missed_events']:
                print('    - %s %s %s station=%s peak_p=%.3f' % (
                    miss['start'], miss['state'], miss['event_id'][:40],
                    miss['station'], miss['peak_probability']))
        if window['events_unmatched']:
            print(f"  unmatched events ({window['unmatched_count']}):")
            for miss in window['events_unmatched'][:6]:
                print('    - %s (%s): %s' % (miss['event_id'][:44], miss['state'], miss['reason']))

    if args.json_out:
        with open(args.json_out, 'w', encoding='utf-8', newline='\n') as handle:
            json.dump(results, handle, indent=2)
        print(f'\nwrote {args.json_out}')


if __name__ == '__main__':
    main()
