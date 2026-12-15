"""Build ``data_provenance.json``: every external dataset and generated artifact, with licence.

The brief for Phase 8 asks for a machine-readable provenance file, so this is generated from a
declarative table rather than hand-maintained, and every generated artifact is hashed so a
release can be checked against it.

    python build_provenance.py            # writes data_provenance.json
    python build_provenance.py --check    # exits 1 if a listed artifact changed
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, 'data_provenance.json')
RETRIEVED = '2026-12-15'

SOURCES: List[Dict[str, Any]] = [
    {
        'dataset': 'GADM 4.1 administrative boundaries',
        'organization': 'GADM (University of California, Davis)',
        'url': 'https://gadm.org/download_country.html',
        'version': '4.1',
        'retrieved': RETRIEVED,
        'license': 'Free for academic and non-commercial use; redistribution and commercial use '
                   'not allowed without prior permission',
        'license_url': 'https://gadm.org/license.html',
        'license_verified': True,
        'redistribution': 'prohibited_without_permission',
        'commercial_use': 'prohibited_without_permission',
        'attribution': 'Administrative boundaries: GADM 4.1',
        'bundled': False,
        'build_scripts': ['fetch_admin_boundaries.py', 'build_district_atlas.py',
                          'build_admin_registry.py'],
        'derivatives': ['data/atlas/india_admin_hierarchy.json.gz',
                        'data/atlas/district_atlas_report.json',
                        'data/atlas/admin_registry.json.gz',
                        'data/atlas/lgd_mapping_report.json'],
    },
    {
        'dataset': 'Local Government Directory (LGD) administrative codes',
        'organization': 'Ministry of Panchayati Raj, Government of India',
        'url': 'https://lgdirectory.gov.in/',
        'version': 'user-supplied export',
        'retrieved': None,
        'license': 'No explicit open licence found on the published portal pages; bulk download '
                   'requires an interactive session',
        'license_url': 'https://lgdirectory.gov.in/',
        'license_verified': False,
        'redistribution': 'unverified',
        'commercial_use': 'unverified',
        'attribution': 'Local Government Directory, Ministry of Panchayati Raj',
        'bundled': False,
        'build_scripts': ['import_lgd.py', 'build_admin_registry.py'],
        'derivatives': ['data/atlas/lgd_entities.json.gz',
                        'data/atlas/lgd_import_manifest.json'],
    },
    {
        'dataset': 'Open-Meteo historical and forecast weather',
        'organization': 'Open-Meteo',
        'url': 'https://open-meteo.com/',
        'version': 'ERA5 archive / forecast API as of fetch date',
        'retrieved': RETRIEVED,
        'license': 'Free tier for non-commercial use; data under CC BY 4.0 with attribution',
        'license_url': 'https://open-meteo.com/en/license',
        'license_verified': False,
        'redistribution': 'attribution_required',
        'commercial_use': 'restricted_on_free_tier',
        'attribution': 'Weather data by Open-Meteo.com (CC BY 4.0)',
        'bundled': False,
        'build_scripts': ['build_dated_dataset.py', 'catchment_rainfall.py',
                          'backfill_upstream.py', 'live_features.py'],
        'derivatives': ['data/dated/flood_dated.csv', 'data/dated/parts*',
                        'data/dated/upstream_rain_cells'],
    },
    {
        'dataset': 'GloFAS river discharge (reforecast)',
        'organization': 'Copernicus Emergency Management Service (JRC)',
        'url': 'https://ewds.climate.copernicus.eu/',
        'version': 'as of fetch date',
        'retrieved': RETRIEVED,
        'license': 'Copernicus licence: free use with attribution',
        'license_url': 'https://www.copernicus.eu/en/access-data/copyright-and-licences',
        'license_verified': False,
        'redistribution': 'attribution_required',
        'commercial_use': 'allowed_with_attribution',
        'attribution': 'Contains modified Copernicus Emergency Management Service information',
        'bundled': False,
        'build_scripts': ['build_dated_dataset.py'],
        'derivatives': ['data/dated/flood_dated.csv'],
    },
    {
        'dataset': 'HydroBASINS / HydroRIVERS catchment boundaries',
        'organization': 'HydroSHEDS (WWF)',
        'url': 'https://www.hydrosheds.org/products/hydrobasins',
        'version': 'as of fetch date',
        'retrieved': RETRIEVED,
        'license': 'Free for scientific and non-commercial use with attribution; vector '
                   'redistribution restricted',
        'license_url': 'https://www.hydrosheds.org/about',
        'license_verified': False,
        'redistribution': 'restricted',
        'commercial_use': 'unverified',
        'attribution': 'Catchment boundaries derived from HydroSHEDS/HydroBASINS',
        'bundled': False,
        'build_scripts': ['fetch_hydrobasins.py', 'hydrobasins_catchment.py',
                          'gauge_association.py',
                          'build_gauge_association_report.py',
                          'audit_hydrological_data.py'],
        'derivatives': ['data/hydrobasins/reservoir_gauge_links.json',
                        'data/atlas/gauge_association_report.json',
                        'hydrological_data_audit.json'],
    },
    {
        'dataset': 'India-WRIS gauge observations',
        'organization': 'Central Water Commission / National Water Informatics Centre',
        'url': 'https://indiawris.gov.in/',
        'version': 'as of fetch date',
        'retrieved': RETRIEVED,
        'license': 'Government of India publication; no explicit open licence located',
        'license_url': 'https://indiawris.gov.in/',
        'license_verified': False,
        'redistribution': 'unverified',
        'commercial_use': 'unverified',
        'attribution': 'Gauge observations: India-WRIS, Central Water Commission',
        'bundled': False,
        'build_scripts': ['build_dated_dataset.py', 'derive_station_states.py',
                          'derive_station_thresholds.py'],
        'derivatives': ['data/dated/flood_dated.csv', 'data/dated/station_states.csv',
                        'data/dated/station_thresholds.json'],
    },
    {
        'dataset': 'Global Flood Database 2018 reference labels',
        'organization': 'Cloud to Street / GFDL (Tellman et al. 2021)',
        'url': 'https://global-flood-database.cloudtostreet.info/',
        'version': '2018 India subset',
        'retrieved': RETRIEVED,
        'license': 'CC BY 4.0 per the dataset descriptor',
        'license_url': 'https://global-flood-database.cloudtostreet.info/',
        'license_verified': False,
        'redistribution': 'attribution_required',
        'commercial_use': 'allowed_with_attribution',
        'attribution': 'Flood labels: Global Flood Database (Tellman et al., 2021)',
        'bundled': False,
        'build_scripts': ['evaluate_on_real_floods.py --rebuild-labels'],
        'derivatives': ['data/processed/real_flood_eval.json'],
    },
    {
        'dataset': 'Canonical flood events 2019-2024',
        'organization': 'Assembled in this repository from public reporting (SDMA/NDMA reports, '
                        'CWC flood reports, news)',
        'url': 'per-row source_url in the CSV',
        'version': '15 events',
        'retrieved': RETRIEVED,
        'license': 'Factual event records with per-row attribution',
        'license_url': None,
        'license_verified': True,
        'redistribution': 'allowed_with_attribution',
        'commercial_use': 'allowed',
        'attribution': 'See source_url column',
        'bundled': True,
        'build_scripts': ['ingest_flood_reports.py'],
        'derivatives': ['data/processed/flood_events_canonical.csv',
                        'data/processed/flood_events.parquet'],
    },
    {
        'dataset': 'Reservoir registry (static dam facts)',
        'organization': 'Assembled in this repository from public dam records (CWC/NWIC '
                        'listings, state irrigation departments)',
        'url': 'per-row provenance column',
        'version': '13 dams',
        'retrieved': RETRIEVED,
        'license': 'Factual records with provenance',
        'license_url': None,
        'license_verified': True,
        'redistribution': 'allowed_with_attribution',
        'commercial_use': 'allowed',
        'attribution': 'See provenance column',
        'bundled': True,
        'build_scripts': ['reservoir_basin_link.py'],
        'derivatives': ['data/reservoir/reservoir_registry.csv'],
    },
]

ARTIFACTS = [
    'models/flood_model.pkl', 'models/scaler.save', 'models/model_meta.json',
    'data/dated/decision_policy.json', 'data/dated/state_profiles.json',
    'data/dated/calibration_reliability.json', 'data/processed/real_flood_eval.json',
    'data/processed/flood_events_canonical.csv', 'data/dated/station_states.csv',
    'data/atlas/gauge_association_report.json', 'hydrological_data_audit.json',
]


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def _git(*args: str) -> str:
    try:
        return subprocess.run(['git', *args], cwd=ROOT, capture_output=True, text=True,
                              timeout=60).stdout.strip()
    except Exception:
        return ''


def build() -> Dict[str, Any]:
    generated = []
    for relative in ARTIFACTS:
        path = os.path.join(ROOT, relative)
        generated.append({
            'path': relative,
            'present': os.path.exists(path),
            'bytes': os.path.getsize(path) if os.path.exists(path) else None,
            'sha256': _sha256(path) if os.path.exists(path) else None,
            'derived_from': [s['dataset'] for s in SOURCES
                             if relative in (s['derivatives'] or [])] or ['generated in-repo'],
        })
    return {
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'git_commit': _git('rev-parse', 'HEAD'),
        'note': ('Artifacts marked present:false are intentionally not redistributed; see '
                 'DATA_LICENSES.md and the build_scripts column. The atlas artifacts and the '
                 'association report are gitignored because they derive from GADM/HydroBASINS '
                 'or name GADM districts.'),
        'sources': SOURCES,
        'generated_artifacts': generated,
        'summary': {
            'sources': len(SOURCES),
            'bundled_sources': sum(1 for s in SOURCES if s['bundled']),
            'licence_verified': sum(1 for s in SOURCES if s['license_verified']),
            'redistribution_blocked': [s['dataset'] for s in SOURCES
                                       if s['redistribution'] in ('prohibited_without_permission',
                                                                  'restricted',
                                                                  'unverified')],
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true',
                        help='compare the recorded hashes against the files on disk')
    parser.add_argument('--out', default=OUT)
    args = parser.parse_args(argv)

    payload = build()
    if args.check:
        if not os.path.exists(args.out):
            print('no provenance file yet; run without --check first', file=sys.stderr)
            return 1
        recorded = json.load(open(args.out, encoding='utf-8'))
        before = {item['path']: item['sha256'] for item in recorded['generated_artifacts']}
        changed = [item['path'] for item in payload['generated_artifacts']
                   if before.get(item['path']) != item['sha256']]
        print(f'checked {len(payload["generated_artifacts"])} artifacts; '
              f'{len(changed)} changed: {changed or "none"}')
        return 1 if changed else 0

    with open(args.out, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(payload, handle, indent=2)
    summary = payload['summary']
    print(f'wrote {args.out}')
    print(f"  sources {summary['sources']} | bundled {summary['bundled_sources']} | "
          f"licence verified {summary['licence_verified']}")
    print(f"  redistribution blocked/pending: {len(summary['redistribution_blocked'])}")
    for name in summary['redistribution_blocked']:
        print(f'    - {name}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
