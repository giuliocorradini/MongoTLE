"""update_strategies.py

Four ways to bring the view to the state after the update, each with one writer and batches of 1000:

* ``naive``: delete the old segments of the updated satellites, insert the new ones, delete the expired ones;
* ``ttl``: a TTL index on ``seg_start`` removes the expired segments while the new ones replace the old in place;
* ``collection``: load the new view into another collection, index it, rename it over the old one;
* ``inplace``: replace every segment with an upsert on its ``_id``, then delete the expired ones.

Each takes the view and the generated documents, and returns the measurements specific to it.
"""

import json
import time
from itertools import batched

from pymongo import DeleteMany, ReplaceOne
from pymongo.collection import Collection

from ..config import TIMEFIRST_INDEX_KEYS, TIMEFIRST_INDEX_NAME
from .bson_files import insert_file, read_bson
from .dataset import BATCH_SIZE, SATELLITE_ID_STEP, segment_time
from .update_data import RETAIN_SEGMENT, SEGMENTS, UPDATE_SEGMENT, DocumentSets

NEXT_COLLECTION = "update_next"
TTL_INDEX = "ttl_seg_start"
TTL_NEVER = 2**31 - 1  # largest expireAfterSeconds that MongoDB accepts
TTL_TIMEOUT_S = 900


def _delete_expired(view: Collection) -> None:
    view.delete_many({"seg_start": {"$lt": segment_time(RETAIN_SEGMENT)}})


def _replace_segments(view: Collection, sets: DocumentSets) -> None:
    """Upsert every new segment on its ``_id``, then delete the old ones that have no counterpart."""

    for part in sets.parts("new"):
        ids = json.loads(part.with_suffix(".ids.json").read_text())
        operations = [
            ReplaceOne({"_id": key}, document, upsert=True) for key, document in zip(ids, read_bson(part), strict=True)
        ]

        for batch in batched(operations, BATCH_SIZE, strict=False):
            view.bulk_write(list(batch), ordered=False)

    for batch in batched(sets.stale_ids, BATCH_SIZE, strict=False):
        view.delete_many({"_id": {"$in": list(batch)}})


def update_naive(view: Collection, sets: DocumentSets) -> dict:
    """Delete the old segments of the updated satellites, insert the new ones, delete the expired ones."""

    deletions = [
        DeleteMany({"_id": {"$gte": base + UPDATE_SEGMENT, "$lt": base + SEGMENTS}})
        for base in (satellite * SATELLITE_ID_STEP for satellite in sets.updated_ids)
    ]

    for batch in batched(deletions, BATCH_SIZE, strict=False):
        view.bulk_write(list(batch), ordered=False)

    for part in sets.parts("new"):
        insert_file(view, part)

    _delete_expired(view)

    return {}


def update_inplace(view: Collection, sets: DocumentSets) -> dict:
    """Replace the segments in place, then delete the expired ones."""

    _replace_segments(view, sets)
    _delete_expired(view)

    return {}


def add_ttl_index(view: Collection) -> None:
    """Create the TTL index, not expiring anything yet."""

    view.create_index([("seg_start", 1)], name=TTL_INDEX, expireAfterSeconds=TTL_NEVER)


def _ttl_metrics(view: Collection) -> dict:
    return view.database.client.admin.command("serverStatus")["metrics"]["ttl"]


def _set_expiry(view: Collection, seconds: int) -> None:
    view.database.command("collMod", view.name, index={"name": TTL_INDEX, "expireAfterSeconds": seconds})


def update_ttl(view: Collection, sets: DocumentSets) -> dict:
    """Enable the expiry, replace the segments in place and wait until the expired ones are gone."""

    start_metrics = _ttl_metrics(view)
    started = time.time()
    # expires what is before the retention limit now; the limit then advances with the clock
    _set_expiry(view, int(started - segment_time(RETAIN_SEGMENT).timestamp()))
    _replace_segments(view, sets)

    first_deletion_s = None
    deadline = time.time() + TTL_TIMEOUT_S

    while True:
        deleted = _ttl_metrics(view)["deletedDocuments"] - start_metrics["deletedDocuments"]

        if deleted > 0 and first_deletion_s is None:
            first_deletion_s = time.time() - started

        if deleted >= sets.counts["expired"]:
            break

        if time.time() > deadline:
            raise RuntimeError(f"TTL deleted only {deleted} of {sets.counts['expired']} in {TTL_TIMEOUT_S} s")

        time.sleep(0.25)

    _set_expiry(view, TTL_NEVER)
    time.sleep(1)
    end_metrics = _ttl_metrics(view)

    return {
        "ttl_first_deletion_s": first_deletion_s,
        "ttl_passes": end_metrics["passes"] - start_metrics["passes"],
        "ttl_deleted": end_metrics["deletedDocuments"] - start_metrics["deletedDocuments"],
    }


def update_collection(view: Collection, sets: DocumentSets) -> dict:
    """Load and index the new view aside, then rename it over the old one, which is dropped."""

    staging = view.database[NEXT_COLLECTION]
    staging.drop()

    for part in sets.parts("final"):
        insert_file(staging, part)

    staging.create_index(TIMEFIRST_INDEX_KEYS, name=TIMEFIRST_INDEX_NAME)
    staging.rename(view.name, dropTarget=True)

    return {}


STRATEGIES = {"naive": update_naive, "ttl": update_ttl, "collection": update_collection, "inplace": update_inplace}
