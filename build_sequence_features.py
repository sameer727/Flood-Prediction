"""Add sequence memory to the station-day dataset: explicit lags.

The production model sees one day at a time; the trailing sums (Rain 3 Days,
Rain 7 Days, Stage Rise 24h) summarize the past but throw away the shape of it.
This adds explicit lags so a model can see how the river has been moving:

    Water Flow Lag1..Lag7        (log1p of discharge - spans two orders of magnitude)
    River Water Level Lag1..3
    Soil Moisture Lag1, Lag3

    python build_sequence_features.py            # writes flood_dated_seq.csv
    python build_sequence_features.py --merge-only
"""
import argparse
import os

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
OUTPUT = os.path.join(ROOT, 'data', 'dated', 'flood_dated_seq.csv')

LAGS = ([('Water Flow', range(1, 8)), ('River Water Level', range(1, 4)),
         ('Soil Moisture', (1, 3))])


def sequence_features():
    names = []
    for column, offsets in LAGS:
        for offset in offsets:
            if column == 'Water Flow':
                names.append('Water Flow Lag%d' % offset)
            else:
                names.append('%s Lag%d' % (column, offset))
    return names


def add_lags(frame):
    """Append the lag columns, grouped per station and sorted by date."""
    frame = frame.sort_values(['Station', 'Date']).copy()
    for column, offsets in LAGS:
        values = np.log1p(frame[column]) if column == 'Water Flow' else frame[column]
        grouped = values.groupby(frame['Station'])
        for offset in offsets:
            name = ('Water Flow Lag%d' % offset) if column == 'Water Flow' \
                else '%s Lag%d' % (column, offset)
            frame[name] = grouped.shift(offset)
    return frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', default=SOURCE)
    parser.add_argument('--output', default=OUTPUT)
    parser.add_argument('--merge-only', action='store_true', help='Kept for CLI symmetry; input is already merged.')
    args = parser.parse_args()
    frame = pd.read_csv(args.input, parse_dates=['Date'])
    framed = add_lags(frame)
    framed['Date'] = framed['Date'].dt.strftime('%Y-%m-%d')
    framed.to_csv(args.output, index=False)
    print('sequence dataset: %d rows, %d features -> %s' % (
        len(framed), len(framed.columns) - 3, args.output))


if __name__ == '__main__':
    main()
