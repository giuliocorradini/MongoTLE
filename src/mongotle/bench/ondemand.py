"""ondemand.py

Stored positions against positions computed at every request. It first checks that the two ways give the same
answers: the vectorized propagation against a satellite by satellite one, the satellites of the 30 telescope fields
against the expected ones and the database, the whole sky against the database, and the stored vertices against the
computed ones. It then times both on the telescope field (exposures of 10 and 30 minutes) and on the whole sky.

It also estimates the cost of one hour of stored history and the number of requests per hour that repays it. This part
measures nothing: it reads the files left in the output directory by two other benchmarks, ``generation``
(``generation/throughput.json``) and ``index_fill`` (``index_fill/builds.jsonl``), which must have been run before with
the same ``BENCH_OUT``. Without those files the estimate is left out, with a warning, and the rest does not change.

Example:
    python -m mongotle.bench.ondemand --collection history_313
"""

import argparse
import json
import logging
import math
import statistics
from collections.abc import Callable

import numpy as np
from pymongo.collection import Collection

from ..config import SEGMENT_SECONDS, TIMEFIRST_INDEX_NAME
from ..query.fov import PointingBelowHorizon
from ..query.geometry import Observer
from .dataset import SATELLITE_ID_STEP, use_index
from .environment import record_run
from .mongo import admin_client, bench_db
from .ondemand_compute import (
    OnDemandCatalog,
    fov_ondemand,
    propagate_satellite_by_satellite,
    propagate_vectorized,
    segment_range,
    sky_ondemand,
    to_track,
    vertex_times,
)
from .results import Results, latency_summary, markdown_table
from .workload import (
    SKY_MIN_ELEVATION_DEG,
    SKY_SECONDS,
    WARMUP_REQUESTS,
    field_arguments,
    load_requests,
    request_observer,
    request_plan,
    request_start,
    run_request,
    sky_time,
    traverse_sky,
)

log = logging.getLogger(__name__)

REPETITIONS = 5
WINDOW_S = 600.0  # exposure of the requests, the one with known satellites
LONG_WINDOW_S = 1800.0
POSITION_TOLERANCE_M = 1.0
VERTEX_SEED = 20261129
VERTEX_SATELLITES = 400  # random satellites whose stored vertices are compared
SEGMENTS_PER_HOUR = round(3600 / SEGMENT_SECONDS)
SKY_MODES = ("exact", "interp")

WINDOW_NAMES = {WINDOW_S: "field, 10 min", LONG_WINDOW_S: "field, 30 min"}
SKY_NAME = "whole sky"


def above_horizon(requests: list[dict], window_s: float) -> list[dict]:
    """Requests whose pointing stays above the horizon for the whole exposure."""

    selected = []

    for request in requests:
        try:
            request_plan(dict(request, window_s=window_s))
        except PointingBelowHorizon:
            continue

        selected.append(request)

    return selected


def position_error_m(catalog: OnDemandCatalog, request: dict) -> float:
    """Largest distance between the two propagations on the vertices of a request."""

    k_first, k_last = segment_range(request_start(request), WINDOW_S)
    times = vertex_times(k_first, k_last - k_first + 2)

    single = propagate_satellite_by_satellite(catalog.satellites, times)
    vectorized = propagate_vectorized(catalog.array, times)
    valid = np.isfinite(single).all(-1)
    if not np.array_equal(valid, np.isfinite(vectorized).all(-1)):
        raise RuntimeError(f"{request['id']}: the two propagations fail on different positions")

    return float(np.linalg.norm(single[valid] - vectorized[valid], axis=-1).max()) * 1000


def transit_differences(computed: list[dict], stored: list[dict]) -> dict:
    """Largest differences between two lists of the same transits (a satellite can have more than one)."""

    def order(transit: dict) -> tuple:
        return transit["norad_id"], transit["ingress"]

    computed, stored = sorted(computed, key=order), sorted(stored, key=order)

    if [t["norad_id"] for t in computed] != [t["norad_id"] for t in stored]:
        raise RuntimeError(f"different transits: {computed} computed, {stored} from the database")

    pairs = list(zip(computed, stored, strict=True))
    times_s = [abs((a[key] - b[key]).total_seconds()) for a, b in pairs for key in ("ingress", "egress")]
    separations = [abs(a["min_sep_deg"] - b["min_sep_deg"]) * 3600 for a, b in pairs]
    return {"time_s": max(times_s, default=0.0), "separation_arcsec": max(separations, default=0.0)}


