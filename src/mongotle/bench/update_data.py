"""update_data.py

Documents of the update of the materialized view. The view holds 313 segments of 30 s per satellite, computed from
the frozen snapshot, and every document carries ``tle_epoch``, the epoch of its element set. At segment
``UPDATE_SEGMENT`` a second, newer TLE set replaces the rest of the window of every satellite it has, and the
segments before ``RETAIN_SEGMENT`` expire.

Three sets of documents are written as BSON files before any measurement, so that no timed update propagates or
encodes anything: the view before the update (``base``), the segments computed from the new elements (``new``) and
the view after the update (``final``). The counts and checksums of the final view verify the result of an update.
"""

import json
import logging
import os
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from itertools import batched
from pathlib import Path

import bson
from pymongo.collection import Collection

from ..config import DATA_DIR, TIMEFIRST_INDEX_KEYS, TIMEFIRST_INDEX_NAME
from ..fetch import load_archive, load_snapshot
from ..tle import TLERecord
from .bson_files import insert_file
from .dataset import (
    SATELLITE_ID_STEP,
    SATELLITES_PER_TASK,
    dataset_window,
    documents_with_id,
    segment_time,
)
from .environment import require_space
from .mongo import admin_client, bench_db
from .writers import run_writers

log = logging.getLogger(__name__)

NEW_SET_PATH = DATA_DIR / "snapshots" / "celestrak_active_2026-12-22.tle.gz"
NEW_SET_SHA256 = "2a9ffcc3aa0e4d0ac2e8a0c1ff7835b7d76e013b6d4032a9a2c4c716d6ed3087"
SEGMENTS = 313  # per satellite
UPDATE_SEGMENT = 157  # the second half of every updated satellite is replaced
RETAIN_SEGMENT = 104  # earlier segments leave the retention window
RESTORE_WRITERS = 8
BYTES_PER_BSON_DOCUMENT = 700  # the three sets of files, per document of the view

_worker: dict = {}  # state of a generation process


@dataclass
class DocumentSets:
    """The generated files and what an update has to do with them."""

    directory: Path
    updated_ids: list[int]  # satellites with a newer element set
    stale_ids: list[int]  # documents to replace that have no new counterpart
    counts: dict[str, int]  # documents: base, expired, new, final
    checksums: dict[str, list[int]]  # per part of the final view: count, sum of _id, sum of the TLE epochs in s

    def parts(self, name: str) -> list[Path]:
        """Files of a set, in the order of the satellites."""

        return sorted((self.directory / name).glob("*.bson"))


def load_new_set() -> dict[int, TLERecord]:
    """The second TLE set by satellite, after checking that it is the expected one."""

    return {record.norad_id: record for record in load_archive(NEW_SET_PATH, NEW_SET_SHA256)}


def pair_records(limit: int | None) -> list[tuple[TLERecord, TLERecord | None]]:
    """Every satellite of the snapshot with its newer element set, if there is one."""

    new_set = load_new_set()
    pairs = []

    for old in load_snapshot()[:limit]:
        new = new_set.get(old.norad_id)
        pairs.append((old, new if new and new.epoch > old.epoch else None))

    return pairs


def _init_worker(directory: Path) -> None:

    windows = {"base": dataset_window(0, SEGMENTS), "new": dataset_window(UPDATE_SEGMENT, SEGMENTS)}
    _worker.update(directory=directory, windows={name: (w, w.times()) for name, w in windows.items()})


def _documents(record: TLERecord, window_name: str) -> list[dict]:

    epoch = record.epoch
    documents = documents_with_id(record, *_worker["windows"][window_name])
    return [{**document, "tle_epoch": epoch} for document in documents]


def _segment(document: dict) -> int:
    return document["_id"] % SATELLITE_ID_STEP


