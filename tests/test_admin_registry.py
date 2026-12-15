"""Administrative registry tests (Phase 1): schema, identity, and LGD matching honesty.

Hermetic: builds registries from in-memory fixtures plus the committed artifact. No network.
The central rule under test is that a missing LGD export yields **null codes and an explicit
'unavailable' status**, never a guessed identifier.
"""
from __future__ import annotations

import csv
import gzip
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import build_admin_registry as registry_builder
import import_lgd

REGISTRY = os.path.join(ROOT, 'data', 'atlas', 'admin_registry.json.gz')
REPORT = os.path.join(ROOT, 'data', 'atlas', 'lgd_mapping_report.json')

pytestmark = pytest.mark.skipif(not os.path.exists(REGISTRY),
                               reason='registry artifact not built (GADM terms: build locally)')

REQUIRED_FIELDS = ('entity_id', 'lgd_code', 'lgd_match', 'name', 'entity_type',
                   'parent_entity_id', 'state_code', 'district_code', 'data_source',
                   'source_version', 'last_updated', 'model_coverage', 'geometry_available',
                   'coordinates_available')


@pytest.fixture(scope='module')
def committed():
    if not os.path.exists(REGISTRY):
        pytest.skip('registry artifact not built; run build_admin_registry.py')
    with gzip.open(REGISTRY, 'rt', encoding='utf-8') as handle:
        return json.load(handle)


def _fixture_atlas(state='Kerala', district='Ernakulam', blocks=('Kochi', 'Aluva')):
    return {'states': [{'name': state, 'districts': [
        {'name': district, 'lat': 9.98, 'lon': 76.28, 'nearest_gauge': 'Kochi',
         'gauge_distance_km': 12.5, 'resolution': 'local_gauge', 'hybas_id': 1,
         'upstream_dams': [], 'historical_floods': {'count': 2, 'events': []},
         'blocks': [{'name': block, 'lat': 9.96, 'lon': 76.25, 'nearest_gauge': 'Kochi',
                     'gauge_distance_km': 8.0, 'resolution': 'local_gauge',
                     'hybas_id': 1, 'villages': []} for block in blocks]}]}]}


def _profile():
    return {'references': {'Kerala': {'station': 'Kochi', 'supported': True,
                                     'distance_km': 12.0}}}


def _lgd_rows():
    return [
        {'lgd_code': '32', 'entity_type': 'state', 'name': 'Kerala',
         'state_name': 'Kerala', 'source': 'LGD'},
        {'lgd_code': '3230', 'entity_type': 'district', 'name': 'Ernakulam',
         'state_name': 'Kerala', 'source': 'LGD'},
        {'lgd_code': '6001', 'entity_type': 'sub_district', 'name': 'Kochi',
         'state_name': 'Kerala', 'source': 'LGD'},
        {'lgd_code': '7001', 'entity_type': 'development_block', 'name': 'Kochi Block',
         'state_name': 'Kerala', 'source': 'LGD'},
        {'lgd_code': '8001', 'entity_type': 'village', 'name': 'Fort Kochi',
         'parent_lgd_code': '6001', 'state_name': 'Kerala', 'district_name': 'Ernakulam',
         'lat': 9.965, 'lon': 76.242, 'source': 'LGD'},
    ]


# ------------------------------------------------------------------ schema and identity


def test_every_entity_has_the_required_fields(committed):
    for entity in committed['entities']:
        for field in REQUIRED_FIELDS:
            assert field in entity, f"{entity.get('entity_id')} is missing {field}"
        assert entity['entity_type'] in registry_builder.ENTITY_TYPES


def test_entity_ids_are_unique_and_parents_resolve(committed):
    ids = [entity['entity_id'] for entity in committed['entities']]
    assert len(ids) == len(set(ids)), 'entity ids must be unique'
    known = set(ids)
    for entity in committed['entities']:
        parent = entity.get('parent_entity_id')
        if entity['entity_type'] != 'state':
            assert parent, f"{entity['entity_id']} has no parent"
        if parent:
            assert parent in known, f"{entity['entity_id']} points at missing parent {parent}"


