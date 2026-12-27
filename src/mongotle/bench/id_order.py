"""id_order.py

Cost of the choice of ``_id``, integer or ObjectId, on the inserts and on the ``_id_`` index. ObjectIds arrive almost
in increasing order, so they are appended at the end of the index. The integer ``_id`` is grouped by satellite: when
several satellites are written together, or the history of every satellite is extended, keys fall in the middle.

Two scenarios, both with unordered batches of 1000 documents and no secondary index, on the same documents:

* load from scratch, for every number of segments;
* extension of a history: a base with the first half of the largest number of segments is loaded without timing it,
  then the second half is inserted and timed.

The inserts are made by one writer, in satellite order or in the order in which 8 writers would interleave their
batches, and by 8 writers in parallel.

Example:
    python -m mongotle.bench.id_order --segments 63 313
"""

import argparse
import logging
import os
import statistics
import struct
import time
from collections.abc import Callable, Sequence
from functools import partial
from itertools import batched, chain, count, zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory

from bson.raw_bson import RawBSONDocument
from pymongo import MongoClient
from pymongo.collection import Collection

from ..fetch import load_snapshot
from ..tle import TLERecord
from .bson_files import read_bson, write_bson
from .dataset import BATCH_SIZE, BYTES_PER_DOCUMENT, SATELLITES_PER_TASK
from .environment import record_run, require_space
from .mongo import (
    admin_client,
    bench_db,
    checkpoint,
    counter_changes,
    index_counters,
    index_space,
    server_counters,
)
from .results import MIB, Results, markdown_table
from .writers import run_writers

log = logging.getLogger(__name__)

SEGMENTS = [63, 313]  # per satellite
REPETITIONS = 3
WRITERS = 8
BATCHES_PER_SECOND = 10  # parallel writers: the time in the ObjectId advances by 1 s after this many batches
ID_SIZES = {0x10: 4, 0x12: 8}  # bytes of the integer ``_id``, by BSON type: int32 or int64
VARIANTS = [  # type of the _id, order of the inserts
    ("int", "satellite order"),
    ("int", "interleaved"),
    ("ObjectId", "interleaved"),
    ("int", "8 writers"),
    ("ObjectId", "8 writers"),
]
EXTENSION_VARIANTS = VARIANTS[1:]
SPLITS = "reconciliation.leaf page multi-block writes"
PAGES_WRITTEN = "cache.pages written from cache"
BYTES_READ = "cache.bytes read into cache"

Batches = Sequence[Sequence[bytes]]  # documents of one writer


def read_documents(path: Path, records: Sequence[TLERecord], segments: int) -> list[bytes]:
    """Encoded documents of ``segments`` segments, sorted by satellite and segment, that is by integer ``_id``."""

    write_bson(path, sorted(records, key=lambda record: record.norad_id), segments)
    documents = [document.raw for document in read_bson(path)]

    if len(documents) != len(records) * segments:
        raise RuntimeError(f"generated {len(documents)} documents, expected {len(records) * segments}")

    return documents


def by_satellite(documents: list[bytes], per_satellite: int, first: int, end: int) -> list[list[bytes]]:
    """The segments from ``first`` up to ``end``, excluded, of every satellite."""

    return [documents[start + first : start + end] for start in range(0, len(documents), per_satellite)]


def batches_of(satellites: Sequence[Sequence[bytes]]) -> list[tuple[bytes, ...]]:
    """Batches of the documents of some satellites, one satellite after the other."""

    return list(batched(chain.from_iterable(satellites), BATCH_SIZE, strict=False))


def writer_batches(satellites: list[list[bytes]]) -> list[list[tuple[bytes, ...]]]:
    """Batches of each parallel writer: group ``k`` of 16 satellites goes to writer ``k mod 8``."""

    groups = list(batched(satellites, SATELLITES_PER_TASK, strict=False))
    return [batches_of(list(chain.from_iterable(groups[writer::WRITERS]))) for writer in range(WRITERS)]


