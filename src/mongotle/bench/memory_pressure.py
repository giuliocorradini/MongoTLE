"""memory_pressure.py

Latency of reads with a compact and with a bloated ``timefirst`` index when memory is scarce. The compact index is that
of the collection, built after the load. The bloated one belongs to a copy of the same documents, inserted by parallel
writers into a collection that already has the index, so that the keys arrive out of order and the pages split.

Three sets of 30 requests are timed (the telescope fields, the same fields spread over the whole history, the whole
sky) with smaller and smaller WiredTiger caches, set while the server runs. With the page cache of the kernel warm,
the server is restarted before each set and the repetitions that follow a warm-up are the measured ones. With ``--cold``
the sets are also measured after emptying both caches every time, which takes a privileged container. The
original cache size is restored at the end; the copy is kept and reused by the next run.

The collection must hold the longest history, 2162 segments per satellite: the spread fields need its 18 hours.

Example:
    python -m mongotle.bench.memory_pressure --collection history --cold
"""

import argparse
import logging
import statistics
from collections.abc import Callable
from functools import partial
from itertools import batched

from bson.raw_bson import RawBSONDocument
from pymongo import MongoClient
from pymongo.collection import Collection

from ..config import TIMEFIRST_INDEX_KEYS, TIMEFIRST_INDEX_NAME
from ..fetch import load_snapshot
from .dataset import BATCH_SIZE, SATELLITE_ID_STEP, use_index
from .environment import record_run, require_space, restart_mongo
from .mongo import admin_client, bench_db, checkpoint, counter_changes, index_counters, index_space, storage_stats
from .results import MIB, Results, markdown_table
from .workload import (
    SKY_SECONDS,
    load_requests,
    measure_request,
    request_observer,
    run_request,
    shift_request,
    sky_time,
    traverse_sky,
)
from .writers import run_writers

log = logging.getLogger(__name__)

COPIES = ("compact", "bloated")
WRITERS = 8
WARM_CACHES_MB = (2048, 512, 256)
COLD_CACHES_MB = (2048, 256)
REPETITIONS = 3

Workload = Callable[[Collection], list[float]]  # runs the 30 requests and returns their latencies in ms


def spread_requests(requests: list[dict]) -> list[dict]:
    """The telescope fields moved to instants spread over 18 hours, on whole minutes.

    The right ascension turns with the Earth by the same time shift, so that every field keeps its azimuth and
    elevation and stays above the horizon.
    """

    spread = []

    for number, request in enumerate(requests):
        start_s = 60 * round((900 + number * 2130) / 60)
        spread.append(shift_request(request, start_s - request["t0_s"]) | {"id": f"spread-{number:02d}"})

    return spread


def check_same_answer(answers: dict, request: str | int, satellites: list[int], collection: Collection) -> None:
    """Keep the first answer to a request and compare the following ones, of either collection, with it."""

    if satellites != answers.setdefault(request, satellites):
        raise RuntimeError(f"{collection.name}, request {request}: found {satellites}, previously {answers[request]}")


def time_fixed(requests: list[dict], collection: Collection) -> list[float]:
    """Telescope fields, checked against the expected satellites."""

    return [measure_request(collection, request)["total_ms"] for request in requests]


def time_spread(requests: list[dict], answers: dict, collection: Collection) -> list[float]:
    """Telescope fields spread over the history."""

    times_ms = []

    for request in requests:
        measured = run_request(collection, request)
        if not measured["timeout"]:
            check_same_answer(answers, request["id"], measured["satellites"], collection)

        times_ms.append(measured["total_ms"])

    return times_ms


def time_sky(answers: dict, collection: Collection) -> list[float]:
    """Every page of the whole sky at each instant."""

    observer = request_observer(load_requests()[0])
    times_ms = []

    for second in SKY_SECONDS:
        pages, page_times_ms = traverse_sky(collection, observer, sky_time(second))
        satellites = sorted(row["norad_id"] for page, _ in pages for row in page)
        check_same_answer(answers, second, satellites, collection)
        times_ms.append(sum(page_times_ms))

    return times_ms


def copy_satellites(source_name: str, target_name: str, satellites: list[int], writer: int) -> Callable[[], int]:
    """Prepare one writer, which copies the documents of its satellites one satellite after the other."""

    database = bench_db(admin_client())
    raw = database.codec_options.with_options(document_class=RawBSONDocument)
    source = database[source_name].with_options(codec_options=raw)
    target = database[target_name]

    def write() -> int:

        written = 0

        for norad_id in satellites[writer::WRITERS]:
            first_id = norad_id * SATELLITE_ID_STEP
            found = source.find({"_id": {"$gte": first_id, "$lt": first_id + SATELLITE_ID_STEP}}).sort("_id", 1)
            for batch in batched(found, BATCH_SIZE, strict=False):
                target.insert_many(batch, ordered=False)
                written += len(batch)

        return written

    return write