def check_field(catalog: OnDemandCatalog, collection: Collection, request: dict, window_s: float) -> dict:
    """Compare the computed satellites with the database and, for the usual exposure, with the expected ones."""

    computed = fov_ondemand(catalog, *field_arguments(request, window_s))
    plan = request_plan(dict(request, window_s=window_s))
    stored = plan.refine(plan.run(collection))
    found = {"computed": computed["ids"], "database": sorted({t["norad_id"] for t in stored})}

    if window_s == WINDOW_S:
        found["expected"] = request["expected_ids_reference"]

    if any(satellites != computed["ids"] for satellites in found.values()):
        raise RuntimeError(f"{request['id']}, {window_s:.0f} s: different satellites, {found}")

    return transit_differences(computed["rows"], stored)


def check_sky(catalog: OnDemandCatalog, collection: Collection, observer: Observer) -> int:
    """Require the same satellites in the same order from the database and from the computation."""

    for second in SKY_SECONDS:
        pages, _ = traverse_sky(collection, observer, sky_time(second))
        stored = [row["norad_id"] for page, _ in pages for row in page]
        rows = sky_ondemand(catalog, observer, sky_time(second), SKY_MIN_ELEVATION_DEG)["rows"]
        computed = [row["norad_id"] for row in rows]

        if computed != stored:
            differing = sorted(set(computed) ^ set(stored))
            raise RuntimeError(f"whole sky, second {second}: different satellites or order, {differing}")

    return len(SKY_SECONDS)


def check_vertices(catalog: OnDemandCatalog, collection: Collection, request: dict) -> dict:
    """Compare the stored vertices of some satellites with the computed ones, on the exposure of a request."""

    k_first, k_last = segment_range(request_start(request), WINDOW_S)
    rng = np.random.default_rng(VERTEX_SEED)
    chosen = np.sort(rng.choice(len(catalog), VERTEX_SATELLITES, replace=False))
    xyz = propagate_vectorized(catalog.array, vertex_times(k_first, k_last - k_first + 2))[chosen]
    lon, lat, distance = to_track(xyz)

    ids = {
        int(catalog.norad[satellite]) * SATELLITE_ID_STEP + k: (row, k - k_first)
        for row, satellite in enumerate(chosen)
        for k in range(k_first, k_last + 1)
    }

    compared, direction_deg, range_m = 0, 0.0, 0.0

    for document in collection.find({"_id": {"$in": list(ids)}}, {"track": 1}):
        row, offset = ids[document["_id"]]

        for j, (stored_lon, stored_lat, stored_distance) in enumerate(document["track"]):
            vertex = row, offset + j
            delta_lon = (lon[vertex] - stored_lon + 180) % 360 - 180
            flat_lon = abs(delta_lon) * math.cos(math.radians(stored_lat))

            direction_deg = max(direction_deg, flat_lon, abs(lat[vertex] - stored_lat))
            range_m = max(range_m, abs(distance[vertex] - stored_distance) * 1000)
            compared += 1

    if not compared:
        raise RuntimeError(f"{collection.name}: none of the expected documents found")

    return {"compared": compared, "direction_deg": float(direction_deg), "range_m": float(range_m)}


def verify(catalog: OnDemandCatalog, collection: Collection, requests: list[dict]) -> dict:
    """Run every check, raising at the first wrong answer."""

    log.info("checking the propagation on the %d requests", len(requests))
    error_m = max(position_error_m(catalog, request) for request in requests)
    if error_m > POSITION_TOLERANCE_M:
        raise RuntimeError(f"the two propagations differ by {error_m:.2f} m")

    log.info("checking the telescope fields against the database")
    fields = {}

    for window_s, name in WINDOW_NAMES.items():
        differences = [check_field(catalog, collection, r, window_s) for r in above_horizon(requests, window_s)]
        fields[name] = {"requests": len(differences)} | {
            key: max(d[key] for d in differences) for key in differences[0]
        }

    log.info("checking the whole sky and the stored vertices")

    return {
        "position_error_m": error_m,
        "fields": fields,
        "sky_instants": check_sky(catalog, collection, request_observer(requests[0])),
        "vertices": check_vertices(catalog, collection, requests[0]),
    }


