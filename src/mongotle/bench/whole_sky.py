"""whole_sky.py

Latency of the whole sky, first page and complete traversal, with the two compound indexes on the longest history.
Every traversal is compared with an independent computation of the visible satellites.

Example:
    python -m mongotle.bench.whole_sky --collection history --indexes prod timefirst
"""

import argparse
import logging

from pymongo.collection import Collection

from ..config import TIMEFIRST_INDEX_NAME
from ..query.geometry import Observer
from ..validation import reference
from ..validation.correctness import check_sky_pages
from .dataset import INDEXES, use_index
from .environment import record_run
from .mongo import admin_client, bench_db
from .results import Results, latency_summary, markdown_table
from .workload import (
    SKY_MIN_ELEVATION_DEG,
    SKY_SECONDS,
    WARMUP_REQUESTS,
    load_requests,
    request_observer,
    sky_time,
    traverse_sky,
)

log = logging.getLogger(__name__)


def visible_satellites(observer: Observer) -> dict[int, list[dict]]:
    """Satellites above the minimum elevation at every instant, from the independent computation."""

    catalog = reference.Catalog()
    site = reference.Observer("site", observer.lat_deg, observer.lon_deg, observer.alt_m)
    return {
        second: [
            {"norad_id": norad_id, "z_deg": z_deg}
            for norad_id, z_deg, _ in reference.sky_reference(catalog, site, float(second), SKY_MIN_ELEVATION_DEG)
        ]
        for second in SKY_SECONDS
    }


def measure_index(collection: Collection, observer: Observer, expected: dict[int, list[dict]]) -> list[dict]:
    """Traverse the sky at every instant, after the warm-up."""

    for second in SKY_SECONDS[:WARMUP_REQUESTS]:
        traverse_sky(collection, observer, sky_time(second))

    rows = []

    for second in SKY_SECONDS:
        pages, times_ms = traverse_sky(collection, observer, sky_time(second))
        found = [([(row["norad_id"], row["z_deg"]) for row in page], boundary) for page, boundary in pages]
        check = check_sky_pages(expected[second], found, eps_deg=SKY_MIN_ELEVATION_DEG)
        if not check["ok"]:
            raise RuntimeError(f"{collection.name}, second {second}: wrong satellites, {check}")

        rows.append(
            {
                "second": second,
                "satellites": sum(len(page) for page, _ in pages),
                "first_page_ms": times_ms[0],
                "total_ms": sum(times_ms),
                "page_ms": times_ms,
            }
        )

    return rows


def write_table(results: Results) -> None:
    """Write the latencies as a Markdown table."""

    rows = results.read("latency.jsonl")
    lines = []

    for index in dict.fromkeys(row["index"] for row in rows):
        selected = [row for row in rows if row["index"] == index]
        first = latency_summary([row["first_page_ms"] for row in selected])
        total = latency_summary([row["total_ms"] for row in selected])
        pages = sum(len(row["page_ms"]) for row in selected) / len(selected)
        lines.append(
            [index, *(f"{s[key]:.0f}" for s in (first, total) for key in ("p50_ms", "p95_ms")), f"{pages:.1f}"]
        )

    header = ["index", "first page p50 (ms)", "p95", "all pages p50 (ms)", "p95", "pages"]
    results.write_text("summary.md", "# Whole sky", markdown_table(header, lines))


def main(collection: str, indexes: list[str]) -> None:
    """Measure the indexes one after the other; the last one stays on the collection."""

    results = Results("whole_sky")
    client = admin_client()
    record_run(client, results, collection=collection, indexes=indexes)
    results.path("latency.jsonl").unlink(missing_ok=True)

    target = bench_db(client)[collection]
    observer = request_observer(load_requests()[0])
    expected = visible_satellites(observer)

    for index in indexes:
        log.info("index %s: %s", index, use_index(target, index))

        for row in measure_index(target, observer, expected):
            results.append("latency.jsonl", {"index": index, **row})

    write_table(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Latency of the whole sky.")
    parser.add_argument("--collection", default="history", help="collection to query (default: %(default)s)")
    parser.add_argument(
        "--indexes",
        nargs="+",
        choices=INDEXES,
        default=["prod", TIMEFIRST_INDEX_NAME],
        help="indexes to compare (default: %(default)s)",
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