def build_bloated(client: MongoClient, source_name: str, target_name: str) -> None:
    """Copy the collection into one that already has the index, unless the copy is complete."""

    database = bench_db(client)
    source, target = database[source_name], database[target_name]
    n_documents = source.estimated_document_count()
    if target.estimated_document_count() == n_documents and TIMEFIRST_INDEX_NAME in target.index_information():
        log.info("%s: the copy is complete", target_name)

        return

    stats = storage_stats(source)
    require_space(stats["storageSize"] + stats["indexSizes"]["_id_"] + 3 * stats["indexSizes"][TIMEFIRST_INDEX_NAME])

    target.drop()
    target.create_index(TIMEFIRST_INDEX_KEYS, name=TIMEFIRST_INDEX_NAME)

    satellites = sorted(record.norad_id for record in load_snapshot())
    written, seconds = run_writers(WRITERS, partial(copy_satellites, source_name, target_name, satellites))
    copied = target.count_documents({})
    if written != n_documents or copied != n_documents:
        raise RuntimeError(f"{target_name}: {copied} documents after writing {written}, expected {n_documents}")

    log.info("%s: copied in %.0f s", target_name, seconds)


def cache_bytes(client: MongoClient) -> int:
    """Configured size of the WiredTiger cache."""

    return client.admin.command("serverStatus")["wiredTiger"]["cache"]["maximum bytes configured"]


def set_cache(client: MongoClient, size_mb: int) -> None:
    """Resize the WiredTiger cache of the running server and check that the new size is in force."""

    if cache_bytes(client) == size_mb * MIB:
        return

    client.admin.command("setParameter", 1, wiredTigerEngineRuntimeConfig=f"cache_size={size_mb}M")

    if (found := cache_bytes(client)) != size_mb * MIB:
        raise RuntimeError(f"WiredTiger cache of {found} bytes, expected {size_mb} MiB")


def restart(client: MongoClient, cache_mb: int, drop_page_cache: bool = False) -> MongoClient:
    """Restart the server, which forgets the cache size set at run time, and set it again."""

    client = restart_mongo(client, drop_page_cache=drop_page_cache)
    set_cache(client, cache_mb)

    return client


def measure_set(
    results: Results,
    client: MongoClient,
    collection_name: str,
    run_requests: Workload,
    **labels,
) -> None:
    """Run one set of requests and record its latencies and the index pages read into the WiredTiger cache."""

    collection = bench_db(client)[collection_name]
    before = index_counters(collection, TIMEFIRST_INDEX_NAME)
    times_ms = run_requests(collection)
    changes = counter_changes(index_counters(collection, TIMEFIRST_INDEX_NAME), before)

    row = {
        **labels,
        "p50_ms": statistics.median(times_ms),
        "index_pages": changes.get("cache.pages read into cache", 0),
        "latencies_ms": times_ms,
    }
    results.append("latency.jsonl", row)
    log.info("%s: p50 %.0f ms, %d index pages", " ".join(map(str, labels.values())), row["p50_ms"], row["index_pages"])


def run_warm_level(
    results: Results,
    client: MongoClient,
    cache_mb: int,
    collections: dict[str, str],
    order: tuple[str, ...],
    workloads: dict[str, Workload],
    repetitions: int,
) -> MongoClient:
    """One cache size with the page cache warm: for each collection a restart per set, a warm-up and the repetitions."""

    phases = [("warm-up", 0), *(("warm", number) for number in range(1, repetitions + 1))]

    for copy in order:
        labels = {"cache_mb": cache_mb, "index": copy}

        for name, workload in workloads.items():
            client = restart(client, cache_mb)
            measure_set(results, client, collections[copy], workload, **labels, workload=name, phase="after restart")

        for phase, number in phases:
            for name, workload in workloads.items():
                row = {**labels, "workload": name, "phase": phase, "repetition": number}
                measure_set(results, client, collections[copy], workload, **row)

    return client