def plan(satellites: list[list[bytes]], order: str) -> list[Batches]:
    """Batches of every writer of one order of the inserts."""

    if order == "satellite order":
        return [batches_of(satellites)]

    streams = writer_batches(satellites)

    if order == "8 writers":
        return streams

    return [[batch for turn in zip_longest(*streams) for batch in turn if batch is not None]]


def with_id(document: bytes, object_id: bytes) -> bytes:
    """Replace the integer ``_id``, which is the first field of the document, with an ObjectId."""

    element = b"\x07_id\x00" + object_id
    rest = document[9 + ID_SIZES[document[4]] :]  # 4 bytes of length, 5 of type and name
    return struct.pack("<i", 4 + len(element) + len(rest)) + element + rest


def encode_batches(
    batches: Batches, id_type: str, second: int, batches_per_second: int | None = None
) -> list[list[RawBSONDocument]]:
    """Batches ready to insert. The ObjectIds are built as a driver does: time, process value, counter."""

    if id_type == "int":
        return [[RawBSONDocument(document) for document in batch] for batch in batches]

    process, counter = os.urandom(5), count(1)
    encoded = []

    for number, batch in enumerate(batches):
        elapsed = number // batches_per_second if batches_per_second else 0
        prefix = (second + elapsed).to_bytes(4, "big") + process
        ids = (prefix + next(counter).to_bytes(3, "big") for _ in batch)
        encoded.append([RawBSONDocument(with_id(document, i)) for document, i in zip(batch, ids, strict=True)])

    return encoded


def insert(collection: Collection, batches: list[list[RawBSONDocument]]) -> int:
    """Insert the batches and return the number of documents."""

    for batch in batches:
        collection.insert_many(batch, ordered=False)

    return sum(map(len, batches))


def writer_insert(name: str, streams: list[Batches], id_type: str, second: int, writer: int) -> Callable[[], int]:
    """Connect one of the parallel writers, prepare its documents and return its inserts."""

    collection = bench_db(admin_client())[name]
    return partial(insert, collection, encode_batches(streams[writer], id_type, second, BATCHES_PER_SECOND))


def measure_insert(
    client: MongoClient, collection: Collection, streams: list[Batches], id_type: str, second: int
) -> dict:
    """Time the inserts of one or more writers, with the size and the counters of the ``_id_`` index."""

    batches = encode_batches(streams[0], id_type, second) if len(streams) == 1 else []
    server_before = server_counters(client)
    index_before = index_counters(collection, "_id_")

    if batches:
        started = time.perf_counter()
        documents = insert(collection, batches)
        insert_s = time.perf_counter() - started
    else:
        prepare = partial(writer_insert, collection.name, streams, id_type, second)
        documents, insert_s = run_writers(len(streams), prepare)

    server_after = server_counters(client)
    checkpoint(client)

    return {
        "documents": documents,
        "insert_s": insert_s,
        "documents_per_s": documents / insert_s,
        **index_space(collection, "_id_"),
        "index_changes": counter_changes(index_counters(collection, "_id_"), index_before),
        "server_changes": counter_changes(server_after, server_before),
    }


def run_once(
    client: MongoClient, base: list[list[bytes]], satellites: list[list[bytes]], variant: tuple[str, str], second: int
) -> dict:
    """Insert the documents of ``satellites`` in an empty collection, or after those of ``base``."""

    id_type, order = variant
    db = bench_db(client)
    name = f"id_order_{id_type}_{order}".replace(" ", "_").lower()
    collection = db[name]

    collection.drop()
    db.create_collection(name)
    checkpoint(client)

    try:
        row, base_documents = {}, 0

        if base:
            base_documents = insert(collection, encode_batches(batches_of(base), id_type, second))
            checkpoint(client)
            row["base_index_bytes"] = index_space(collection, "_id_")["index_bytes"]

        row |= measure_insert(client, collection, plan(satellites, order), id_type, second + 1)
        expected = base_documents + sum(map(len, satellites))

        if (found := collection.estimated_document_count()) != expected:
            raise RuntimeError(f"{name} has {found} documents, expected {expected}")

        return row | {"base_documents": base_documents, "total_documents": expected}
    finally:
        collection.drop()


