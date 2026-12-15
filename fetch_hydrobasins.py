"""Download and verify the HydroBASINS Asia polygon layer.

HydroBASINS (WWF/HydroSHEDS) level 07 is the balance point for Indian basins: level 06
merges Kerala's coastal basins together, level 09 fragments the Ganga into thousands of
slivers we do not need for rainfall weighting.

Raw shapefiles are large and never committed (``data/hydrobasins/`` is gitignored). The
small derived mapping produced by ``hydrobasins_catchment.py`` is committed instead, so
nightly runs never touch the raw layer.

Usage:
    python fetch_hydrobasins.py                 # download if missing, verify, extract
    python fetch_hydrobasins.py --level 8
    python fetch_hydrobasins.py --check         # verify an existing download only
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
RAW_DIR = os.path.join(ROOT, 'data', 'hydrobasins')
BASE_URL = 'https://data.hydrosheds.org/file/HydroBASINS/standard/{name}.zip'
DEFAULT_LEVEL = 7


def layer_name(level: int) -> str:
    return f'hybas_as_lev{level:02d}_v1c'


def paths(level: int = DEFAULT_LEVEL):
    name = layer_name(level)
    return {
        'zip': os.path.join(RAW_DIR, f'{name}.zip'),
        'shp': os.path.join(RAW_DIR, f'{name}.shp'),
        'dbf': os.path.join(RAW_DIR, f'{name}.dbf'),
        'url': BASE_URL.format(name=name),
    }


def is_present(level: int = DEFAULT_LEVEL) -> bool:
    target = paths(level)
    return os.path.exists(target['shp']) and os.path.exists(target['dbf'])


def describe(level: int = DEFAULT_LEVEL) -> dict:
    target = paths(level)
    return {'level': level, 'layer': layer_name(level),
            'present': is_present(level), 'shapefile': target['shp'],
            'url': target['url']}


def download(level: int = DEFAULT_LEVEL, force: bool = False, timeout: int = 600) -> str:
    """Fetch the zip (if needed) and extract the shapefile next to it."""
    target = paths(level)
    os.makedirs(RAW_DIR, exist_ok=True)
    if is_present(level) and not force:
        print(f'{layer_name(level)} already extracted at {target["shp"]}')
        return target['shp']
    if not os.path.exists(target['zip']) or force:
        print(f'downloading {target["url"]}')
        request = urllib.request.Request(target['url'], headers={'User-Agent': 'RisingWaters/2.0'})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()
        if len(payload) < 1_000_000:
            raise SystemExit(f'download too small ({len(payload)} bytes) - refusing to use it')
        with open(target['zip'], 'wb') as handle:
            handle.write(payload)
        print(f'  saved {len(payload):,} bytes, sha256={hashlib.sha256(payload).hexdigest()[:16]}')
    with zipfile.ZipFile(target['zip']) as archive:
        members = [name for name in archive.namelist() if name.lower().endswith(('.shp', '.dbf', '.shx'))]
        if not members:
            raise SystemExit('zip contains no shapefile members')
        for member in members:
            destination = os.path.join(RAW_DIR, os.path.basename(member))
            with archive.open(member) as source, open(destination, 'wb') as sink:
                sink.write(source.read())
    if not is_present(level):
        raise SystemExit('extraction finished but the .shp/.dbf pair is missing')
    print(f'extracted {len(members)} file(s) -> {target["shp"]}')
    return target['shp']


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--level', type=int, default=DEFAULT_LEVEL, choices=[6, 7, 8, 9])
    parser.add_argument('--check', action='store_true', help='Only report presence.')
    parser.add_argument('--force', action='store_true', help='Re-download even if present.')
    args = parser.parse_args(argv)
    if args.check:
        state = describe(args.level)
        print(f"{state['layer']}: {'present' if state['present'] else 'missing'} ({state['shapefile']})")
        return 0 if state['present'] else 1
    download(args.level, force=args.force)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