def run_cold_level(
    results: Results,
    client: MongoClient,
    cache_mb: int,
    collections: dict[str, str],
    order: tuple[str, ...],
    workloads: dict[str, Workload],
    repetitions: int,
) -> MongoClient:
    """One cache size with both caches emptied before every set; the collections swap places at every repetition."""

    for number in range(1, repetitions + 1):
        for copy in order if number % 2 else order[::-1]:
            for name, workload in workloads.items():
                client = restart(client, cache_mb, drop_page_cache=True)
                labels = {"cache_mb": cache_mb, "index": copy, "workload": name, "phase": "cold", "repetition": number}
                measure_set(results, client, collections[copy], workload, **labels)

    return client


def table_cell(rows: list[dict], field: str, workload: str, phase: str, cache_mb: int) -> str:
    """Cell ``compact / bloated``: median over the repetitions."""

    values = []

    for copy in COPIES:
        found = [
            row[field]
            for row in rows
            if (row["index"], row["workload"], row["phase"], row["cache_mb"]) == (copy, workload, phase, cache_mb)
        ]

        if not found:
            return "-"

        values.append(f"{statistics.median(found):.0f}")

    return " / ".join(values)


def write_summary(results: Results, sizes: dict[str, dict]) -> None:
    """Write the index sizes, the latencies and the index pages read as Markdown tables."""

    rows = results.read("latency.jsonl")
    columns = [("warm", size) for size in WARM_CACHES_MB] + [("cold", size) for size in COLD_CACHES_MB]
    header = ["requests", *(f"{phase} {size} MiB" for phase, size in columns)]
    workloads = dict.fromkeys(row["workload"] for row in rows)

    def cells(field: str, workload: str) -> list[str]:
        return [table_cell(rows, field, workload, phase, size) for phase, size in columns]

    latencies = [
        [name, *cells("p50_ms", name), table_cell(rows, "index_pages", name, "cold", COLD_CACHES_MB[0])]
        for name in workloads
    ]
    size_rows = [
        [copy, *(f"{size[key] / MIB:.0f}" for key in ("index_bytes", "reusable_bytes", "used_bytes"))]
        for copy, size in sizes.items()
    ]
    results.write_text(
        "summary.md",
        "# Compact and bloated `timefirst` index with little memory",
        markdown_table(["index", "file MiB", "reusable MiB", "used MiB"], size_rows),
        "Latency in ms, compact / bloated: p50 of the 30 requests, median of the repetitions. "
        f"Pages: index pages read with cold caches and {COLD_CACHES_MB[0]} MiB.",
        markdown_table([*header, "pages"], latencies),
        "Index pages read into the WiredTiger cache by the 30 requests, compact / bloated.",
        markdown_table(header, [[name, *cells("index_pages", name)] for name in workloads]),
    )


def main(collection: str, repetitions: int, cold: bool) -> None:
    """Build the bloated copy if needed, measure every cache size and write the tables."""

    results = Results("memory_pressure")
    client = admin_client()
    record_run(client, results, collection=collection, repetitions=repetitions, cold=cold)

    collections = {"compact": collection, "bloated": f"{collection}_bloated"}
    database = bench_db(client)
    if not database[collection].estimated_document_count():
        raise RuntimeError(f"{collection} is empty: load it first")

    log.info("%s: %s", collection, use_index(database[collection], TIMEFIRST_INDEX_NAME))
    build_bloated(client, collection, collections["bloated"])
    checkpoint(client)
    sizes = {copy: index_space(database[name], TIMEFIRST_INDEX_NAME) for copy, name in collections.items()}

    results.path("latency.jsonl").unlink(missing_ok=True)
    requests = load_requests()
    answers = {"spread": {}, "sky": {}}
    workloads = {
        "fixed": partial(time_fixed, requests),
        "spread": partial(time_spread, spread_requests(requests), answers["spread"]),
        "whole sky": partial(time_sky, answers["sky"]),
    }

    original_mb = cache_bytes(client) // MIB
    levels = [(run_warm_level, size, number) for number, size in enumerate(WARM_CACHES_MB)]

    if cold:
        levels += [(run_cold_level, size, number) for number, size in enumerate(COLD_CACHES_MB)]

    try:
        for run_level, cache_mb, number in levels:
            order = COPIES[::-1] if number % 2 else COPIES  # the collection measured first alternates
            client = run_level(results, client, cache_mb, collections, order, workloads, repetitions)
    finally:
        set_cache(admin_client(), original_mb)  # a new client: a failed restart leaves the old one closed

    write_summary(results, sizes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compact and bloated index with little memory.")
    parser.add_argument("--collection", default="history", help="collection to query (default: %(default)s)")
    parser.add_argument("--repetitions", type=int, default=REPETITIONS, help="default: %(default)s")
    parser.add_argument("--cold", action="store_true", help="also empty the page cache, with a privileged container")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
