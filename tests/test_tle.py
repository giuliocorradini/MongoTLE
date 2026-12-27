"""test_tle.py

Parsing of a TLE set, and fields of a record compared with the ones read by Skyfield.
"""

import math
from datetime import timedelta

import pytest

from mongotle.fetch import load_snapshot
from mongotle.tle import parse_tle_text


@pytest.mark.parametrize("record", load_snapshot()[::2000], ids=lambda record: record.name)
def test_tle_fields_match_skyfield(record):

    satellite = record.satellite()
    assert abs(record.epoch - satellite.epoch.utc_datetime()) < timedelta(milliseconds=1)

    radians_per_minute = record.revolutions_per_day * 2 * math.pi / 1440
    assert radians_per_minute == pytest.approx(satellite.model.no_kozai, rel=1e-12)

    assert record.norad_id == satellite.model.satnum


def test_sets_with_and_without_names():

    records = parse_tle_text("0 NAMED\n1 00005U\n2 00005\n1 A0001U\n2 A0001\n1 Z9999U\n2 Z9999\n")

    assert [record.name for record in records] == ["NAMED", "CATALOG A0001", "CATALOG Z9999"]
    assert [record.norad_id for record in records] == [5, 100_001, 339_999]