def time_method(
    name: str, method: str, measure: Callable[[dict], dict], requests: list[dict], repetitions: int, results: Results
) -> None:
    """Time every request ``repetitions`` times with one method, after the warm-up."""

    for request in requests[:WARMUP_REQUESTS]:
        measure(request)

    for repetition in range(1, repetitions + 1):
        for request in requests:
            measured = measure(request)
            row = {key: value for key, value in measured.items() if key not in ("rows", "ids", "satellites")}
            identity = {"case": name, "method": method, "repetition": repetition, "request": request["id"]}
            results.append("latency.jsonl", identity | {"timeout": False} | row)

    log.info("%s, %s: done", name, method)


def time_fields(
    catalog: OnDemandCatalog, collection: Collection, requests: list[dict], repetitions: int, results: Results
) -> None:
    """Time the telescope fields: computation on demand, then database."""

    for window_s, name in WINDOW_NAMES.items():
        selected = above_horizon(requests, window_s)

        def computed(request: dict, window_s: float = window_s) -> dict:
            return fov_ondemand(catalog, *field_arguments(request, window_s))

        def stored(request: dict, window_s: float = window_s) -> dict:
            return run_request(collection, dict(request, window_s=window_s))

        time_method(name, "on demand", computed, selected, repetitions, results)
        time_method(name, "database", stored, selected, repetitions, results)


def time_sky(
    catalog: OnDemandCatalog, collection: Collection, observer: Observer, repetitions: int, results: Results
) -> None:
    """Time the whole sky at every instant: full traversal of the database, then the two computations."""

    def computed(second: int, mode: str) -> dict:
        return sky_ondemand(catalog, observer, sky_time(second), SKY_MIN_ELEVATION_DEG, mode)

    for second in SKY_SECONDS[:WARMUP_REQUESTS]:
        traverse_sky(collection, observer, sky_time(second))

        for mode in reversed(SKY_MODES):
            computed(second, mode)

    for repetition in range(1, repetitions + 1):
        for second in SKY_SECONDS:
            identity = {"case": SKY_NAME, "repetition": repetition, "second": second}
            _, times_ms = traverse_sky(collection, observer, sky_time(second))
            row = {"method": "database", "total_ms": sum(times_ms), "page_ms": times_ms}
            results.append("latency.jsonl", identity | row)

            for mode in SKY_MODES:
                measured = computed(second, mode)
                satellites = len(measured.pop("rows"))
                row = {"method": f"on demand, {mode}", "satellites": satellites, **measured}
                results.append("latency.jsonl", identity | row)

        log.info("%s, repetition %d: done", SKY_NAME, repetition)


def median_latencies(rows: list[dict]) -> dict[tuple[str, str], dict]:
    """Latency summary and number of timeouts per case and method, in order of measurement."""

    summaries = {}

    for key in dict.fromkeys((row["case"], row["method"]) for row in rows):
        selected = [row for row in rows if (row["case"], row["method"]) == key]
        summary = latency_summary([row["total_ms"] for row in selected])
        summaries[key] = summary | {"timeouts": sum(row.get("timeout", False) for row in selected)}

    return summaries


def history_costs(n_satellites: int) -> dict | None:
    """Seconds to generate, load and index one hour of history, or None without the measurements.

    Scaled from the largest dataset of the generation (most processes) and index filling (one writer, index built
    after the load) benchmarks, taking the median of the repetitions.
    """

    path = Results("generation").path("throughput.json")
    generation = json.loads(path.read_text()) if path.exists() else []
    builds = [
        row for row in Results("index_fill").read("builds.jsonl") if (row["variant"], row["writers"]) == ("after", 1)
    ]

    if not generation or not builds:
        log.warning("no generation or index filling results: the break-even is left out")

        return None

    generation = [row for row in generation if row["segments"] == max(r["segments"] for r in generation)]
    generation = [row for row in generation if row["processes"] == max(r["processes"] for r in generation)]
    builds = [row for row in builds if row["segments"] == max(r["segments"] for r in builds)]
    documents = SEGMENTS_PER_HOUR * n_satellites

    def per_hour(rows: list[dict], key: str) -> float:
        return statistics.median(row[key] * documents / row["documents"] for row in rows)

    return {
        "documents": documents,
        "generation_s": per_hour(generation, "wall_s"),
        "load_s": per_hour(builds, "load_s"),
        "index_s": per_hour(builds, "build_s"),
    }


