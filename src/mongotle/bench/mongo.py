"""mongo.py

MongoDB access of the benchmarks: client of the root user, who can read and write the benchmark database, and
statistics of the storage engine.
"""

import time

from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.database import Database

from ..config import BENCH_DB, mongo_settings

# The default socketTimeoutMS is infinite: after a restart of the container a read on the old connection would never
# return. The value must be longer than the slowest operation, the creation of an index on 35 million documents.
CLIENT_OPTIONS = {
    "serverSelectionTimeoutMS": 30_000,
    "connectTimeoutMS": 10_000,
    "socketTimeoutMS": 1_800_000,
    "heartbeatFrequencyMS": 1000,
}


def admin_client() -> MongoClient:
    """Client of the root user."""

    return MongoClient(mongo_settings().admin_uri, **CLIENT_OPTIONS)


def bench_db(client: MongoClient) -> Database:
    """Database of the benchmarks."""

    return client[BENCH_DB]


def checkpoint(client: MongoClient, wait_s: float = 3.0) -> None:
    """Write the dirty pages to disk, so that a measurement does not inherit the work of the previous one."""

    client.admin.command("fsync")
    time.sleep(wait_s)


def _flatten(sections: dict) -> dict:
    """``{"cache.bytes read into cache": 1, ...}`` from the nested statistics, numeric values only."""

    return {
        f"{section}.{name}": value
        for section, counters in sections.items()
        if isinstance(counters, dict)
        for name, value in counters.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


def server_counters(client: MongoClient) -> dict:
    """WiredTiger counters of the whole server."""

    return _flatten(client.admin.command("serverStatus")["wiredTiger"])


def storage_stats(collection: Collection) -> dict:
    """Storage statistics of a collection and of its indexes."""

    return next(collection.aggregate([{"$collStats": {"storageStats": {}}}]))["storageStats"]


def index_counters(collection: Collection, index: str) -> dict:
    """WiredTiger counters of one index."""

    return _flatten(storage_stats(collection)["indexDetails"][index])


def counter_changes(after: dict, before: dict) -> dict:
    """Counters that changed between two readings."""

    return {name: value - before.get(name, 0) for name, value in after.items() if value != before.get(name, 0)}


def index_space(collection: Collection, index: str) -> dict:
    """Size of the file of an index, and the part of it that holds pages in use."""

    counters = index_counters(collection, index)
    file_bytes = counters["block-manager.file size in bytes"]
    reusable = counters["block-manager.file bytes available for reuse"]
    return {"index_bytes": file_bytes, "reusable_bytes": reusable, "used_bytes": file_bytes - reusable}
