"""bson_files.py

Documents generated before a load and kept in a BSON file, so that a benchmark of the writes measures neither the
propagation nor the encoding.
"""

import os
import shutil
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from itertools import batched
from pathlib import Path

import bson
from bson.raw_bson import RawBSONDocument
from pymongo.collection import Collection

from ..tle import TLERecord
from .dataset import BATCH_SIZE, SATELLITES_PER_TASK, dataset_window, documents_with_id

READ_SIZE = 32 * 2**20
LENGTH_BYTES = 4  # a BSON document starts with its length

_worker: dict = {}


def _init_worker(segments: int, directory: Path) -> None:

    window = dataset_window(0, segments)
    _worker.update(window=window, times=window.times(), directory=directory)


def _write_part(task: tuple[int, Sequence[TLERecord]]) -> Path:
    """Write the documents of some satellites to a file."""

    number, records = task
    path = _worker["directory"] / f"part{number:05d}.bson"

    with path.open("wb") as file:
        for record in records:
            for document in documents_with_id(record, _worker["window"], _worker["times"]):
                file.write(bson.encode(document))

    return path


def write_bson(path: Path, records: Sequence[TLERecord], segments: int, workers: int | None = None) -> None:
    """Write the documents of the first ``segments`` segments, one satellite after the other."""

    parts = path.with_suffix(".parts")
    shutil.rmtree(parts, ignore_errors=True)
    parts.mkdir(parents=True)

    tasks = enumerate(batched(records, SATELLITES_PER_TASK, strict=False))
    unfinished = path.with_suffix(".tmp")
    with (
        unfinished.open("wb") as merged,
        ProcessPoolExecutor(workers or os.cpu_count(), initializer=_init_worker, initargs=(segments, parts)) as pool,
    ):
        for part in pool.map(_write_part, tasks, chunksize=8):
            with part.open("rb") as source:
                shutil.copyfileobj(source, merged)

            part.unlink()

    parts.rmdir()
    unfinished.rename(path)


def read_bson(path: Path) -> Iterator[RawBSONDocument]:
    """Documents of a BSON file, not decoded."""

    rest = b""

    with path.open("rb") as file:
        while chunk := file.read(READ_SIZE):
            data = rest + chunk
            start = 0

            while len(data) - start >= LENGTH_BYTES:
                end = start + int.from_bytes(data[start : start + LENGTH_BYTES], "little")

                if end > len(data):
                    break

                yield RawBSONDocument(data[start:end])
                start = end

            rest = data[start:]

    if rest:
        raise ValueError(f"truncated BSON file: {path}")


def insert_file(collection: Collection, path: Path, writer: int = 0, n_writers: int = 1) -> int:
    """Insert a BSON file, or the batches of one of several writers, and return the number of documents."""

    n_documents = 0

    for number, batch in enumerate(batched(read_bson(path), BATCH_SIZE, strict=False)):
        if number % n_writers == writer:
            collection.insert_many(batch, ordered=False)
            n_documents += len(batch)

    return n_documents
