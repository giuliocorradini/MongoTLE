"""test_pipelines.py

Filters and pipelines of the track of a satellite and of the segments per tier. No database is required.
"""

from datetime import UTC, datetime

from mongotle.query.pipelines import TRACK_FIELDS, tier_counts_pipeline, track_filter

T0, T1 = datetime(2026, 7, 10, 17, tzinfo=UTC), datetime(2026, 7, 10, 18, tzinfo=UTC)


def test_track_filter_selects_one_satellite_in_a_half_open_interval():

    assert track_filter(25544, T0, T1) == {"norad_id": 25544, "seg_start": {"$gte": T0, "$lt": T1}}
    assert set(TRACK_FIELDS) == {"norad_id", "seg_start", "track", "location"}


def test_naive_datetimes_are_utc():
    assert track_filter(25544, T0.replace(tzinfo=None), T1) == track_filter(25544, T0, T1)


def test_tier_counts_pipeline_is_covered_by_time_and_tier():

    match, project, group, sort = tier_counts_pipeline(T0, T1)
    assert match["$match"]["seg_start"] == {"$gte": T0, "$lt": T1}
    assert project["$project"] == {"seg_start": 1, "tier": 1, "_id": 0}

    key = group["$group"]["_id"]
    assert key["tier"] == "$tier" and key["bin"]["$dateTrunc"]["binSize"] == 10

    assert sort["$sort"] == {"_id.bin": 1, "_id.tier": 1}
