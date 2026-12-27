"""accessory.py

Plans and latency of the two queries that do not depend on the observer: the track of one satellite for one hour and
the number of segments per altitude tier in one hour. Each is run without an index and with those made for it, which
are dropped at the end.

Example:
    python -m mongotle.bench.accessory --collection history_313
"""

import argparse
import logging
import time
from collections.abc import Callable
from datetime import timedelta

import numpy as np
from pymongo.collection import Collection

from ..config import SEGMENT_SECONDS
from ..fetch import load_snapshot
from ..query.pipelines import TRACK_FIELDS, tier_counts_pipeline, track_filter
from ..query.tier_counts import count_by_tier
from ..query.track import find_track
from .dataset import loaded_segments, segment_time
from .environment import record_run
from .explain import explain_command, explain_pipeline
from .mongo import admin_client, bench_db
from .results import Results, latency_summary, markdown_table
from .workload import WARMUP_REQUESTS

log = logging.getLogger(__name__)

SEED = 20261129
REPETITIONS = 30
REPETITIONS_WITHOUT_INDEX = 5  # at most: each reads the whole collection
HOUR_SEGMENTS = round(3600 / SEGMENT_SECONDS)

WITHOUT_INDEX = {"$natural": 1}
INDEXES = {
    "satellite_time": [("norad_id", 1), ("seg_start", 1)],
    "time": [("seg_start", 1)],
    "time_tier": [("seg_start", 1), ("tier", 1)],
}

Query = Callable[[int, str | dict], list[dict]]  # repetition, index to use


def time_query(query: Query, hint: str | dict, repetitions: int, warmup: int) -> list[float]:
    """Latencies in ms of the repetitions that follow the warm-up."""

    for _ in range(warmup):
        query(0, hint)

    times_ms = []

    for repetition in range(repetitions):
        started = time.perf_counter()
        query(repetition, hint)
        times_ms.append((time.perf_counter() - started) * 1000)

    return times_ms


def random_hours(n_segments: int, satellites: list[int], repetitions: int) -> tuple[list[tuple], list[tuple]]:
    """Arguments of the repetitions: a satellite and a random hour, and hours evenly spaced over the history."""

    hour = timedelta(hours=1)
    last_start = n_segments - HOUR_SEGMENTS

    chosen = np.random.default_rng([SEED, 6]).choice(sorted(satellites), size=repetitions, replace=False).tolist()
    random_starts = np.random.default_rng([SEED, 7]).integers(0, last_start + 1, size=repetitions).tolist()
    tracks = [
        (satellite, segment_time(start), segment_time(start) + hour)
        for satellite, start in zip(chosen, random_starts, strict=True)
    ]

    spaced_starts = np.linspace(0, last_start, repetitions).astype(int).tolist()

    return tracks, [(segment_time(start), segment_time(start) + hour) for start in spaced_starts]


def measure(collection: Collection, tracks: list[tuple], hours: list[tuple]) -> list[dict]:
    """Explain and time every pair of query and index."""

    def track(repetition: int, hint: str | dict) -> list[dict]:
        return find_track(collection, *tracks[repetition], hint=hint)

    def counts(repetition: int, hint: str | dict) -> list[dict]:
        return count_by_tier(collection, *hours[repetition], hint=hint)

    def explain_track(hint: str | dict) -> dict:

        command = {"find": collection.name, "filter": track_filter(*tracks[0]), "projection": TRACK_FIELDS}
        return explain_command(collection, {**command, "sort": {"seg_start": 1}, "hint": hint})

    def explain_counts(hint: str | dict) -> dict:
        return explain_pipeline(collection, tier_counts_pipeline(*hours[len(hours) // 2]), hint=hint)

    cases = [
        ("track of a satellite", track, explain_track, WITHOUT_INDEX),
        ("track of a satellite", track, explain_track, "satellite_time"),
        ("segments per tier", counts, explain_counts, WITHOUT_INDEX),
        ("segments per tier", counts, explain_counts, "time"),
        ("segments per tier", counts, explain_counts, "time_tier"),
    ]
    rows = []

    for name, query, explain, hint in cases:
        scan = hint is WITHOUT_INDEX

        if not scan:
            collection.create_index(INDEXES[hint], name=hint)

        repetitions = min(len(tracks), REPETITIONS_WITHOUT_INDEX) if scan else len(tracks)
        times_ms = time_query(query, hint, repetitions, warmup=1 if scan else WARMUP_REQUESTS)
        row = {"query": name, "index": "none" if scan else hint, **latency_summary(times_ms), **explain(hint)}
        log.info("%s, index %s: %.0f ms", row["query"], row["index"], row["p50_ms"])
        rows.append(row)

    return rows


def write_table(results: Results, rows: list[dict]) -> None:
    """Write the plans and the latencies as a Markdown table."""

    lines = [
        [
            *(row["query"], row["index"], " ← ".join(row["stages"])),
            *(row["keys_examined"], row["docs_examined"], row["returned"]),
            *(f"{row['p50_ms']:.0f}", f"{row['p95_ms']:.0f}", row["n"]),
        ]
        for row in rows
    ]
    header = ["query", "index", "plan", "keys examined", "docs examined", "returned", "p50 (ms)", "p95", "repetitions"]
    results.write_text("summary.md", "# Track of a satellite and segments per tier", markdown_table(header, lines))


def main(collection: str, repetitions: int) -> None:
    """Measure the two queries, then drop the indexes."""

    results = Results("accessory")
    client = admin_client()
    record_run(client, results, collection=collection, repetitions=repetitions)

    target = bench_db(client)[collection]
    records = load_snapshot()
    satellites = [record.norad_id for record in records]
    tracks, hours = random_hours(loaded_segments(target, records), satellites, repetitions)
    try:
        rows = measure(target, tracks, hours)
    finally:
        for index in set(INDEXES) & set(target.index_information()):
            target.drop_index(index)

    results.write_json("latency.json", rows)
    write_table(results, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Track of a satellite and segments per altitude tier.")
    parser.add_argument("--collection", default="history_313", help="collection to query (default: %(default)s)")
    parser.add_argument(
        "--repetitions",
        type=int,
        default=REPETITIONS,
        help=f"default: %(default)s (without an index at most {REPETITIONS_WITHOUT_INDEX})",
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
