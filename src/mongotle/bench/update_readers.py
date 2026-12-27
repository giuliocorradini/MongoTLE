"""update_readers.py

Processes that keep querying the view while it is updated, and the classification of their answers.

They loop over 60 telescope field requests: the 30 fixed ones, which fall in the part of the history that expires,
and the same 30 moved to five minutes before the update instant, which straddle the replaced part. Every answer is
compared, satellite by satellite, with the ones expected before and after the update. An answer is inconsistent if
it lacks segments, returns a segment twice, mixes the two versions or returns a segment that neither has.
"""

import json
import multiprocessing
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pymongo
from pymongo.collection import Collection

from ..config import SEGMENT_SECONDS
from ..query.pipelines import FOV_FIELDS
from .mongo import admin_client, bench_db
from .update_data import UPDATE_SEGMENT
from .workload import TIMEOUT_S, load_requests, request_plan, shift_request

NEAR_SHIFT_S = round(UPDATE_SEGMENT * SEGMENT_SECONDS) - 300
KINDS = ("missing", "mixed", "duplicates", "extra")
START_TIMEOUT_S = 120

Answer = dict[int, set[tuple]]  # satellite -> {(seg_start, tle_epoch)}


def reader_requests() -> list[dict]:
    """The 60 requests with their pipelines."""

    requests = []

    for request in load_requests():
        for group, variant in (("expire", request), ("near", shift_request(request, NEAR_SHIFT_S))):
            match = request_plan(variant).searches[0].pipeline[0]
            pipeline = [match, {"$project": {**FOV_FIELDS, "tle_epoch": 1}}]
            requests.append({"id": f"{group}:{request['id']}", "pipeline": pipeline})

    return requests


def group_by_satellite(documents: Iterable[dict]) -> Answer:
    """Segments of an answer, per satellite."""

    answer = defaultdict(set)

    for document in documents:
        answer[document["norad_id"]].add((document["seg_start"], document["tle_epoch"]))

    return dict(answer)


def expected_answers(view: Collection, requests: list[dict]) -> dict[str, Answer]:
    """Answer of every request on the collection as it is now."""

    return {request["id"]: group_by_satellite(view.aggregate(request["pipeline"])) for request in requests}


def classify(documents: list[dict], old: Answer, new: Answer) -> dict[str, bool]:
    """Kinds of inconsistency of an answer, given the answers before and after the update.

    A satellite whose segments all expire is not missing anything when they are gone.
    """

    returned = Counter((document["norad_id"], document["seg_start"]) for document in documents)
    found = group_by_satellite(documents)
    missing = mixed = extra = at_old = at_new = False

    for satellite in found.keys() | old.keys() | new.keys():
        got, before, after = (answer.get(satellite, set()) for answer in (found, old, new))

        if before == after:
            missing |= bool(before - got)
            extra |= bool(got - before)
        elif got == before:
            at_old |= bool(before and after)
        elif got == after:
            at_new |= bool(before and after)
        else:
            mixed |= bool(got & (before - after) and got & (after - before))
            extra |= bool(got - before - after)
            missing |= bool(before - got and after - got)

    duplicates = any(times > 1 for times in returned.values())
    # one satellite at the old version and another at the new one is a mix as well
    return {"missing": missing, "mixed": mixed or (at_old and at_new), "duplicates": duplicates, "extra": extra}


def _read_loop(collection: str, first: int, requests: list[dict], expected: tuple, path: Path, stop, ready) -> None:
    """Loop over the requests until ``stop`` is set, writing one JSON line per answer."""

    client = admin_client()
    view = bench_db(client)[collection]

    old, new = expected
    number = first
    ready.set()

    with path.open("w") as file:
        while not stop.is_set():
            request = requests[number % len(requests)]
            number += 1
            row = {"t": time.time(), "request": request["id"]}
            started = time.perf_counter()

            try:
                with pymongo.timeout(TIMEOUT_S):
                    documents = list(view.aggregate(request["pipeline"]))

                row["ms"] = (time.perf_counter() - started) * 1000
                row.update(classify(documents, old[request["id"]], new[request["id"]]))
            except pymongo.errors.PyMongoError as error:
                row["ms"] = (time.perf_counter() - started) * 1000
                row["error"] = f"{type(error).__name__} {getattr(error, 'code', '')}: {str(error)[:160]}"

            file.write(json.dumps(row) + "\n")

    client.close()


@contextmanager
def concurrent_readers(
    collection: str, requests: list[dict], expected: tuple[dict, dict], paths: list[Path]
) -> Iterator[None]:
    """Run one reader process per output file for the duration of the block.

    ``expected`` holds the answers before and after the update, by request.
    """

    context = multiprocessing.get_context("spawn")
    stop, processes = context.Event(), []

    try:
        for reader, path in enumerate(paths):
            ready = context.Event()
            first = reader * len(requests) // len(paths)
            arguments = (collection, first, requests, expected, path, stop, ready)

            process = context.Process(target=_read_loop, args=arguments, daemon=True)
            process.start()
            processes.append(process)

            if not ready.wait(START_TIMEOUT_S):
                raise RuntimeError("a reader did not start")

        yield
    finally:
        stop.set()

        for process in processes:
            process.join(START_TIMEOUT_S)

            if process.is_alive():
                process.terminate()

    if failed := [process.exitcode for process in processes if process.exitcode != 0]:
        raise RuntimeError(f"readers failed with exit codes {failed}")
