"""test_ingestion.py

Tests of the ingestion on a MongoDB server (skipped if unreachable): parallel load into a staging collection,
index built after the load and rename over the old collection. They use throw-away collections of
``mongotle_bench``.
"""

import os

import pymongo
import pytest
from pymongo.collection import Collection

from conftest import FIXTURE_START
from mongotle.config import BENCH_DB, TIMEFIRST_INDEX_KEYS, TIMEFIRST_INDEX_NAME, mongo_settings
from mongotle.ingest import ingest
from mongotle.propagate import Window, propagate_object

pytestmark = pytest.mark.mongo

WINDOW = Window(FIXTURE_START, n_segments=12)


@pytest.fixture(scope="module")
def uri():

    try:
        admin_uri = mongo_settings().admin_uri
        with pymongo.MongoClient(admin_uri, serverSelectionTimeoutMS=3000) as client:
            client.admin.command("ping")
    except Exception as exc:  # unreachable server, missing .env, authentication
        pytest.skip(f"MongoDB not reachable: {exc}")

    return admin_uri


@pytest.fixture
def target(uri):

    with pymongo.MongoClient(uri) as client:
        db = client[BENCH_DB]
        name = f"ingestion_{os.getpid()}"
        db[name].drop()
        db[f"{name}_next"].drop()

        yield db[name]

        db[name].drop()
        db[f"{name}_next"].drop()


def _load(uri, target, records, workers=1):
    return ingest(records, WINDOW, uri, target.database.name, target.name, workers)


def _staging_exists(target):
    return f"{target.name}_next" in target.database.list_collection_names()


def test_index_is_built_after_the_load_and_the_collection_replaced(uri, target, small_catalog, monkeypatch):

    records, _ = small_catalog
    target.insert_one({"old": True})  # pre-existing content must disappear
    indexed = []  # documents present when each index is created
    create_index = Collection.create_index

    def spy(collection, *args, **kwargs):

        indexed.append(collection.count_documents({}))

        return create_index(collection, *args, **kwargs)

    monkeypatch.setattr(Collection, "create_index", spy)
    n = _load(uri, target, records[:5])
    assert n > 0 and indexed == [n]
    assert target.count_documents({}) == n
    assert target.count_documents({"old": True}) == 0

    keys = {index["name"]: list(index["key"].items()) for index in target.list_indexes()}
    assert keys[TIMEFIRST_INDEX_NAME] == TIMEFIRST_INDEX_KEYS
    assert not _staging_exists(target)

    doc = target.find_one()
    assert doc["location"]["type"] == "Point" and "track" in doc


def test_a_new_ingestion_replaces_the_collection(uri, target, small_catalog):

    records, _ = small_catalog
    assert _load(uri, target, records[:3]) > 0

    n = _load(uri, target, records[3:5])
    assert target.count_documents({}) == n
    assert set(target.distinct("norad_id")) == {record.norad_id for record in records[3:5]}


def test_parallel_load(uri, target, small_catalog):

    records = small_catalog[0][:12]
    times = WINDOW.times()
    expected = {(d["norad_id"], d["seg_start"]) for r in records for d in propagate_object(r, WINDOW, times)}

    n = _load(uri, target, records, workers=2)
    stored = [(d["norad_id"], d["seg_start"].replace(tzinfo=FIXTURE_START.tzinfo)) for d in target.find()]

    assert n == len(stored) == len(expected)
    # MongoDB stores dates to the millisecond, as the start of the window
    assert set(stored) == expected


def test_leftover_staging_collection_is_discarded(uri, target, small_catalog):

    records, _ = small_catalog
    target.database[f"{target.name}_next"].insert_one({"stale": True})
    n = _load(uri, target, records[:2])

    assert target.count_documents({}) == n
    assert target.count_documents({"stale": True}) == 0


def test_no_documents_leave_the_collection_untouched(uri, target):

    target.insert_one({"old": True})
    assert _load(uri, target, []) == 0
    assert target.count_documents({"old": True}) == 1
    assert not _staging_exists(target)


def test_a_failure_leaves_the_collection_untouched(uri, target, small_catalog, monkeypatch):

    records, _ = small_catalog
    n = _load(uri, target, records[:2])

    def fail(*args, **kwargs):
        raise RuntimeError("index build failed")

    monkeypatch.setattr(Collection, "create_index", fail)  # in this process, after the workers have loaded

    with pytest.raises(RuntimeError, match="index build failed"):
        _load(uri, target, records[2:4])

    assert target.count_documents({}) == n
    assert set(target.distinct("norad_id")) == {record.norad_id for record in records[:2]}
    assert not _staging_exists(target)
