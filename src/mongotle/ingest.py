"""ingest.py

Ingestion: propagates a catalog in parallel and replaces the collection of the positions in one step.

Example:
    python -m mongotle.ingest --source snapshot --hours 1
"""

import argparse
import logging
import os
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from itertools import batched

from pymongo import MongoClient

from .config import (
    DEFAULT_COLLECTION,
    SEGMENT_SECONDS,
    SNAPSHOT_EPOCH,
    TIMEFIRST_INDEX_KEYS,
    TIMEFIRST_INDEX_NAME,
    mongo_settings,
)
from .fetch import SOURCES, load_records
from .propagate import Window, propagate_object
from .times import as_utc
from .tle import TLERecord

log = logging.getLogger(__name__)

BATCH_SIZE = 1000  # documents per insert_many
SATELLITES_PER_TASK = 4

_worker: dict = {}  # state of a worker process: its MongoDB client cannot be shared or pickled


def _init_worker(uri: str, db: str, collection: str, window: Window) -> None:
    _worker.update(window=window, times=window.times(), collection=MongoClient(uri)[db][collection])


def _load_satellite(record: TLERecord) -> int:
    """Propagate one satellite, insert its documents and return their number."""

    documents = propagate_object(record, _worker["window"], _worker["times"])
    return sum(
        len(_worker["collection"].insert_many(batch, ordered=False).inserted_ids)
        for batch in batched(documents, BATCH_SIZE, strict=False)
    )


def ingest(
    records: Sequence[TLERecord], window: Window, uri: str, db: str, collection: str, workers: int | None = None
) -> int:
    """Load the positions of ``records`` during ``window`` and return the number of documents.

    The documents go into a new collection, ``<collection>_next``. The index is built after the load, which is
    faster and gives a smaller index, then the new collection takes the place of the old one with a rename.
    Readers see either the old or the new data; if anything fails the old collection is not touched.
    """

    client = MongoClient(uri)
    staging = client[db][f"{collection}_next"]
    staging.drop()  # left by an interrupted run

    try:
        pool_args = (uri, db, staging.name, window)

        with ProcessPoolExecutor(workers or os.cpu_count(), initializer=_init_worker, initargs=pool_args) as pool:
            n_documents = sum(pool.map(_load_satellite, records, chunksize=SATELLITES_PER_TASK))

        if n_documents:
            staging.create_index(TIMEFIRST_INDEX_KEYS, name=TIMEFIRST_INDEX_NAME)
            staging.rename(collection, dropTarget=True)

        return n_documents
    finally:
        staging.drop()  # no effect after the rename
        client.close()


def main(
    source: str,
    group: str,
    start: datetime | None,
    hours: float,
    limit: int | None,
    workers: int | None,
    collection: str,
) -> None:
    """Load ``hours`` of positions from ``start``: by default now, or the date of the snapshot."""

    if start is None:
        start = SNAPSHOT_EPOCH if source == "snapshot" else datetime.now(UTC)

    records = load_records(source, group)[:limit]
    window = Window(as_utc(start), round(hours * 3600 / SEGMENT_SECONDS))
    log.info("%d satellites, %d segments each from %s", len(records), window.n_segments, window.start.isoformat())

    settings = mongo_settings()
    started = time.perf_counter()
    n_documents = ingest(records, window, settings.app_uri, settings.db, collection, workers)
    log.info("%d documents in %.1f s", n_documents, time.perf_counter() - started)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Precompute the positions of the satellites and store them in MongoDB."
    )
    parser.add_argument("--source", choices=SOURCES, default="celestrak", help="TLE set (default: %(default)s)")
    parser.add_argument("--group", default="active", help="CelesTrak group (default: %(default)s)")
    parser.add_argument(
        "--start", type=datetime.fromisoformat, help="ISO 8601, UTC (default: now, or the snapshot date)"
    )
    parser.add_argument("--hours", type=float, default=1.0, help="hours of positions to precompute (default: 1)")
    parser.add_argument("--limit", type=int, help="load only the first satellites (default: all)")
    parser.add_argument("--workers", type=int, help="parallel processes (default: one per CPU)")
    parser.add_argument("--collection", default=DEFAULT_COLLECTION, help="collection to replace (default: %(default)s)")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
