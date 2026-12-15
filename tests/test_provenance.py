"""Provenance and licensing tests (Phase 8).

The rule under test: nothing that a licence forbids may be tracked by git, and the provenance
file must describe every source honestly (bundled or not, verified or not).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import build_provenance

PROVENANCE = os.path.join(ROOT, 'data_provenance.json')


@pytest.fixture(scope='module')
def provenance():
    if not os.path.exists(PROVENANCE):
        build_provenance.main([])
    with open(PROVENANCE, encoding='utf-8') as handle:
        return json.load(handle)


def _tracked(path: str) -> bool:
    result = subprocess.run(['git', 'ls-files', '--error-unmatch', path], cwd=ROOT,
                            capture_output=True, text=True)
    return result.returncode == 0


def test_every_source_declares_licence_and_attribution(provenance):
    for source in provenance['sources']:
        assert source['dataset']
        assert source['organization']
        assert source['license']
        assert source['redistribution'] in ('allowed', 'allowed_with_attribution',
                                            'attribution_required', 'restricted',
                                            'unverified', 'prohibited_without_permission')
        if source['redistribution'] in ('allowed', 'allowed_with_attribution',
                                        'attribution_required'):
            assert source['attribution'], f"{source['dataset']} needs attribution text"


def test_restricted_sources_are_not_bundled_and_have_a_build_path(provenance):
    for source in provenance['sources']:
        if source['redistribution'] in ('prohibited_without_permission', 'restricted',
                                        'unverified'):
            assert source['bundled'] is False, (
                f"{source['dataset']} is {source['redistribution']} but marked bundled")
            assert source['build_scripts'], (
                f"{source['dataset']} must ship a download/build script instead")


def test_gadm_derived_artifacts_are_not_tracked_by_git():
    """GADM forbids redistribution, so its derivatives must stay out of the repository."""
    if not os.path.isdir(os.path.join(ROOT, '.git')):
        pytest.skip('not a git checkout')
    for relative in ('data/atlas/india_admin_hierarchy.json.gz',
                     'data/atlas/admin_registry.json.gz',
                     'data/atlas/lgd_mapping_report.json',
                     'data/atlas/district_atlas_report.json'):
        if os.path.exists(os.path.join(ROOT, relative)):
            assert not _tracked(relative), f'{relative} is a GADM derivative and must be ignored'
    assert _tracked('data/atlas/README.md'), 'the build instructions must be tracked'


def test_artifact_hashes_are_recorded_and_checkable(provenance):
    recorded = {item['path']: item for item in provenance['generated_artifacts']}
    for required in ('models/flood_model.pkl', 'data/dated/decision_policy.json',
                     'data/dated/state_profiles.json'):
        assert required in recorded
        assert recorded[required]['present'] is True
        assert len(recorded[required]['sha256']) == 64
    assert build_provenance.main(['--check']) == 0, 'artifacts changed without a provenance bump'


def test_bundled_derivatives_name_their_source(provenance):
    for item in provenance['generated_artifacts']:
        assert item['derived_from'], f"{item['path']} has no stated origin"
    bundled = [s for s in provenance['sources'] if s['bundled']]
    assert bundled, 'the curated event set and reservoir registry are bundled here'
    for source in bundled:
        assert all(os.path.exists(os.path.join(ROOT, path))
                   for path in source['derivatives'] if path.endswith('.csv'))


def test_no_placeholder_secrets_in_provenance(provenance):
    text = json.dumps(provenance).lower()
    for marker in ('api_key', 'password', 'secret', 'token='):
        assert marker not in text
