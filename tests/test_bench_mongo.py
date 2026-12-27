"""test_bench_mongo.py

Collections of the benchmarks on a real server, in throw-away collections of the benchmark database.
"""

import os

import pytest
from pymongo.errors import PyMongoError

from mongotle.bench.dataset import INDEXES, load_segments, loaded_segments, use_index
from mongotle.bench.mongo import admin_client, bench_db
from mongotle.bench.workload import load_requests, run_request
from mongotle.bench.writers import run_writers
from mongotle.fetch import load_snapshot

pytestmark = pytest.mark.mongo

SEGMENTS = 40  # they cover the first requests


@pytest.fixture(scope="module")
def records():

    found = set().union(*(request["expected_ids_reference"] for request in load_requests()))
    return [record for n, record in enumerate(load_snapshot()) if n % 100 == 0 or record.norad_id in found]


@pytest.fixture(scope="module")
def collection(records):

    client = admin_client()
    try:
        client.admin.command("ping")
    except PyMongoError as error:
        pytest.skip(f"MongoDB not reachable: {error}")

    target = bench_db(client)[f"test_bench_{os.getpid()}"]
    load_segments(target, records, SEGMENTS // 2, workers=2)
    load_segments(target, records, SEGMENTS, workers=2)

    yield target

    target.drop()
    client.close()


def test_extended_load_has_every_segment_once(collection, records):

    assert loaded_segments(collection, records) == SEGMENTS
    assert collection.count_documents({}) == len(records) * SEGMENTS


def test_interrupted_load_is_completed(collection, records):

    last = records[-1].norad_id
    collection.delete_many({"norad_id": last, "_id": {"$gte": last * 10**6 + 5}})
    assert loaded_segments(collection, records) == 5

    load_segments(collection, records, SEGMENTS, workers=2)
    assert collection.count_documents({}) == len(records) * SEGMENTS


def test_every_index_returns_the_same_satellites(collection):

    request = next(r for r in load_requests() if r["expected_ids_reference"] and r["t0_s"] <= 300)

    for index, keys in INDEXES.items():
        use_index(collection, index)
        assert set(collection.index_information()) == {"_id_"} | ({index} if keys else set())
        assert run_request(collection, request)["satellites"] == request["expected_ids_reference"]


def test_writers_start_together_and_report_errors():

    n_documents, seconds = run_writers(3, lambda writer: lambda: writer)
    assert n_documents == 3
    assert seconds >= 0

    def failing(writer):

        if writer == 1:
            raise ValueError("no connection")

        return lambda: 1

    with pytest.raises(RuntimeError, match="no connection"):
        run_writers(3, failing)
