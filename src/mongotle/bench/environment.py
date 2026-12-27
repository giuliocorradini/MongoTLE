"""environment.py

The machine the benchmarks run on: description saved with the results, free disk space, restart of MongoDB with
empty caches.
"""

import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from importlib.metadata import version

import pymongo
from pymongo import MongoClient

from ..config import BENCH_DB, MONGO_CONTAINER, ROOT, SNAPSHOT_SHA256
from .mongo import admin_client
from .results import Results

log = logging.getLogger(__name__)

DISK_MARGIN = 3 * 2**30
RESTART_TIMEOUT_S = 300

# The page cache belongs to the kernel, not to the container: it takes a privileged container that enters the
# namespaces of the Docker host (the virtual machine, with Docker Desktop).
DROP_PAGE_CACHE = [
    *("run", "--rm", "--privileged", "--pid=host", "alpine"),
    *("nsenter", "-t", "1", "-m", "-u", "-i", "-n", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"),
]


def _output(*command: str) -> str | None:
    """Output of a command, or None if it fails or is not installed."""

    try:
        return subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _docker(*arguments: str) -> None:
    subprocess.run(["docker", *arguments], check=True, stdout=subprocess.DEVNULL)


def describe(client: MongoClient) -> dict:
    """Versions, resources and source code of a run. The Docker entries are None when MongoDB runs elsewhere."""

    status = client.admin.command("serverStatus")
    docker = json.loads(_output("docker", "info", "--format", "{{json .}}") or "{}")
    return {
        "mongodb": status["version"],
        "storage_engine": status["storageEngine"]["name"],
        "wiredtiger_cache_bytes": status["wiredTiger"]["cache"]["maximum bytes configured"],
        "docker": docker.get("ServerVersion"),
        "docker_cpus": docker.get("NCPU"),
        "docker_memory_bytes": docker.get("MemTotal"),
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
        "packages": {name: version(name) for name in ("pymongo", "numpy", "skyfield", "sgp4")},
        "commit": _output("git", "rev-parse", "HEAD"),
        "uncommitted_changes": bool(_output("git", "status", "--porcelain", "--", "src")),
        "database": BENCH_DB,
        "snapshot_sha256": SNAPSHOT_SHA256,
    }


def record_run(client: MongoClient, results: Results, **parameters) -> None:
    """Add a line to ``runs.jsonl``: when, with which command and parameters, and on what the benchmark runs."""

    command = " ".join(["python", *sys.orig_argv[1:]])
    started = datetime.now(UTC).isoformat(timespec="seconds")
    results.append("runs.jsonl", {"started": started, "command": command, "parameters": parameters, **describe(client)})


def require_space(needed_bytes: int) -> None:
    """Stop before an operation that would fill the disk of the host or the volume of MongoDB."""

    free = {"host": shutil.disk_usage(ROOT).free}

    if volume := _output("docker", "exec", MONGO_CONTAINER, "df", "-B1", "--output=avail", "/data/db"):
        free["MongoDB volume"] = int(volume.split()[-1])

    for place, available in free.items():
        if available < needed_bytes + DISK_MARGIN:
            raise RuntimeError(
                f"not enough disk space ({place}): {available / 2**30:.1f} GiB free, "
                f"{(needed_bytes + DISK_MARGIN) / 2**30:.1f} GiB needed"
            )


def restart_mongo(client: MongoClient, drop_page_cache: bool = False) -> MongoClient:
    """Restart the container, which empties the WiredTiger cache, and return a new client once it accepts writes.

    With ``drop_page_cache`` the page cache of the kernel is emptied too, while MongoDB is stopped.
    """

    client.close()

    if drop_page_cache:
        _docker("stop", MONGO_CONTAINER)
        _docker(*DROP_PAGE_CACHE)
        _docker("start", MONGO_CONTAINER)
    else:
        _docker("restart", MONGO_CONTAINER)

    deadline = time.monotonic() + RESTART_TIMEOUT_S

    while time.monotonic() < deadline:
        client = admin_client()
        try:
            if client.admin.command("hello")["isWritablePrimary"]:
                return client
        except pymongo.errors.PyMongoError:
            pass

        client.close()
        time.sleep(2)

    raise RuntimeError(f"MongoDB did not come back within {RESTART_TIMEOUT_S} s")
