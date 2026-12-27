"""index_fill.py

Space used by the ``timefirst`` index when it is built after the load ("after") and when it exists before the first
insert ("before"), with the time of both ways. The documents are read from a BSON file written in advance and loaded
by one writer; on the largest number of segments also by 8 writers in parallel. The order is reversed at
every second repetition.

Example:
    python -m mongotle.bench.index_fill --segments 63 313
"""

import argparse
import logging
import statistics
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from pymongo import MongoClient
from pymongo.collection import Collection

from ..config import TIMEFIRST_INDEX_KEYS, TIMEFIRST_INDEX_NAME
from ..fetch import load_snapshot
from .bson_files import insert_file, write_bson
from .dataset import BYTES_PER_DOCUMENT
from .environment import record_run, require_space
from .mongo import (
    admin_client,
    bench_db,
    checkpoint,
    counter_changes,
    index_counters,
    index_space,
    storage_stats,
)
from .results import MIB, Results, markdown_table
from .writers import run_writers

log = logging.getLogger(__name__)

COLLECTION = "index_fill"
SEGMENTS = [63, 313]  # per satellite
REPETITIONS = 2
VARIANTS = ("after", "before")  # when the index is built, relative to the load
WRITERS = 8


def writer_insert(path: Path, writer: int) -> Callable[[], int]:
    """Connect one of the parallel writers and return its part of the load."""

    collection = bench_db(admin_client())[COLLECTION]
    return partial(insert_file, collection, path, writer, WRITERS)


def load(collection: Collection, path: Path, writers: int) -> tuple[int, float]:
    """Load the file and return the number of documents and the seconds."""

    if writers > 1:
        return run_writers(writers, partial(writer_insert, path))

    started = time.perf_counter()
    n_documents = insert_file(collection, path)
    return n_documents, time.perf_counter() - started


def create_index(collection: Collection) -> float:
    """Create the index and return the seconds it took."""

    started = time.perf_counter()
    collection.create_index(TIMEFIRST_INDEX_KEYS, name=TIMEFIRST_INDEX_NAME)

    return time.perf_counter() - started


def run_once(client: MongoClient, path: Path, variant: str, writers: int, expected: int) -> dict:
    """Load an empty collection, with the index built before or after, and measure times and space."""

    db = bench_db(client)
    collection = db[COLLECTION]

    collection.drop()
    db.create_collection(COLLECTION)
    checkpoint(client)

    try:
        counters_before = {}

        if variant == "before":
            create_index(collection)
            counters_before = index_counters(collection, TIMEFIRST_INDEX_NAME)

        documents, load_s = load(collection, path, writers)
        build_s = 0.0

        if variant == "after":
            checkpoint(client)
            build_s = create_index(collection)

        checkpoint(client)
        space = index_space(collection, TIMEFIRST_INDEX_NAME)
        changes = counter_changes(index_counters(collection, TIMEFIRST_INDEX_NAME), counters_before)
        id_index_bytes = storage_stats(collection)["indexSizes"]["_id_"]
        found = collection.estimated_document_count()
        if not documents == found == expected:
            raise RuntimeError(f"wrote {documents} documents and found {found}, expected {expected}")

        keys = db.command("validate", COLLECTION)["keysPerIndex"][TIMEFIRST_INDEX_NAME]
    finally:
        collection.drop()

    return {
        "documents": documents,
        "load_s": load_s,
        "build_s": build_s,
        "total_s": load_s + build_s,
        **space,
        "keys": keys,
        "used_bytes_per_key": space["used_bytes"] / keys,
        "id_index_bytes": id_index_bytes,
        "index_changes": changes,
    }


def write_table(results: Results) -> None:
    """Write the medians of the repetitions as a Markdown table."""

    rows = results.read("builds.jsonl")
    lines = []

    for segments, writers, variant in sorted({(r["segments"], r["writers"], r["variant"]) for r in rows}):
        selected = [r for r in rows if (r["segments"], r["writers"], r["variant"]) == (segments, writers, variant)]
        median = {
            key: statistics.median(r[key] for r in selected)
            for key, value in selected[0].items()
            if isinstance(value, (int, float))
        }
        lines.append(
            [
                *(segments, variant, writers),
                *(f"{median[key]:.1f}" for key in ("load_s", "build_s", "total_s")),
                *(f"{median[key] / MIB:.1f}" for key in ("index_bytes", "reusable_bytes", "used_bytes")),
                f"{median['used_bytes_per_key']:.1f}",
                f"{median['id_index_bytes'] / MIB:.1f}",
            ]
        )

    header = ["segments", "index built", "writers", "load s", "build s", "total s"]
    header += ["file MiB", "reusable MiB", "used MiB", "used bytes per key", "`_id_` MiB"]
    results.write_text(
        "summary.md",
        f"# `{TIMEFIRST_INDEX_NAME}` index built after or before the load",
        "Medians of the repetitions.",
        markdown_table(header, lines),
    )


def main(segments: list[int], repetitions: int) -> None:
    """Run every combination for every number of segments, then write the table."""

    results = Results("index_fill")
    client = admin_client()
    record_run(client, results, segments=segments, repetitions=repetitions)

    results.path("builds.jsonl").unlink(missing_ok=True)
    records = load_snapshot()

    for n_segments in sorted(segments):
        expected = len(records) * n_segments
        require_space(2 * BYTES_PER_DOCUMENT * expected)  # the file and the collection
        writer_counts = (1, WRITERS) if n_segments == max(segments) else (1,)
        combinations = [(variant, writers) for writers in writer_counts for variant in VARIANTS]

        with TemporaryDirectory(dir=results.directory) as directory:
            path = Path(directory) / "documents.bson"
            log.info("writing the documents of %d segments", n_segments)
            write_bson(path, records, n_segments)

            for repetition in range(1, repetitions + 1):
                for variant, writers in combinations if repetition % 2 else combinations[::-1]:
                    case = {"segments": n_segments, "variant": variant, "writers": writers, "repetition": repetition}
                    row = case | run_once(client, path, variant, writers, expected)
                    results.append("builds.jsonl", row)
                    log.info("%s: load %.1f s, build %.1f s", case, row["load_s"], row["build_s"])

    write_table(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Index built after or before the load.")
    parser.add_argument(
        "--segments", type=int, nargs="+", default=SEGMENTS, help="30 s segments per satellite (default: %(default)s)"
    )
    parser.add_argument("--repetitions", type=int, default=REPETITIONS, help="default: %(default)s")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