def test_committed_registry_has_no_fabricated_lgd_codes(committed):
    """No LGD export is bundled, so every code must be null and honestly labelled."""
    codes = [entity['lgd_code'] for entity in committed['entities']]
    assert all(code is None for code in codes), 'an LGD code appeared without an import'
    matches = {entity['lgd_match'] for entity in committed['entities']}
    assert matches == {'unavailable'}, matches
    assert committed['lgd_entities_available'] == 0


def test_counts_match_the_atlas_minus_claim_duplicates(committed):
    """GADM stores disputed districts twice (IND.* and Z0n.*); the registry keeps one."""
    atlas = registry_builder.load_atlas()
    raw_districts = sum(len(state['districts']) for state in atlas['states'])
    report = json.load(open(REPORT, encoding='utf-8'))
    merges = report.get('claim_duplicate_merges') or []
    hidden = sum(len(m['merged_gadm_ids']) for m in merges)
    assert committed['coverage']['states'] == len(atlas['states']) == 30
    assert committed['coverage']['districts'] == raw_districts - hidden
    assert committed['coverage']['claim_duplicates_merged'] == len(merges) == 9
    assert hidden == 10, 'five Arunachal groups, two Himachal, three Uttarakhand records'
    for merge in merges:
        assert merge['canonical_gadm_id'].startswith('IND.'), (
            'the India-claim record must be canonical, not an alternate claim line')
        assert merge['merged_gadm_ids']


def test_sub_districts_are_not_labelled_as_development_blocks(committed):
    """GADM level 3 is a revenue sub-district; calling it a block would be a typing error."""
    for entity in committed['entities']:
        if entity['entity_type'] == 'sub_district':
            assert entity['data_source'] == 'GADM 4.1'
            note = (entity.get('note') or '')
            assert 'development block' in note, 'the distinction must be recorded'
    assert committed['coverage']['development_blocks'] == 0


def test_claim_duplicates_leave_one_district_per_name(committed):
    """After merging, no two districts of one state share a name, and ids stay unique."""
    per_state: dict = {}
    for entity in committed['entities']:
        if entity['entity_type'] == 'district':
            per_state.setdefault(entity['state_code'], []).append(
                registry_builder.normalise_name(entity['name']))
    for state_code, names in per_state.items():
        assert len(names) == len(set(names)), f'{state_code} still has a name collision'
    district_ids = [e['entity_id'] for e in committed['entities']
                    if e['entity_type'] == 'district']
    assert len(set(district_ids)) == len(district_ids) == committed['coverage']['districts']

    # the merge must be visible in the district record, not just in the report
    merges = json.load(open(REPORT, encoding='utf-8'))['claim_duplicate_merges']
    sample = merges[0]
    entity = next(e for e in committed['entities']
                  if e['entity_type'] == 'district'
                  and normalise(e['name']) == normalise(sample['name'])
                  and e['state_code'] == registry_builder.slug(sample['state']))
    assert sample['canonical_gadm_id'] in entity['claim_variants']
    assert len(entity['claim_variants']) >= 2


def normalise(text):
    return registry_builder.normalise_name(text)


def test_coordinate_flags_agree_with_the_data(committed):
    for entity in committed['entities']:
        if entity['coordinates_available']:
            assert entity['geometry_available']


# --------------------------------------------------------------------- LGD matching