def write_table(results: Results) -> None:
    """Write the medians of the repetitions as a Markdown table."""

    rows = results.read("inserts.jsonl")
    lines = []

    for case in dict.fromkeys((r["scenario"], r["segments"], r["id"], r["order"]) for r in rows):
        selected = [r for r in rows if (r["scenario"], r["segments"], r["id"], r["order"]) == case]

        def median(value: Callable[[dict], float], selected: list[dict] = selected) -> float:
            return statistics.median(map(value, selected))

        lines.append(
            [
                *case,
                selected[0]["documents"],
                f"{median(lambda r: r['insert_s']):.1f}",
                f"{median(lambda r: r['documents_per_s']):.0f}",
                f"{median(lambda r: r['index_bytes']) / MIB:.1f}",
                f"{median(lambda r: r['used_bytes']) / MIB:.1f}",
                f"{median(lambda r: r['used_bytes'] / r['total_documents']):.1f}",
                f"{median(lambda r: r['index_changes'].get(SPLITS, 0)):.0f}",
                f"{median(lambda r: r['index_changes'].get(PAGES_WRITTEN, 0)):.0f}",
                f"{median(lambda r: r['index_changes'].get(BYTES_READ, 0)) / MIB:.1f}",
            ]
        )

    header = ["scenario", "segments", "`_id`", "order", "inserted", "time (s)", "documents/s", "`_id_` MiB"]
    header += ["used MiB", "used bytes per key", "leaf page splits", "pages written", "MiB read into cache"]
    results.write_text(
        "summary.md",
        "# `_id`: integer or ObjectId",
        "Medians of the repetitions. Size of the `_id_` index after the inserts; splits (leaf pages written as more "
        "than one block), pages written and bytes read are counters of the index during the timed inserts.",
        markdown_table(header, lines),
    )


def main(segments: list[int], repetitions: int) -> None:
    """Run every variant of every scenario, then write the table."""

    results = Results("id_order")
    client = admin_client()
    record_run(client, results, segments=segments, repetitions=repetitions)
    results.path("inserts.jsonl").unlink(missing_ok=True)

    records = load_snapshot()
    largest = max(segments)
    require_space(2 * BYTES_PER_DOCUMENT * len(records) * largest)  # the file and the collection

    with TemporaryDirectory(dir=results.directory) as directory:
        documents = read_documents(Path(directory) / "documents.bson", records, largest)

    scenarios = [("load from scratch", n, 0, VARIANTS) for n in sorted(segments)]
    scenarios.append(("extension", largest, largest // 2, EXTENSION_VARIANTS))

    for scenario, n_segments, first, variants in scenarios:
        base = by_satellite(documents, largest, 0, first) if first else []
        satellites = by_satellite(documents, largest, first, n_segments)
        second = int(time.time())  # time in the ObjectIds: the base has this one, the timed inserts later ones

        for repetition in range(1, repetitions + 1):
            for variant in variants:
                case = {"scenario": scenario, "segments": n_segments, "id": variant[0], "order": variant[1]}
                row = case | {"repetition": repetition} | run_once(client, base, satellites, variant, second)
                results.append("inserts.jsonl", row)
                log.info("%s: %.1f s", case, row["insert_s"])

    write_table(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Integer _id or ObjectId.")
    parser.add_argument(
        "--segments", type=int, nargs="+", default=SEGMENTS, help="30 s segments per satellite (default: %(default)s)"
    )
    parser.add_argument("--repetitions", type=int, default=REPETITIONS, help="default: %(default)s")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
