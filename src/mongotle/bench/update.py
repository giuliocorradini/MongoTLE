"""update.py

How to refresh the materialized view when a new TLE set arrives, and what readers see meanwhile. The update replaces
the second half of the window with segments computed from newer elements and removes the oldest third.

For every repetition and strategy (``naive``, ``ttl``, ``collection``, ``inplace``) the view is restored, two reader
processes query it, and after a pause one writer applies the update. Measured: duration of the update, inconsistent
and interrupted queries, latency of the readers before, during and after, size of the collection and of its index.
The view left by every update is verified.

The runs already in the output directory are not repeated.

Example:
    python -m mongotle.bench.update --strategies naive ttl collection inplace --repetitions 2
"""

import argparse
import json
import logging
import shutil
import statistics
import time
from pathlib import Path

from pymongo import MongoClient
from pymongo.collection import Collection

from ..config import TIMEFIRST_INDEX_NAME
from .environment import record_run, require_space
from .mongo import admin_client, bench_db, checkpoint, storage_stats
from .results import MIB, Results, latency_summary, markdown_table
from .update_data import DocumentSets, generate_sets, load_view, verify_view
from .update_readers import KINDS, concurrent_readers, expected_answers, reader_requests
from .update_strategies import NEXT_COLLECTION, STRATEGIES, add_ttl_index

log = logging.getLogger(__name__)

VIEW = "update_view"
READERS = 2
REPETITIONS = 2
PAUSE_S = 45.0  # of the readers alone, before and after the update
PHASES = ("before", "update", "after")
BYTES_PER_DOCUMENT = 1200  # space on disk needed by a run, per document of the view


def view_sizes(view: Collection) -> dict:
    """Size of the data file of the view and of its index."""

    stats = storage_stats(view)
    return {"storage_bytes": stats["storageSize"], "timefirst_bytes": stats["indexSizes"][TIMEFIRST_INDEX_NAME]}


def summarize_answers(answers: list[dict]) -> dict:
    """Latency, inconsistent and interrupted queries of the answers of one phase."""

    received = [answer for answer in answers if "error" not in answer]

    if not received:
        raise RuntimeError("no answer from the readers in a phase: use a longer pause or more satellites")

    latency = latency_summary([answer["ms"] for answer in received])
    return {
        "answers": len(received),
        "errors": len(answers) - len(received),
        "p50_ms": latency["p50_ms"],
        "p95_ms": latency["p95_ms"],
        "inconsistent": sum(any(answer[kind] for kind in KINDS) for answer in received),
        **{kind: sum(answer[kind] for answer in received) for kind in KINDS},
    }


def summarize_phases(paths: list[Path], starts: list[float]) -> dict:
    """Summary per phase of the answers of the readers; a query belongs to the phase in which it started."""

    answers = [json.loads(line) for path in paths for line in path.read_text().splitlines()]
    return {
        phase: summarize_answers([answer for answer in answers if begin <= answer["t"] < end])
        for phase, begin, end in zip(PHASES, starts, starts[1:], strict=False)
    }


def run_update(
    client: MongoClient,
    strategy: str,
    sets: DocumentSets,
    requests: list[dict],
    expected: tuple[dict, dict],
    pause: float,
    paths: list[Path],
) -> dict:
    """Restore the view, update it under the readers and return the measurements."""

    require_space(BYTES_PER_DOCUMENT * sets.counts["base"])
    view = bench_db(client)[VIEW]
    checkpoint(client, 0)
    load_view(view, sets.parts("base"), sets.counts["base"])

    if strategy == "ttl":
        add_ttl_index(view)

    checkpoint(client, 5)

    for request in requests:  # warm-up
        list(view.aggregate(request["pipeline"]))

    before = view_sizes(view)

    with concurrent_readers(VIEW, requests, expected, paths):
        starts = [time.time()]
        time.sleep(pause)
        starts.append(time.time())

        started = time.perf_counter()
        details = STRATEGIES[strategy](view, sets)
        update_s = time.perf_counter() - started

        starts.append(time.time())
        time.sleep(pause)
        starts.append(time.time())

    checkpoint(client, 2)
    after = view_sizes(view)
    verify_view(view, sets, expires_further=strategy == "ttl")

    return {
        "update_s": update_s,
        **details,
        "size_before": before,
        "size_after": after,
        "readers": summarize_phases(paths, starts),
    }


def measure(client: MongoClient, results: Results, missing: list[tuple], limit: int | None, pause: float) -> None:
    """Generate the documents and run the missing updates; the files and the collections are removed at the end."""

    database = bench_db(client)
    directory = results.path("documents")
    try:
        sets = generate_sets(directory, limit)
        results.write_json("documents.json", {"updated_satellites": len(sets.updated_ids), **sets.counts})
        requests = reader_requests()
        answers = []

        for name in ("base", "final"):
            load_view(database[VIEW], sets.parts(name), sets.counts[name])
            answers.append(expected_answers(database[VIEW], requests))

        results.path("readers").mkdir(exist_ok=True)

        for strategy, repetition in missing:
            log.info("%s, repetition %d", strategy, repetition)
            paths = [results.path(f"readers/{strategy}_r{repetition}_{reader}.jsonl") for reader in range(READERS)]
            row = run_update(client, strategy, sets, requests, tuple(answers), pause, paths)
            results.append("updates.jsonl", {"strategy": strategy, "repetition": repetition, **row})

            during = row["readers"]["update"]
            log.info(
                "%s: %.1f s, %d of %d answers inconsistent",
                strategy,
                row["update_s"],
                during["inconsistent"],
                during["answers"],
            )
    finally:
        shutil.rmtree(directory, ignore_errors=True)

        for name in (VIEW, NEXT_COLLECTION):
            database.drop_collection(name)


