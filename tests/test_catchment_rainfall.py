"""Catchment-mean rainfall sampling."""
import os

import catchment_rainfall as catchment


def test_sample_points_is_a_cross_centred_on_the_gauge():
    points = catchment.sample_points(26.6, 92.8, 100.0)
    assert len(points) == 5
    assert points[0] == (26.6, 92.8), 'the gauge itself must be first'
    latitudes = [lat for lat, _lon in points[1:]]
    longitudes = [lon for _lat, lon in points[1:]]
    assert max(latitudes) > 26.6 > min(latitudes), 'north and south offsets'
    assert max(longitudes) > 92.8 > min(longitudes), 'east and west offsets'
    # 100 km is about 0.9 degrees of latitude
    assert 0.85 < (max(latitudes) - min(latitudes)) / 2 < 0.95


def test_merge_deduplicates_by_writing_every_part(tmp_path):
    parts = tmp_path / 'parts'
    parts.mkdir()
    for name, value in (('A', '1.0'), ('B', '2.0')):
        (parts / f'{name}.csv').write_text(
            'Date,Station,rain_point,rain_areal\n2020-01-01,%s,%s,%s\n' % (name, value, value),
            encoding='utf-8')
    output = tmp_path / 'merged.csv'
    catchment.merge(parts_dir=str(parts), output=str(output))
    text = output.read_text(encoding='utf-8')
    assert text.count('2020-01-01') == 2
    assert 'rain_areal' in text.splitlines()[0]
