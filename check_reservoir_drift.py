"""Fail loudly (via a marker file) when a reservoir source stops matching its adapter.

Used by the nightly workflow: the ingestion step is allowed to continue, but drift in a
source's payload shape must surface as a GitHub issue instead of an empty canonical CSV.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REPORT = os.path.join(ROOT, 'data', 'processed', 'reservoir_telemetry_report.json')
DEFAULT_MARKER = os.path.join(ROOT, 'reservoir_drift.txt')


def find_drift(report: dict) -> dict:
    return {name: entry for name, entry in (report.get('sources') or {}).items()
            if str(entry.get('status')) == 'schema_drift'}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', default=DEFAULT_REPORT)
    parser.add_argument('--marker', default=DEFAULT_MARKER)
    parser.add_argument('--probe-report', default=os.path.join(
        ROOT, 'data', 'processed', 'reservoir_telemetry_report.json'))
    args = parser.parse_args(argv)

    if os.path.exists(args.marker):
        os.remove(args.marker)
    if not os.path.exists(args.report):
        print('no reservoir telemetry report yet - nothing to check')
        return 0

    with open(args.report, encoding='utf-8') as handle:
        report = json.load(handle)
    drift = find_drift(report)
    probes = report.get('probes') or []
    usable = [probe for probe in probes if probe.get('usable_telemetry')]
    if probes:
        print(f'live sources probed: {len(probes)} | usable telemetry feeds: {len(usable)}')

    if not drift:
        print('no reservoir schema drift')
        return 0

    with open(args.marker, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(drift, handle, indent=2)
    print('schema drift detected: ' + ', '.join(drift))
    return 1


if __name__ == '__main__':
    sys.exit(main())
