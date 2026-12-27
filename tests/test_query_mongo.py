"""test_query_mongo.py

Tests of the queries on a MongoDB server (skipped if unreachable): each pipeline must return what the same
predicates give when evaluated in Python. They use a throw-away collection of ``mongotle_bench``.
"""

import os
from datetime import timedelta

import pymongo
import pytest

from conftest import FIXTURE_START
from mongotle.config import BENCH_DB, TIMEFIRST_INDEX_KEYS, TIMEFIRST_INDEX_NAME, mongo_settings
from mongotle.query import fov, geometry, pipelines, sky
from mongotle.times import utc_times
from test_query_unit import MODENA, fake_candidates, make_fake_fetch

pytestmark = pytest.mark.mongo


@pytest.fixture(scope="module")
def coll(small_catalog):

    try:
        client = pymongo.MongoClient(mongo_settings().admin_uri, serverSelectionTimeoutMS=3000)
        client.admin.command("ping")
    except Exception as exc:
        pytest.skip(f"MongoDB not reachable: {exc}")

    name = f"f1_unit_{os.getpid()}"
    c = client[BENCH_DB][name]
    c.drop()

    _, docs = small_catalog
    c.insert_many([dict(d) for d in docs])
    c.create_index(TIMEFIRST_INDEX_KEYS, name=TIMEFIRST_INDEX_NAME)

    yield c

    c.drop()
    client.close()


def test_fov_aggregation_equals_python_filter_and_refine(small_catalog, coll):

    _, docs = small_catalog
    t0 = FIXTURE_START + timedelta(seconds=60.37)
    plan = fov.plan_fov(MODENA, t0, *_pointing(t0), 30.0, 40.0, 600.0)
    cand = plan.run(coll)
    expected = fake_candidates(plan, docs)

    assert {(d["norad_id"], d["seg_start"].replace(tzinfo=None)) for d in cand} == {
        (d["norad_id"], d["seg_start"].replace(tzinfo=None)) for d in expected
    }
    assert len(cand) > 0
    assert [r["norad_id"] for r in plan.refine(cand)] == [r["norad_id"] for r in plan.refine(expected)]

    # the pipeline with the time once, outside $or, returns the same set
    outside = coll.aggregate(pipelines.fov_pipeline_time_outside(plan.searches[0].cones, t0, 600.0))
    assert sorted((d["norad_id"], d["seg_start"]) for d in outside) == sorted(
        (d["norad_id"], d["seg_start"]) for d in cand
    )


def _pointing(t0):

    z = geometry.zenith_icrf(MODENA, utc_times(t0, [300.0]))[0]
    lo, la = geometry.vec_to_lonlat(z)
    return float(lo) % 360.0, float(la)


def test_sliced_search_equals_a_single_search(coll, monkeypatch):

    t0 = FIXTURE_START + timedelta(seconds=60.37)
    request = (MODENA, t0, *_pointing(t0), 3600.0, 3600.0, 600.0)  # 60 degrees of field, to have several transits
    single = fov.plan_fov(*request)
    expected = single.refine(single.run(coll))

    monkeypatch.setattr(fov, "SEARCH_SLICE_S", 120)
    sliced = fov.plan_fov(*request)

    assert (len(single.searches), len(sliced.searches)) == (1, 5)
    assert sliced.refine(sliced.run(coll)) == expected
    assert len(expected) > 1


def test_sky_pages_mongo_equal_python(small_catalog, coll):

    _, docs = small_catalog
    t = FIXTURE_START + timedelta(minutes=5, seconds=7.4)

    for limit in (1, 3, 100):
        mongo = sky.sky_all(coll, MODENA, t, 15.0, limit)
        fake = sky.sky_all(None, MODENA, t, 15.0, limit, fetch=make_fake_fetch(docs, t))
        assert [[r["norad_id"] for r in p] for p in mongo] == [[r["norad_id"] for r in p] for p in fake]

    flat = [r["norad_id"] for p in sky.sky_all(coll, MODENA, t, 15.0, 2) for r in p]
    assert len(flat) == len(set(flat)) and len(flat) > 0