def consistency_row(strategy: str, runs: list[dict]) -> list:
    """Shares of inconsistent answers during the update, and the queries that failed or were wrong outside it."""

    shares = {
        kind: statistics.median(run["readers"]["update"][kind] / run["readers"]["update"]["answers"] for run in runs)
        for kind in ("inconsistent", *KINDS)
    }
    prevailing = max(KINDS, key=shares.get) if shares["inconsistent"] else "-"
    interrupted = [sum(run["readers"][phase]["errors"] for phase in PHASES) for run in runs]
    outside = sum(run["readers"][phase]["inconsistent"] for run in runs for phase in ("before", "after"))
    return [
        strategy,
        *(f"{100 * share:.1f}%" for share in shares.values()),
        prevailing,
        ", ".join(map(str, interrupted)),
        outside,
    ]


def size_row(strategy: str, runs: list[dict]) -> list:
    """Median sizes before and after the update."""

    return [
        strategy,
        *(
            f"{statistics.median(run[when][size] for run in runs) / MIB:.0f}"
            for size in ("storage_bytes", "timefirst_bytes")
            for when in ("size_before", "size_after")
        ),
    ]


def latency_row(strategy: str, runs: list[dict]) -> list:
    """Median over the repetitions of the p50 and p95 of every phase."""

    return [
        strategy,
        *(
            " / ".join(
                f"{statistics.median(run['readers'][phase][key] for run in runs):.1f}" for key in ("p50_ms", "p95_ms")
            )
            for phase in PHASES
        ),
    ]


def write_summary(results: Results) -> None:
    """Write the tables of all the repetitions as Markdown."""

    rows = results.read("updates.jsonl")
    by_strategy = {name: [row for row in rows if row["strategy"] == name] for name in STRATEGIES}
    by_strategy = {name: runs for name, runs in by_strategy.items() if runs}
    documents = json.loads(results.path("documents.json").read_text())

    durations = [
        [
            name,
            len(runs),
            ", ".join(f"{run['update_s']:.1f}" for run in runs),
            f"{statistics.median(run['update_s'] for run in runs):.1f}",
        ]
        for name, runs in by_strategy.items()
    ]

    results.write_text(
        "summary.md",
        "# Update of the view with a new TLE set",
        f"View of {documents['base']} documents; {documents['updated_satellites']} satellites have a newer TLE. "
        f"{documents['new']} new segments, {documents['expired']} expired, {documents['final']} documents at the end.",
        "Duration of the update.",
        markdown_table(["strategy", "repetitions", "each (s)", "median (s)"], durations),
        "Answers during the update, as shares (median over the repetitions; an answer can be of several kinds). "
        "Interrupted queries are listed per repetition; the last column counts the inconsistent answers before "
        "and after the update.",
        markdown_table(
            ["strategy", "inconsistent", *KINDS, "prevailing", "interrupted queries", "inconsistent outside"],
            [consistency_row(name, runs) for name, runs in by_strategy.items()],
        ),
        "Size in MiB (median).",
        markdown_table(
            ["strategy", "storage before", "storage after", "timefirst before", "timefirst after"],
            [size_row(name, runs) for name, runs in by_strategy.items()],
        ),
        "Latency of the readers in ms, p50 / p95 (median over the repetitions). The answers of the expiring requests "
        "become empty with the update, so before and after are not the same work.",
        markdown_table(["strategy", *PHASES], [latency_row(name, runs) for name, runs in by_strategy.items()]),
    )


def main(strategies: list[str], repetitions: int, limit: int | None, pause: float) -> None:
    """Run the updates that are not in the output directory, then write the tables."""

    results = Results("update")
    client = admin_client()
    record_run(client, results, strategies=strategies, repetitions=repetitions, limit=limit, pause=pause)

    done = {(row["strategy"], row["repetition"]) for row in results.read("updates.jsonl")}
    missing = [
        (strategy, repetition)
        for repetition in range(1, repetitions + 1)
        for strategy in strategies
        if (strategy, repetition) not in done
    ]

    if missing:
        measure(client, results, missing, limit, pause)

    write_summary(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Update of the view with a new TLE set, under concurrent readers.")
    parser.add_argument("--strategies", nargs="+", choices=STRATEGIES, default=list(STRATEGIES), help="default: all")
    parser.add_argument("--repetitions", type=int, default=REPETITIONS, help="default: %(default)s")
    parser.add_argument("--limit", type=int, help="use only the first satellites (default: all)")
    parser.add_argument(
        "--pause", type=float, default=PAUSE_S, help="seconds of the readers alone (default: %(default)g)"
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
