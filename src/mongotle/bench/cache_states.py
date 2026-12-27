"""cache_states.py

Latency of the first request after emptying the caches: with every cache warm, with the WiredTiger cache empty and,
only with ``--cold``, with the page cache of the kernel empty too.

MongoDB is restarted before every measurement. ``--cold`` runs a privileged container to empty the page cache.

Example:
    python -m mongotle.bench.cache_states --collections history_313 history --cold
"""

import argparse
import logging
import statistics

from pymongo import MongoClient

from ..config import TIMEFIRST_INDEX_NAME
from .dataset import use_index
from .environment import record_run, restart_mongo
from .mongo import admin_client, bench_db, server_counters
from .results import MIB, Results, latency_summary, markdown_table
from .workload import WARMUP_REQUESTS, load_requests, measure_request, run_request

log = logging.getLogger(__name__)

REPETITIONS = 10  # restarts per state
REQUEST_STEP = 7  # the measured request changes at every restart
WARM, WIREDTIGER_EMPTY, ALL_EMPTY = "warm", "WiredTiger cache empty", "all caches empty"


def bytes_read(client: MongoClient) -> int:
    """Bytes read into the WiredTiger cache since the start of MongoDB."""

    return server_counters(client)["cache.bytes read into cache"]


def measure_state(client: MongoClient, name: str, state: str, repetition: int) -> tuple[MongoClient, dict]:
    """Restart MongoDB, bring the caches to ``state`` and time one request; return the new client and the row."""

    requests = load_requests()
    chosen = repetition * REQUEST_STEP % len(requests)
    client = restart_mongo(client, drop_page_cache=state == ALL_EMPTY)
    collection = bench_db(client)[name]

    if state == WARM:
        for other in range(1, WARMUP_REQUESTS + 1):
            run_request(collection, requests[(chosen + other) % len(requests)])

    before = bytes_read(client)
    row = measure_request(collection, requests[chosen])
    return client, {"collection": name, "state": state, "bytes_read": bytes_read(client) - before, **row}


def write_table(results: Results) -> None:
    """Write the latencies as a Markdown table."""

    rows = results.read("latency.jsonl")
    lines = []

    for name, state in dict.fromkeys((row["collection"], row["state"]) for row in rows):
        selected = [row for row in rows if (row["collection"], row["state"]) == (name, state)]
        latency = latency_summary([row["total_ms"] for row in selected])
        read = statistics.median(row["bytes_read"] for row in selected) / MIB
        lines.append([name, state, *(f"{latency[k]:.0f}" for k in ("p50_ms", "min_ms", "max_ms")), f"{read:.1f}"])

    header = ["collection", "caches", "p50 (ms)", "min", "max", "MiB read into the WiredTiger cache"]
    results.write_text("summary.md", "# First request and state of the caches", markdown_table(header, lines))


def main(collections: list[str], repetitions: int, cold: bool) -> None:
    """Measure every state on every collection."""

    results = Results("cache_states")
    client = admin_client()
    record_run(client, results, collections=collections, repetitions=repetitions, cold=cold)

    results.path("latency.jsonl").unlink(missing_ok=True)
    states = [ALL_EMPTY] * cold + [WIREDTIGER_EMPTY, WARM]

    for name in collections:
        use_index(bench_db(client)[name], TIMEFIRST_INDEX_NAME)

        for state in states:
            for repetition in range(repetitions):
                client, row = measure_state(client, name, state, repetition)
                results.append("latency.jsonl", row)
                log.info("%s, %s: %.0f ms", name, state, row["total_ms"])

    write_table(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Latency of the first request after emptying the caches.")
    parser.add_argument(
        "--collections",
        nargs="+",
        default=["history_313", "history"],
        help="collections to query (default: %(default)s)",
    )
    parser.add_argument("--repetitions", type=int, default=REPETITIONS, help="default: %(default)s")
    parser.add_argument("--cold", action="store_true", help="also empty the page cache, with a privileged container")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
