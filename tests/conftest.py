"""conftest.py

Shared fixtures. The tests that need a database (marker ``mongo``) build their own throw-away collection in
``mongotle_bench`` and are skipped when MongoDB is unreachable.
"""

from datetime import timedelta

import pytest

from mongotle.config import SNAPSHOT_EPOCH
from mongotle.fetch import load_snapshot
from mongotle.propagate import Window, propagate_object

FIXTURE_START = SNAPSHOT_EPOCH


@pytest.fixture(scope="session")
def small_catalog():
    """~320 satellites of the frozen snapshot propagated for 12 minutes (24 segments each).

    Returns (records, docs); docs use the Point schema (Point + track [lon, lat, range_km])."""

    records = load_snapshot()[::50]
    window = Window(FIXTURE_START, n_segments=int(timedelta(minutes=12) / timedelta(seconds=30)))
    times = window.times()
    docs = [doc for record in records for doc in propagate_object(record, window, times)]
    return records, docs
