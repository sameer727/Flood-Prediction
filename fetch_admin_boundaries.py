"""Download the GADM administrative boundaries the district atlas is built from.

GADM 4.1 for India: level 2 (districts) and level 3 (blocks/sub-districts). The JSON export
is used for geometry because it parses quickly; the shapefile is downloaded only for its DBF
attribute table, which keeps the spaces GADM's JSON export strips ("East Sikkim").

Everything lands in ``data/geo/`` (gitignored). The committed artifact that the app reads is
``data/atlas/india_admin_hierarchy.json.gz``, produced by ``build_district_atlas.py``.

Usage:
    python fetch_admin_boundaries.py
    python build_district_atlas.py
"""
from __future__ import annotations

import argparse
import os
import urllib.request
from typing import Iterable, Tuple

ROOT = os.path.dirname(os.path.abspath(__file__))
GEO_DIR = os.path.join(ROOT, 'data', 'geo')
SOURCES: Tuple[Tuple[str, str], ...] = (
    ('gadm41_IND_2.json.zip', 'https://geodata.ucdavis.edu/gadm/gadm4.1/json/gadm41_IND_2.json.zip'),
    ('gadm41_IND_3.json.zip', 'https://geodata.ucdavis.edu/gadm/gadm4.1/json/gadm41_IND_3.json.zip'),
    ('gadm41_IND_shp.zip', 'https://geodata.ucdavis.edu/gadm/gadm4.1/shp/gadm41_IND_shp.zip'),
)


def download(url: str, target: str, timeout: int = 900) -> int:
    if os.path.exists(target) and os.path.getsize(target) > 1024:
        return os.path.getsize(target)
    request = urllib.request.Request(url, headers={'User-Agent': 'RisingWaters/2.0'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read()
    with open(target, 'wb') as handle:
        handle.write(payload)
    return len(payload)


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--force', action='store_true', help='Re-download existing files.')
    args = parser.parse_args(list(argv) if argv is not None else None)

    os.makedirs(GEO_DIR, exist_ok=True)
    for name, url in SOURCES:
        target = os.path.join(GEO_DIR, name)
        if args.force and os.path.exists(target):
            os.remove(target)
        try:
            size = download(url, target)
            print(f'{name}: {size / 1e6:.1f} MB')
        except Exception as error:  # offline or blocked: say so, do not pretend
            print(f'{name}: FAILED ({type(error).__name__}: {error})')
            return 1
    print('next: python build_district_atlas.py')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
