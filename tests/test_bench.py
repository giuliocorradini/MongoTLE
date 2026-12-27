"""test_bench.py

Parts shared by the benchmarks. No database is required.
"""

from datetime import timedelta

import bson
import pytest

from mongotle.bench import bson_files
from mongotle.bench.dataset import dataset_window, documents_with_id, segment_time
from mongotle.bench.explain import time_is_bounded
from mongotle.bench.results import latency_summary, markdown_table
from mongotle.bench.workload import load_requests, request_plan
from mongotle.fetch import load_snapshot


def test_integer_id_is_made_of_satellite_and_segment():

    record = load_snapshot()[0]
    window = dataset_window(10, 13)
    documents = list(documents_with_id(record, window, window.times()))

    assert [document["_id"] for document in documents] == [record.norad_id * 10**6 + n for n in (10, 11, 12)]
    assert documents[0]["seg_start"] == segment_time(10)


def test_bson_file_round_trip(tmp_path, monkeypatch):

    monkeypatch.setattr(bson_files, "READ_SIZE", 1000)  # documents are cut at the end of a block
    documents = [{"_id": n, "x": "a" * (n % 7)} for n in range(2503)]
    path = tmp_path / "documents.bson"
    path.write_bytes(b"".join(bson.encode(document) for document in documents))

    assert [bson.decode(raw.raw) for raw in bson_files.read_bson(path)] == documents


def test_truncated_bson_file_is_rejected(tmp_path):

    path = tmp_path / "documents.bson"
    path.write_bytes(bson.encode({"a": 1})[:-2])

    with pytest.raises(ValueError, match="truncated"):
        list(bson_files.read_bson(path))


def test_requests_are_30_with_15_non_empty_answers():

    requests = load_requests()
    assert len({request["id"] for request in requests}) == 30
    assert sum(bool(request["expected_ids_reference"]) for request in requests) == 15


def test_time_condition_in_the_branches_or_outside():

    request = load_requests()[0]
    inside = request_plan(request).searches[0].pipeline[0]["$match"]
    outside = request_plan(request, repeat_time_in_clauses=False).searches[0].pipeline[0]["$match"]

    assert list(inside) == ["$or"]
    assert len(inside["$or"]) == 12

    condition = outside["seg_start"]
    assert all(branch["seg_start"] == condition for branch in inside["$or"])
    assert condition["$lt"] - condition["$gte"] == timedelta(seconds=request["window_s"] + 30)


def test_time_is_bounded():

    def scan(bounds):
        return {"stage": "FETCH", "inputStage": {"stage": "IXSCAN", "indexBounds": {"seg_start": bounds}}}

    assert time_is_bounded(scan(["[new Date(0), new Date(1)]"]))
    assert not time_is_bounded(scan(["[MinKey, MaxKey]"]))
    assert not time_is_bounded({"stage": "COLLSCAN"})


def test_latency_summary_uses_the_nearest_rank():

    summary = latency_summary([float(value) for value in range(30, 0, -1)])
    assert summary == {"n": 30, "p50_ms": 15.5, "p95_ms": 29.0, "min_ms": 1.0, "max_ms": 30.0}


def test_markdown_table():
    assert markdown_table(["a", "b"], [[1, "x"]]) == "| a | b |\n| --- | --- |\n| 1 | x |"