def break_even_table(costs: dict, computed_ms: float, stored_ms: float) -> str:
    """Cost of one hour of history and requests per hour that repay it with the time they save."""

    serial_s = costs["generation_s"] + costs["load_s"] + costs["index_s"]
    overlapped_s = max(costs["generation_s"], costs["load_s"]) + costs["index_s"]
    saving_s = (computed_ms - stored_ms) / 1000

    def requests(cost_s: float) -> str:
        return f"{cost_s / saving_s:.0f}" if saving_s > 0 else "never"

    rows = [
        ["documents", costs["documents"]],
        ["generation (s)", f"{costs['generation_s']:.1f}"],
        ["load (s)", f"{costs['load_s']:.1f}"],
        ["index build (s)", f"{costs['index_s']:.1f}"],
        ["total, serial (s)", f"{serial_s:.1f}"],
        ["total, generation and load overlapped (s)", f"{overlapped_s:.1f}"],
        ["time saved per request by the database (ms)", f"{saving_s * 1000:.0f}"],
        ["requests per hour that repay it, serial", requests(serial_s)],
        ["requests per hour that repay it, overlapped", requests(overlapped_s)],
    ]
    return markdown_table(["one hour of history", "value"], rows)


def verification_table(checks: dict) -> str:
    """The outcome of the checks as a Markdown table."""

    vertices = checks["vertices"]
    rows = [
        ["vectorized vs satellite by satellite, largest distance (m)", f"{checks['position_error_m']:.1e}"],
        *(
            [
                f"{name}: same satellites; largest difference of ingress and egress (s), of separation (arcsec)",
                f"{f['requests']} requests; {f['time_s']:.1e}, {f['separation_arcsec']:.1e}",
            ]
            for name, f in checks["fields"].items()
        ),
        ["whole sky: same satellites and order as the database", f"{checks['sky_instants']} instants"],
        [
            f"stored vs computed vertices ({vertices['compared']}), direction (deg) and range (m)",
            f"{vertices['direction_deg']:.1e}, {vertices['range_m']:.1e}",
        ],
    ]
    return markdown_table(["check", "result"], rows)


def write_summary(results: Results, checks: dict, n_satellites: int) -> None:
    """Write the checks, the latencies and the break-even as Markdown tables."""

    summaries = median_latencies(results.read("latency.jsonl"))
    latencies = markdown_table(
        ["request", "method", "samples", "p50 (ms)", "p95 (ms)", "max (ms)", "timeouts"],
        [
            [case, method, s["n"], *(f"{s[key]:.0f}" for key in ("p50_ms", "p95_ms", "max_ms")), s["timeouts"]]
            for (case, method), s in summaries.items()
        ],
    )
    blocks = ["# Computation on demand", "## Checks", verification_table(checks), "## Latency", latencies]

    if costs := history_costs(n_satellites):
        field = WINDOW_NAMES[WINDOW_S]
        computed_ms, stored_ms = (summaries[field, method]["p50_ms"] for method in ("on demand", "database"))
        blocks += ["## Break-even, field of 10 minutes", break_even_table(costs, computed_ms, stored_ms)]

    results.write_text("summary.md", *blocks)


def main(collection: str, repetitions: int) -> None:
    """Check the computation on demand against the database, time both and write the tables."""

    results = Results("ondemand")
    client = admin_client()
    record_run(client, results, collection=collection, repetitions=repetitions)

    database = bench_db(client)
    if collection not in database.list_collection_names():
        raise RuntimeError(f"no collection {collection} in {database.name}: load it first")

    target = database[collection]
    log.info("index: %s", use_index(target, TIMEFIRST_INDEX_NAME))

    requests = load_requests()
    catalog = OnDemandCatalog.load()

    checks = verify(catalog, target, requests)
    results.write_json("verification.json", checks)

    results.path("latency.jsonl").unlink(missing_ok=True)
    time_fields(catalog, target, requests, repetitions, results)
    time_sky(catalog, target, request_observer(requests[0]), repetitions, results)
    write_summary(results, checks, len(catalog))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stored positions against positions computed at every request.")
    parser.add_argument("--collection", default="history_313", help="collection to query (default: %(default)s)")
    parser.add_argument("--repetitions", type=int, default=REPETITIONS, help="default: %(default)s")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
