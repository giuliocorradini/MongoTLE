"""dataset.py

Collections queried by the benchmarks: the positions of the whole snapshot for a number of 30 s segments per object,
with one secondary index. The ``_id`` is an integer made of satellite and segment, so a load can be extended or
resumed without duplicates.

Example:
    python -m mongotle.bench.dataset --collection history_313 --segments 313 --index timefirst
"""

import argparse
import logging
import os
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from itertools import batched

from pymongo.collection import Collection
from pymongo.errors import BulkWriteError

from ..config import SEGMENT_SECONDS, SNAPSHOT_EPOCH, TIMEFIRST_INDEX_KEYS, TIMEFIRST_INDEX_NAME
from ..fetch import load_snapshot
from ..propagate import Window, propagate_object
from ..tle import TLERecord
from .environment import require_space
from .mongo import admin_client, bench_db

log = logging.getLogger(__name__)

# The five index configurations of the report; "id" is the collection without secondary indexes.
INDEXES = {
    "id": None,
    "time": [("seg_start", 1)],
    "space": [("location", "2dsphere")],
    "prod": [("tier", 1), ("location", "2dsphere"), ("seg_start", 1)],
    TIMEFIRST_INDEX_NAME: TIMEFIRST_INDEX_KEYS,
}

BATCH_SIZE = 1000  # documents per insert_many
SATELLITES_PER_TASK = 16
SATELLITE_ID_STEP = 10**6  # _id = norad_id * 10**6 + segment
BYTES_PER_DOCUMENT = 400  # estimate, with the indexes, for the check of the free space
DUPLICATE_KEY = 11000

_worker: dict = {}  # state of a worker process: its MongoDB client cannot be shared or pickled


def segment_time(segment: int) -> datetime:
    """Start of a segment."""

    return SNAPSHOT_EPOCH + timedelta(seconds=SEGMENT_SECONDS * segment)


def dataset_window(first_segment: int, end_segment: int) -> Window:
    """Window of the segments from ``first_segment`` up to ``end_segment``, excluded."""

    return Window(segment_time(first_segment), end_segment - first_segment)


def documents_with_id(record: TLERecord, window: Window, times) -> Iterator[dict]:
    """Documents of one satellite, with the integer ``_id``."""

    for document in propagate_object(record, window, times):
        segment = (document["seg_start"] - SNAPSHOT_EPOCH) // timedelta(seconds=SEGMENT_SECONDS)
        document["_id"] = record.norad_id * SATELLITE_ID_STEP + segment
        yield document


def _init_worker(collection: str, window: Window) -> None:
    _worker.update(window=window, times=window.times(), collection=bench_db(admin_client())[collection])


def _insert_new(collection: Collection, batch: Sequence[dict]) -> None:
    """Insert the documents that are not there yet."""

    try:
        collection.insert_many(batch, ordered=False)
    except BulkWriteError as error:
        if any(e["code"] != DUPLICATE_KEY for e in error.details["writeErrors"]):
            raise


def _load_satellite(record: TLERecord) -> None:

    for batch in batched(documents_with_id(record, _worker["window"], _worker["times"]), BATCH_SIZE, strict=False):
        _insert_new(_worker["collection"], batch)


def insert_positions(
    collection: Collection, records: Sequence[TLERecord], window: Window, workers: int | None = None
) -> None:
    """Propagate the satellites during ``window`` and insert their documents, by default with one process per CPU."""

    initargs = (collection.name, window)
    with ProcessPoolExecutor(workers or os.cpu_count(), initializer=_init_worker, initargs=initargs) as pool:
        list(pool.map(_load_satellite, records, chunksize=SATELLITES_PER_TASK))


def loaded_segments(collection: Collection, records: Sequence[TLERecord]) -> int:
    """Segments loaded for every satellite; an interrupted load can have left more for some of them."""

    counts = {
        row["_id"]: row["n"] for row in collection.aggregate([{"$group": {"_id": "$norad_id", "n": {"$sum": 1}}}])
    }
    return min(counts.get(record.norad_id, 0) for record in records)


def drop_indexes(collection: Collection) -> None:
    """Drop every secondary index."""

    if collection.name in collection.database.list_collection_names():
        collection.drop_indexes()


def load_segments(collection: Collection, records: Sequence[TLERecord], segments: int, workers: int | None) -> None:
    """Extend the collection to ``segments`` segments per satellite, without secondary indexes."""

    present = loaded_segments(collection, records)
    if present < segments:
        log.info("%s: loading segments %d to %d of %d satellites", collection.name, present, segments, len(records))
        require_space(BYTES_PER_DOCUMENT * len(records) * (segments - present))
        drop_indexes(collection)

        started = time.perf_counter()
        insert_positions(collection, records, dataset_window(present, segments), workers)
        log.info("%s: loaded in %.0f s", collection.name, time.perf_counter() - started)

    expected, found = len(records) * segments, collection.estimated_document_count()

    if found != expected:
        raise RuntimeError(f"{collection.name} has {found} documents, expected {expected}: drop it and load it again")


def use_index(collection: Collection, index: str) -> dict:
    """Make ``index`` the only secondary index, building it if needed; return its size and the build time."""

    build_s = None
    present = set(collection.index_information()) - {"_id_"}

    if present != ({index} if INDEXES[index] else set()):
        collection.drop_indexes()
        started = time.perf_counter()

        if INDEXES[index]:
            collection.create_index(INDEXES[index], name=index)

        build_s = time.perf_counter() - started
        log.info("%s: index %s ready in %.0f s", collection.name, index, build_s)

    stats = collection.database.command("collStats", collection.name)
    return {
        "documents": stats["count"],
        "storage_bytes": stats["storageSize"],
        "index_bytes": stats["indexSizes"].get(index, 0),
        "index_build_s": build_s,
    }


def main(collection: str, segments: int, index: str, workers: int | None) -> None:
    """Load a collection, or extend an existing one, and build its index."""

    target = bench_db(admin_client())[collection]
    load_segments(target, load_snapshot(), segments, workers)
    log.info("%s: %s", collection, use_index(target, index))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Load a collection for the benchmarks.")
    parser.add_argument("--collection", required=True, help="collection to load or to extend")
    parser.add_argument("--segments", type=int, required=True, help="30 s segments per satellite")
    parser.add_argument(
        "--index", choices=INDEXES, default=TIMEFIRST_INDEX_NAME, help="index to build (default: %(default)s)"
    )
    parser.add_argument("--workers", type=int, help="parallel processes (default: one per CPU)")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