def _write_part(task: tuple[int, Sequence[tuple]]) -> tuple[list[int], dict, dict]:
    """Write the three sets of some satellites; return the stale ids, the counts and the checksums."""

    number, pairs = task
    sets = {"base": [], "new": [], "final": []}
    stale_ids = []

    for old, new in pairs:
        base = _documents(old, "base")
        fresh = _documents(new, "new") if new else []
        kept_end = UPDATE_SEGMENT if new else SEGMENTS

        sets["base"] += base
        sets["new"] += fresh
        sets["final"] += [d for d in base if RETAIN_SEGMENT <= _segment(d) < kept_end] + fresh

        if new:
            replaced = {d["_id"] for d in base if _segment(d) >= UPDATE_SEGMENT}
            stale_ids += sorted(replaced - {d["_id"] for d in fresh})

    for name, documents in sets.items():
        with (_worker["directory"] / name / f"part{number:05d}.bson").open("wb") as file:
            file.writelines(bson.encode(document) for document in documents)

    new_ids = [document["_id"] for document in sets["new"]]
    (_worker["directory"] / "new" / f"part{number:05d}.ids.json").write_text(json.dumps(new_ids))

    counts = {name: len(documents) for name, documents in sets.items()}
    counts["expired"] = sum(_segment(document) < RETAIN_SEGMENT for document in sets["base"])
    checksums = {"mid": [0, 0, 0], "late": [0, 0, 0]}

    for document in sets["final"]:
        total = checksums["mid" if _segment(document) < UPDATE_SEGMENT else "late"]
        total[0] += 1
        total[1] += document["_id"]
        total[2] += int(document["tle_epoch"].timestamp())

    return stale_ids, counts, checksums


def generate_sets(directory: Path, limit: int | None) -> DocumentSets:
    """Write the document sets of the first ``limit`` satellites of the snapshot (all if None)."""

    pairs = pair_records(limit)
    require_space(BYTES_PER_BSON_DOCUMENT * SEGMENTS * len(pairs))

    for name in ("base", "new", "final"):
        (directory / name).mkdir(parents=True, exist_ok=True)

    updated_ids = sorted(old.norad_id for old, new in pairs if new)
    log.info("generating the documents of %d satellites, %d with a newer TLE", len(pairs), len(updated_ids))

    sets = DocumentSets(directory, updated_ids, [], {}, {"mid": [0, 0, 0], "late": [0, 0, 0]})
    tasks = enumerate(batched(pairs, SATELLITES_PER_TASK, strict=False))

    with ProcessPoolExecutor(os.cpu_count(), initializer=_init_worker, initargs=(directory,)) as pool:
        for stale_ids, counts, checksums in pool.map(_write_part, tasks, chunksize=4):
            sets.stale_ids += stale_ids
            sets.counts = {name: sets.counts.get(name, 0) + n for name, n in counts.items()}

            for part, total in checksums.items():
                sets.checksums[part] = [a + b for a, b in zip(sets.checksums[part], total, strict=True)]

    sets.stale_ids.sort()

    return sets


def load_view(collection: Collection, parts: list[Path], expected: int) -> None:
    """Replace the collection with the documents of the files, with parallel writers, then build the index."""

    collection.drop()

    def prepare(writer: int):

        target = bench_db(admin_client())[collection.name]
        return lambda: sum(insert_file(target, part) for part in parts[writer::RESTORE_WRITERS])

    written, _ = run_writers(RESTORE_WRITERS, prepare)
    if written != expected:
        raise RuntimeError(f"{collection.name}: loaded {written} documents, expected {expected}")

    collection.create_index(TIMEFIRST_INDEX_KEYS, name=TIMEFIRST_INDEX_NAME)


def verify_view(view: Collection, sets: DocumentSets, expires_further: bool) -> None:
    """Check the view after an update against the counts and checksums of the final view.

    With ``expires_further`` the retention limit kept moving during the update, so the part before the replaced
    one may have lost more segments.
    """

    part = {
        "$switch": {
            "branches": [
                {"case": {"$lt": ["$seg_start", segment_time(RETAIN_SEGMENT)]}, "then": "early"},
                {"case": {"$lt": ["$seg_start", segment_time(UPDATE_SEGMENT)]}, "then": "mid"},
            ],
            "default": "late",
        }
    }
    epoch_s = {"$floor": {"$divide": [{"$toLong": "$tle_epoch"}, 1000]}}
    group = {"_id": part, "n": {"$sum": 1}, "ids": {"$sum": "$_id"}, "epochs": {"$sum": epoch_s}}

    found = {
        row["_id"]: [row["n"], int(row["ids"]), int(row["epochs"])]
        for row in view.aggregate([{"$group": group}], allowDiskUse=True)
    }
    mid_ok = found.get("mid") == sets.checksums["mid"]

    if expires_further:
        mid_ok = found.get("mid", [0])[0] <= sets.checksums["mid"][0]

    if "early" in found or not mid_ok or found.get("late") != sets.checksums["late"]:
        raise RuntimeError(f"wrong view after the update: {found}, expected {sets.checksums}")