def test_match_levels_are_explicit_and_never_guess():
    index = registry_builder.build_lgd_index(_lgd_rows())
    exact = registry_builder.match_lgd('Ernakulam', 'Kerala', 'district', index)
    assert exact['lgd_match'] == 'exact_name' and exact['lgd_code'] == '3230'

    missing = registry_builder.match_lgd('Idukki', 'Kerala', 'district', index)
    assert missing['lgd_match'] == 'unmatched' and missing['lgd_code'] is None

    other_type = registry_builder.match_lgd('Kochi Block', 'Kerala', 'sub_district', index)
    assert other_type['lgd_match'] == 'unmatched'
    assert '7001' in (other_type.get('lgd_same_name_other_type') or []), (
        'a same-name entity of a different type must be reported, not silently matched')

    # two rows sharing a normalised name: no code is assigned, both are listed
    ambiguous_index = registry_builder.build_lgd_index([
        {'lgd_code': '1', 'entity_type': 'district', 'name': 'Aurangabad', 'state_name': 'Bihar'},
        {'lgd_code': '2', 'entity_type': 'district', 'name': 'Aurangabad ', 'state_name': 'Bihar'},
    ])
    ambiguous = registry_builder.match_lgd('Aurangabad', 'Bihar', 'district', ambiguous_index)
    assert ambiguous['lgd_match'] == 'ambiguous'
    assert ambiguous['lgd_code'] is None
    assert sorted(ambiguous['lgd_candidates']) == ['1', '2']

    assert registry_builder.match_lgd('X', 'Y', 'district', {})['lgd_match'] == 'unavailable'


def test_registry_links_lgd_rows_when_an_export_exists(tmp_path):
    result = registry_builder.build_registry(atlas=_fixture_atlas(), lgd_entities=_lgd_rows(),
                                             profiles=_profile(), station_states={},
                                             reservoir_links={})
    entities = result['registry']['entities']
    by_type = {}
    for entity in entities:
        by_type.setdefault(entity['entity_type'], []).append(entity)

    assert any(e['lgd_code'] == '3230' and e['lgd_match'] == 'exact_name'
               for e in by_type['district'])
    assert any(e['entity_type'] == 'village' and e['lgd_code'] == '8001'
               for e in entities)
    assert any(e['entity_type'] == 'development_block' for e in entities), (
        'development blocks and sub-districts must coexist as separate types')
    village = next(e for e in entities if e['entity_type'] == 'village')
    assert village['model_coverage']['supported'] is False
    assert village['coordinates_available'] is True


def test_state_without_a_gauge_is_marked_uncovered():
    atlas = _fixture_atlas(state='Sikkim', district='East Sikkim', blocks=())
    result = registry_builder.build_registry(atlas=atlas, lgd_entities=[], profiles={},
                                             station_states={}, reservoir_links={})
    state = next(e for e in result['registry']['entities'] if e['entity_type'] == 'state')
    assert state['model_coverage']['supported'] is False


# ------------------------------------------------------------------------ importer


def _write_csv(path, rows, header=None):
    header = header or ['lgd_code', 'entity_type', 'name', 'parent_lgd_code', 'state_name',
                        'district_name', 'version', 'lat', 'lon']
    with open(path, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=header)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, '') for key in header})
    return str(path)


def test_importer_accepts_a_valid_export(tmp_path):
    source = _write_csv(tmp_path / 'lgd.csv', [
        {'lgd_code': '32', 'entity_type': 'state', 'name': 'Kerala', 'version': 'LGD-2024'},
        {'lgd_code': '3230', 'entity_type': 'district', 'name': 'Ernakulam',
         'parent_lgd_code': '32', 'state_name': 'Kerala'},
        {'lgd_code': '8001', 'entity_type': 'village', 'name': 'Fort Kochi',
         'parent_lgd_code': '9999', 'lat': '9.965', 'lon': '76.242'},
    ])
    rows = import_lgd.read_export(source)
    entities = import_lgd.validate(rows, 'LGD-2024')
    assert len(entities) == 3
    village = next(e for e in entities if e['entity_type'] == 'village')
    assert village['lat'] == pytest.approx(9.965)
    assert village['parent_missing'] is True, 'a dangling parent must be flagged, not fixed'

    out = tmp_path / 'lgd.json.gz'
    import_lgd.write(entities, {'entities_written': len(entities)}, str(out),
                     str(tmp_path / 'manifest.json'))
    assert os.path.exists(out)


