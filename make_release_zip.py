"""Build the delivery ZIP from the git manifest.

Only tracked files are shipped, so nothing gitignored (heavy training data, GADM derivatives,
database files) can leak in. Anything whose licence forbids redistribution stays out even if it
is ever tracked by mistake.
"""
import hashlib
import os
import subprocess
import sys
import zipfile

ROOT = os.getcwd()
OUT = os.path.join(os.path.dirname(ROOT), 'FloodRelease',
                   'RisingWaters-Phase1-AdminRegistry.zip')

# never ship these, even if tracked
DENY_PREFIXES = ('data/atlas/india_admin_hierarchy', 'data/atlas/district_atlas_report',
                 'data/atlas/admin_registry', 'data/atlas/lgd_mapping_report',
                 'data/geo/', 'data/hydrobasins/hybas', 'models/backups/', 'models/runs/',
                 'data/dated/flood_dated', 'data/dated/parts',
                 'data/dated/upstream_rain_cells', 'data/dated/upstream_rain_parts',
                 'data/dated/upstream_features.csv',
                 'data/dated/flood_real_labels', 'data/dated/reservoir_features',
                 'data/dated/catchment', 'data/flood_dataset')
DENY_SUFFIX = ('.zip', '.pyc', '.log', '.db', '.parquet', '.shp', '.dbf', '.shx', '.prj',
               '.cpg', '.7z', '.xlsx')


def tracked():
    result = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, capture_output=True)
    if result.returncode != 0:
        print('git ls-files failed', file=sys.stderr)
        raise SystemExit(1)
    return [name for name in result.stdout.decode('utf-8').split('\0') if name]


def main() -> int:
    files, skipped = [], []
    for relative in tracked():
        full = os.path.join(ROOT, relative)
        if not os.path.exists(full):
            skipped.append((relative, 'missing on disk'))
            continue
        if relative.startswith(DENY_PREFIXES) or relative.endswith(DENY_SUFFIX):
            skipped.append((relative, 'licence or size'))
            continue
        files.append(relative)

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with zipfile.ZipFile(OUT, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for relative in files:
            archive.write(os.path.join(ROOT, relative), relative)

    digest = hashlib.sha256(open(OUT, 'rb').read()).hexdigest()
    print(OUT)
    print(f'  files {len(files)} | skipped {len(skipped)}')
    print(f'  size {os.path.getsize(OUT) / 1e6:.2f} MB | sha256 {digest}')
    for relative, reason in skipped[:12]:
        print(f'    skip {relative} ({reason})')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
