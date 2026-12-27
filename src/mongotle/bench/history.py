"""history.py

Latency of the telescope field query as the stored history grows, for five index configurations. The same 30 requests
fall in the first minutes of the history, so the answer never changes and only the amount of data does.

With the two compound indexes it also compares the two ways to write the condition on the time: repeated in every
branch of the ``$or``, or once outside of it. The two forms must return the same documents.

The measurements already in the output directory are not repeated: an interrupted run continues, and running a
finished benchmark again only writes the tables and the figure.

Example:
    python -m mongotle.bench.history --segments 63 313 541 1081 2162
"""

import argparse
import logging
import statistics

import matplotlib
from pymongo.collection import Collection

from ..config import SEGMENT_SECONDS, TIMEFIRST_INDEX_NAME
from ..fetch import load_snapshot
from .dataset import INDEXES, load_segments, use_index
from .environment import record_run
from .explain import explain_pipeline
from .mongo import admin_client, bench_db
from .results import MIB, Results, latency_summary, markdown_table
from .workload import WARMUP_REQUESTS, load_requests, measure_request, request_plan, run_request

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

log = logging.getLogger(__name__)

COLLECTION = "history"
SEGMENTS = [63, 313, 541, 1081, 2162]  # per satellite: from half an hour to 18 hours
MAX_TIMEOUTS = 1  # a configuration is sustainable if at least 29 requests out of 30 answer in time

FORMS = {"in the branches": True, "outside": False}  # position of the condition on the time
FORMS_INDEXES = ("prod", TIMEFIRST_INDEX_NAME)


def measure_latency(collection: Collection, index: str, segments: int, requests: list[dict], results: Results) -> None:
    """Time every request once, after the warm-up, until too many go beyond the time limit."""

    done = [row for row in results.read("latency.jsonl") if (row["index"], row["segments"]) == (index, segments)]
    timeouts = sum(row["timeout"] for row in done)
    if len(done) == len(requests) or timeouts > MAX_TIMEOUTS:
        return

    for request in requests[:WARMUP_REQUESTS]:
        run_request(collection, request)

    for request in requests[len(done) :]:
        measured = measure_request(collection, request)
        results.append("latency.jsonl", {"index": index, "segments": segments, **measured})
        timeouts += measured["timeout"]

        if timeouts > MAX_TIMEOUTS:
            log.warning("%s at %d segments: too many requests beyond the time limit", index, segments)

            return


def compare_forms(collection: Collection, index: str, segments: int, requests: list[dict], results: Results) -> None:
    """Explain and time every request with the two forms of the condition on the time."""

    done = {
        row["request"] for row in results.read("forms.jsonl") if (row["index"], row["segments"]) == (index, segments)
    }
    missing = [request for request in requests if request["id"] not in done]

    for request in missing[:WARMUP_REQUESTS]:
        run_request(collection, request, repeat_time_in_clauses=False)

    for request in missing:
        row = {"index": index, "segments": segments, "request": request["id"]}
        found = []

        for form, repeat in FORMS.items():
            latency = measure_request(collection, request, repeat)
            pipeline = request_plan(request, repeat).searches[0].pipeline
            explained = explain_pipeline(collection, pipeline)
            found.append(
                {document["_id"] for document in collection.aggregate([pipeline[0], {"$project": {"_id": 1}}])}
            )

            if request is requests[0]:
                results.write_json(f"plans/{segments}_{index}_{form.replace(' ', '_')}.json", explained["plan"])

            row[form] = {
                "total_ms": latency["total_ms"],
                **{key: explained[key] for key in ("keys_examined", "docs_examined", "returned", "time_bounded")},
            }

        if found[0] != found[1]:
            raise RuntimeError(f"{request['id']}: the two forms return different documents")

        results.append("forms.jsonl", row)


def unsustainable(results: Results) -> set[str]:
    """Indexes with too many requests beyond the time limit; they are not tried on a longer history."""

    timeouts = {}

    for row in results.read("latency.jsonl"):
        key = row["index"], row["segments"]
        timeouts[key] = timeouts.get(key, 0) + row["timeout"]

    return {index for (index, _), n in timeouts.items() if n > MAX_TIMEOUTS}


def summarize(results: Results) -> dict[str, dict[int, dict]]:
    """Latency summary per index and history length."""

    rows = results.read("latency.jsonl")
    summary = {index: {} for index in INDEXES}

    for index, segments in sorted({(row["index"], row["segments"]) for row in rows}):
        selected = [row for row in rows if (row["index"], row["segments"]) == (index, segments)]

        if sum(row["timeout"] for row in selected) <= MAX_TIMEOUTS:
            summary[index][segments] = latency_summary([row["total_ms"] for row in selected]) | {
                "db_p50_ms": statistics.median(row["db_ms"] for row in selected if not row["timeout"])
            }

    return summary


