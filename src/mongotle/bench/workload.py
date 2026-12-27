"""workload.py

Requests timed by the benchmarks: 30 telescope fields, read from ``data/requests.json`` with the satellites that an
independent computation finds in them, and the whole sky at 30 instants.
"""

import json
import time
from datetime import datetime, timedelta

import pymongo
from pymongo.collection import Collection

from ..config import DATA_DIR, SNAPSHOT_EPOCH
from ..query.fov import FovPlan, plan_fov
from ..query.geometry import Observer
from ..query.sky import mongo_fetch, sky_page

REQUESTS_PATH = DATA_DIR / "requests.json"
WARMUP_REQUESTS = 3
TIMEOUT_S = 60.0
SIDEREAL_DEG_PER_S = 360.98564736629 / 86400.0  # apparent rotation of the sky

SKY_MIN_ELEVATION_DEG = 15.0
SKY_PAGE_SIZE = 100
SKY_SECONDS = [60 * minute + 17 for minute in range(30)]  # from the epoch, never at the start of a segment


def load_requests() -> list[dict]:
    """The 30 telescope fields."""

    return json.loads(REQUESTS_PATH.read_text())


def request_observer(request: dict) -> Observer:
    """Observer of a request."""

    site = request["observer"]
    return Observer(site["lat"], site["lon"], site["elevation_m"])


def request_start(request: dict) -> datetime:
    """Start of the exposure of a request."""

    return SNAPSHOT_EPOCH + timedelta(seconds=request["t0_s"])


def shift_request(request: dict, shift_s: float) -> dict:
    """The request moved in time: the right ascension follows the sky, so the telescope keeps its local direction."""

    ra_deg = (request["ra_deg"] + shift_s * SIDEREAL_DEG_PER_S) % 360.0
    return {**request, "t0_s": request["t0_s"] + shift_s, "ra_deg": ra_deg}


def field_arguments(request: dict, window_s: float) -> tuple:
    """Telescope field of a request with an exposure of ``window_s``, as the first arguments of ``plan_fov``."""

    return (
        request_observer(request),
        request_start(request),
        request["ra_deg"],
        request["dec_deg"],
        request["fov_v_arcmin"],
        request["fov_h_arcmin"],
        window_s,
    )


def request_plan(request: dict, repeat_time_in_clauses: bool = True, geometry: str = "point") -> FovPlan:
    """Plan of the query of a request."""

    return plan_fov(
        *field_arguments(request, float(request["window_s"])),
        geometry=geometry,
        repeat_time_in_clauses=repeat_time_in_clauses,
    )


def run_request(collection: Collection, request: dict, repeat_time_in_clauses: bool = True) -> dict:
    """Time a request from the plan to the end of the refinement, within ``TIMEOUT_S``."""

    started = time.perf_counter()
    plan = request_plan(request, repeat_time_in_clauses)
    planned = time.perf_counter()
    try:
        with pymongo.timeout(TIMEOUT_S - (planned - started)):
            documents = plan.run(collection)
    except pymongo.errors.PyMongoError as error:
        if not error.timeout or isinstance(error, pymongo.errors.ServerSelectionTimeoutError):
            raise

        return {"timeout": True, "total_ms": (time.perf_counter() - started) * 1000}

    received = time.perf_counter()
    transits = plan.refine(documents)
    finished = time.perf_counter()
    return {
        "timeout": finished - started >= TIMEOUT_S,
        "total_ms": (finished - started) * 1000,
        "plan_ms": (planned - started) * 1000,
        "db_ms": (received - planned) * 1000,
        "refine_ms": (finished - received) * 1000,
        "candidates": len(documents),
        "satellites": sorted({transit["norad_id"] for transit in transits}),
    }


def measure_request(collection: Collection, request: dict, repeat_time_in_clauses: bool = True) -> dict:
    """Time a request and check its answer; return the measurements without the list of the satellites."""

    measured = run_request(collection, request, repeat_time_in_clauses)
    satellites = measured.pop("satellites", None)
    if not measured["timeout"] and satellites != request["expected_ids_reference"]:
        raise RuntimeError(
            f"{collection.name}, {request['id']}: found {satellites}, expected {request['expected_ids_reference']}"
        )

    return {"request": request["id"], **measured}


def sky_time(second: int) -> datetime:
    """Instant of a request on the whole sky."""

    return SNAPSHOT_EPOCH + timedelta(seconds=second)


def traverse_sky(collection: Collection, observer: Observer, t: datetime) -> tuple[list[tuple], list[float]]:
    """Read every page of the whole sky; return the pages, each with its boundary, and their times in ms."""

    fetch = mongo_fetch(collection, t)
    pages, times_ms, cursor = [], [], None

    while not pages or cursor is not None:
        started = time.perf_counter()

        with pymongo.timeout(TIMEOUT_S):
            page, boundary_deg, cursor = sky_page(
                collection, observer, t, SKY_MIN_ELEVATION_DEG, cursor, SKY_PAGE_SIZE, fetch=fetch
            )

        times_ms.append((time.perf_counter() - started) * 1000)
        pages.append((page, boundary_deg))

    return pages, times_ms