def test_importer_rejects_broken_exports(tmp_path):
    bad_type = _write_csv(tmp_path / 'a.csv', [
        {'lgd_code': '1', 'entity_type': 'galaxy', 'name': 'Nowhere'}])
    with pytest.raises(import_lgd.LgdImportError, match='unknown entity_type'):
        import_lgd.validate(import_lgd.read_export(bad_type))

    conflicting = _write_csv(tmp_path / 'b.csv', [
        {'lgd_code': '1', 'entity_type': 'district', 'name': 'Alpha'},
        {'lgd_code': '1', 'entity_type': 'district', 'name': 'Beta'}])
    with pytest.raises(import_lgd.LgdImportError, match='duplicate lgd_code'):
        import_lgd.validate(import_lgd.read_export(conflicting))

    missing_column = _write_csv(tmp_path / 'c.csv', [{'name': 'Alpha'}],
                                header=['name'])
    with pytest.raises(import_lgd.LgdImportError, match='missing required column'):
        import_lgd.read_export(missing_column)

    outside = _write_csv(tmp_path / 'd.csv', [
        {'lgd_code': '9', 'entity_type': 'village', 'name': 'Atlantis',
         'lat': '51.5', 'lon': '-0.12'}])
    entities = import_lgd.validate(import_lgd.read_export(outside))
    assert entities[0]['lat'] is None and entities[0]['lon'] is None, (
        'coordinates outside India must be dropped, never kept as real village coordinates')


def test_importer_deduplicates_identical_rows(tmp_path):
    source = _write_csv(tmp_path / 'dup.csv', [
        {'lgd_code': '5', 'entity_type': 'district', 'name': 'Same'},
        {'lgd_code': '5', 'entity_type': 'district', 'name': 'Same'}])
    entities = import_lgd.validate(import_lgd.read_export(source))
    assert len(entities) == 1


def test_renames_merge_old_codes_into_the_successor():
    entities = [
        {'lgd_code': '1', 'entity_type': 'district', 'name': 'Old Name'},
        {'lgd_code': '2', 'entity_type': 'district', 'name': 'New Name'},
    ]
    merged, history = import_lgd.apply_renames(
        entities, {'1': {'new_lgd_code': '2', 'reason': 'renamed 2021'}})
    assert [row['lgd_code'] for row in merged] == ['2']
    assert merged[0]['also_known_as'] == ['1']
    assert history[0]['status'] == 'merged'
    # a rename whose successor is absent is reported, and nothing is dropped
    kept, missing = import_lgd.apply_renames(
        entities, {'9': {'new_lgd_code': '404', 'reason': 'unknown'}})
    assert len(kept) == 2 and missing[0]['status'] == 'successor_not_found'


def test_importer_column_aliases_cover_lgd_spellings(tmp_path):
    source = tmp_path / 'aliases.csv'
    source.write_text('\n'.join(['LGD Code,Entity Type,Village Name', '7,district,Alias', '']),
                      encoding='utf-8')
    rows = import_lgd.read_export(str(source))
    assert rows[0]['lgd_code'] == '7'
    assert rows[0]['name'] == 'Alias'


# ---------------------------------------------------------------------- report


def test_report_surfaces_ambiguity_rather_than_hiding_it():
    report = json.load(open(REPORT, encoding='utf-8'))
    assert report['same_name_across_states'], 'cross-state name collisions must be listed'
    for group in report['same_name_across_states']:
        assert len(group['states']) > 1
    assert report['claim_duplicate_merges'], 'GADM claim duplicates must be reported'
    assert all(m['reason'] for m in report['claim_duplicate_merges'])
    for row in report['districts']:
        assert row['lgd_match'] in ('unavailable', 'unmatched', 'exact_name', 'ambiguous')
        if row['lgd_match'] == 'ambiguous':
            assert row['lgd_code'] is None