def write_tables(results: Results) -> None:
    """Write the latency, the index sizes and the comparison of the two forms as Markdown tables."""

    summary = summarize(results)
    volumes = sorted({segments for by_segments in summary.values() for segments in by_segments})
    hours = [f"{segments * SEGMENT_SECONDS / 3600:.1f} h" for segments in volumes]

    def latency(cell: dict | None) -> str:
        return f"{cell['p50_ms']:.0f} / {cell['p95_ms']:.0f}" if cell else "-"

    def database(cell: dict | None) -> str:
        return f"{cell['db_p50_ms']:.0f}" if cell else "-"

    indexes = markdown_table(
        ["index", "segments", "documents", "index MiB", "build s"],
        [
            [
                row["index"],
                row["segments"],
                row["documents"],
                f"{row['index_bytes'] / MIB:.0f}",
                f"{row['index_build_s']:.0f}",
            ]
            for row in results.read("indexes.jsonl")
            if row["index_build_s"] is not None
        ],
    )
    forms = []
    rows = results.read("forms.jsonl")
    for index, segments in sorted({(row["index"], row["segments"]) for row in rows}):
        for form in FORMS:
            selected = [row[form] for row in rows if (row["index"], row["segments"]) == (index, segments)]
            means = [
                statistics.mean(row[key] for row in selected) for key in ("keys_examined", "docs_examined", "returned")
            ]
            p50 = statistics.median(row["total_ms"] for row in selected)
            forms.append([index, segments, form, *(f"{mean:.0f}" for mean in means), f"{p50:.0f}"])

    results.write_text(
        "summary.md",
        "# Telescope field on a growing history",
        "Latency p50 / p95 in ms, from the plan to the end of the refinement.",
        markdown_table(["index", *hours], [[i, *(latency(s.get(v)) for v in volumes)] for i, s in summary.items()]),
        "Part of the p50 spent waiting for the database, in ms.",
        markdown_table(["index", *hours], [[i, *(database(s.get(v)) for v in volumes)] for i, s in summary.items()]),
        "Indexes.",
        indexes,
        "Condition on the time in every branch of the `$or` or once outside: means over the requests, latency p50.",
        markdown_table(["index", "segments", "time", "keys examined", "docs examined", "returned", "ms"], forms),
    )


def plot_latency(results: Results) -> None:
    """Plot the median latency against the number of documents, on logarithmic axes."""

    documents = {row["segments"]: row["documents"] for row in results.read("indexes.jsonl")}
    figure, axes = plt.subplots(figsize=(6, 4))

    for (index, by_segments), marker in zip(summarize(results).items(), "os^Dv", strict=True):
        points = sorted(by_segments.items())
        axes.loglog(
            [documents[segments] / 1e6 for segments, _ in points],
            [cell["p50_ms"] for _, cell in points],
            marker=marker,
            label=index,
        )

    axes.set_xlabel("documents (millions)")
    axes.set_ylabel("latency p50 (ms)")
    axes.grid(which="both", alpha=0.3)
    axes.legend()

    figure.savefig(results.path("latency.png"), dpi=200, bbox_inches="tight")
    plt.close(figure)


def main(segments: list[int], workers: int | None) -> None:
    """Measure every index at every history length, then write the tables and the figure."""

    results = Results("history")
    client = admin_client()
    record_run(client, results, segments=segments, workers=workers)

    collection = bench_db(client)[COLLECTION]
    records, requests = load_snapshot(), load_requests()

    for volume in sorted(segments):
        done = {(row["index"], row["segments"]) for row in results.read("completed.jsonl")}
        missing = [i for i in INDEXES if (i, volume) not in done and i not in unsustainable(results)]

        if not missing:
            continue

        load_segments(collection, records, volume, workers)

        for index in missing:
            results.append("indexes.jsonl", {"index": index, "segments": volume, **use_index(collection, index)})
            log.info("%d segments, index %s", volume, index)
            measure_latency(collection, index, volume, requests, results)

            if index in FORMS_INDEXES:
                compare_forms(collection, index, volume, requests, results)

            results.append("completed.jsonl", {"index": index, "segments": volume})

    write_tables(results)
    plot_latency(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Latency of the telescope field query on a growing history.")
    parser.add_argument(
        "--segments", type=int, nargs="+", default=SEGMENTS, help="30 s segments per satellite (default: %(default)s)"
    )
    parser.add_argument("--workers", type=int, help="parallel processes (default: one per CPU)")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
