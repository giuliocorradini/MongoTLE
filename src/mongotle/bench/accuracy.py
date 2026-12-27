"""accuracy.py

Accuracy of the telescope field and whole-sky queries against the independent reference.

It generates a set of requests built to stress the weak points of the query, with their reference answers (kept in
the output directory and reused), loads 63 segments per satellite twice, with a Point and with a LineString for every
segment, runs the requests on both collections and counts what the first stage (database) and the refinement
(client) miss or add. The whole sky is read page by page and compared with the reference too.

Example:
    python -m mongotle.bench.accuracy --geometries point line
"""

import argparse
import json
import logging
from collections.abc import Sequence
from functools import partial

from pymongo import MongoClient
from pymongo.collection import Collection

from ..config import SNAPSHOT_EPOCH, TIMEFIRST_INDEX_NAME
from ..fetch import load_snapshot
from ..propagate import Window
from ..query.sky import mongo_fetch, sky_page
from ..tle import TLERecord
from ..validation import reference
from ..validation.correctness import (
    SEED,
    aggregate,
    check_sky_pages,
    evaluate_request,
    generate_requests,
    reference_answers,
)
from .dataset import (
    BYTES_PER_DOCUMENT,
    insert_positions,
    load_segments,
    use_index,
)
from .environment import record_run, require_space
from .mongo import admin_client, bench_db, checkpoint, storage_stats
from .results import MIB, Results, markdown_table
from .workload import request_observer, request_plan, sky_time

log = logging.getLogger(__name__)

SEGMENTS = 63  # per satellite: half an hour
GEOMETRIES = {"point": "point", "line": "linestring"}  # name of the collection -> geometry of the documents
# Page sizes of the whole sky, each with the number of instants it is run on (None: all). The queries on lines are
# so much slower that the small pages are only tried on two instants.
SKY_PAGE_SIZES = {"point": {100: None, 3: None}, "line": {100: None, 10: 2}}
UNPAGED = 10**6  # a page size that returns everything at once


def reference_data(results: Results) -> tuple[list[dict], list[dict], list[dict]]:
    """Requests and reference answers (field and whole sky), computed if the output directory lacks them."""

    names = ("requests.json", "reference.json", "reference_sky.json")

    if not all(results.path(name).exists() for name in names):
        log.info("generating the requests and their reference answers")
        catalog = reference.Catalog()
        requests = generate_requests(catalog)
        fields, sky = reference_answers(catalog, requests)

        epoch = reference.iso(0)
        results.write_json(names[0], {"epoch": epoch, "seed": SEED, "requests": requests})
        results.write_json(names[1], {"epoch": epoch, "results": fields})
        results.write_json(names[2], {"epoch": epoch, "results": sky})

    requests, fields, sky = (json.loads(results.path(name).read_text()) for name in names)
    return requests["requests"], fields["results"], sky["results"]


def load_lines(collection: Collection, records: Sequence[TLERecord]) -> None:
    """Load the collection with a LineString for every segment, unless it is already complete."""

    expected = len(records) * SEGMENTS

    if collection.estimated_document_count() == expected:
        return

    require_space(BYTES_PER_DOCUMENT * expected)
    collection.drop()
    log.info("%s: loading %d documents", collection.name, expected)

    insert_positions(collection, records, Window(SNAPSHOT_EPOCH, SEGMENTS, geometry="linestring"))


def prepare(client: MongoClient, geometry: str) -> tuple[Collection, dict]:
    """Loaded and indexed collection of a geometry, with its sizes."""

    collection = bench_db(client)[f"accuracy_{geometry}"]
    records = load_snapshot()

    if geometry == "point":
        load_segments(collection, records, SEGMENTS, None)
    else:
        load_lines(collection, records)

    use_index(collection, TIMEFIRST_INDEX_NAME)
    checkpoint(client)
    stats = storage_stats(collection)
    sizes = {
        "documents": stats["count"],
        "index_bytes": stats["indexSizes"][TIMEFIRST_INDEX_NAME],
        "all_indexes_bytes": stats["totalIndexSize"],
    }

    return collection, sizes


def run_field(collection: Collection, request: dict, answer: dict, geometry: str) -> dict:
    """Run one field request and compare it with its reference answer."""

    plan = request_plan(request, geometry=GEOMETRIES[geometry])
    documents = plan.run(collection)

    transits = [
        {
            "norad_id": row["norad_id"],
            "entry_s": reference.from_utc(row["ingress"]),
            "exit_s": reference.from_utc(row["egress"]),
        }
        for row in plan.refine(documents)
    ]
    compared = evaluate_request(answer, {document["norad_id"] for document in documents}, transits)
    return {"case": request["case"], **compared}


def _traverse(collection: Collection, answer: dict, geometry: str, page_size: int, fetch) -> list[tuple]:
    """Every page of the whole sky, as ``(rows, boundary)`` with rows ``(norad_id, z_deg)``."""

    observer = request_observer(answer)
    pages, cursor = [], None

    while not pages or cursor is not None:
        rows, boundary, cursor = sky_page(
            collection,
            observer,
            sky_time(answer["t_s"]),
            answer["eps_deg"],
            cursor,
            page_size,
            fetch=fetch,
            geometry=GEOMETRIES[geometry],
        )
        pages.append(([(row["norad_id"], row["z_deg"]) for row in rows], boundary))

    return pages


def check_sky(collection: Collection, answer: dict, geometry: str, page_size: int) -> dict:
    """Read the whole sky twice in pages and once in a single page, and compare with the reference."""

    fetch = mongo_fetch(collection, sky_time(answer["t_s"]))
    limits = []

    def recording_fetch(tier, zenith, min_distance, max_distance, limit):

        limits.append(limit)

        return fetch(tier, zenith, min_distance, max_distance, limit)

    traverse = partial(_traverse, collection, answer, geometry, fetch=recording_fetch)
    pages = traverse(page_size)
    repeated = traverse(page_size)
    doubled = max(limits) > page_size

    unpaged = traverse(UNPAGED)
    satellites = [sorted(n for rows, _ in traversal for n, _ in rows) for traversal in (pages, unpaged)]

    check = check_sky_pages(answer["rows"], pages, eps_deg=answer["eps_deg"])

    return {
        "id": answer["id"],
        "page_size": page_size,
        "repeatable": pages == repeated,
        "same_as_unpaged": len(unpaged) == 1 and satellites[0] == satellites[1],
        "doubled": doubled,
        "satellites": len(satellites[0]),
        **check,
    }


def measure_geometry(client: MongoClient, results: Results, geometry: str, limit: int | None, data: tuple) -> None:
    """Run the field requests and the whole sky on the collection of one geometry."""

    requests, fields, sky = data

    for name in (f"fov_{geometry}.jsonl", f"sky_{geometry}.jsonl", f"index_{geometry}.json"):
        results.path(name).unlink(missing_ok=True)

    collection, sizes = prepare(client, geometry)
    answers = {answer["id"]: answer for answer in fields}
    log.info("%s: field requests", geometry)

    for request in requests[:limit]:
        results.append(f"fov_{geometry}.jsonl", run_field(collection, request, answers[request["id"]], geometry))

    for page_size, instants in SKY_PAGE_SIZES[geometry].items():
        log.info("%s: whole sky, pages of %d", geometry, page_size)

        for answer in sky[:instants][:limit]:
            results.append(f"sky_{geometry}.jsonl", check_sky(collection, answer, geometry, page_size))

    results.write_json(f"index_{geometry}.json", sizes)


def _count(totals: dict, name: str) -> str:
    return f"{totals[name]} (+{totals[name + '_border']} borderline)"


def field_table(results: Results, geometries: list[str]) -> str:
    """Comparison of the field requests with the reference."""

    lines = []

    for geometry in geometries:
        totals = aggregate(results.read(f"fov_{geometry}.jsonl"))
        errors = [
            "-" if totals[key] is None else f"{totals[key] * 1000:.{digits}f}"
            for key, digits in (("error_median_s", 2), ("error_max_s", 1))
        ]
        lines.append(
            [
                geometry,
                totals["requests"],
                totals["transits"],
                totals["transits_border"],
                _count(totals, "lost_first"),
                _count(totals, "lost_refine"),
                _count(totals, "false"),
                f"{totals['mean_candidates']:.0f}",
                *errors,
            ]
        )

    header = ["geometry", "requests", "transits", "borderline transits", "lost by the first stage"]
    header += ["lost by the refinement", "false positives", "candidates (mean)", "error median (ms)", "error max (ms)"]
    return markdown_table(header, lines)


def sky_table(results: Results, geometries: list[str]) -> str:
    """Checks of the whole sky, per page size; the failed ones are listed below the table."""

    lines, failures = [], []

    for geometry in geometries:
        rows = results.read(f"sky_{geometry}.jsonl")
        for page_size in dict.fromkeys(row["page_size"] for row in rows):
            selected = [row for row in rows if row["page_size"] == page_size]
            counts = [sum(row[key] for row in selected) for key in ("ok", "repeatable", "same_as_unpaged")]
            pages = sum(row["n_pages"] for row in selected)
            doubled = sum(row["doubled"] for row in selected)
            lines.append([geometry, page_size, len(selected), *counts, pages, doubled])

        failures += [
            f"- {geometry}, pages of {row['page_size']}, {row['id']}: missing {row['missing']}, extra {row['extra']}"
            for row in rows
            if not (row["ok"] and row["repeatable"] and row["same_as_unpaged"])
        ]

    header = ["geometry", "page size", "traversals", "correct", "repeatable", "equal to a single page", "pages"]
    table = markdown_table([*header, "with a doubled limit"], lines)
    return "\n".join([table, "", *failures]).rstrip()


def size_table(results: Results, geometries: list[str]) -> str:
    """Size of the indexes of the two collections."""

    lines = []

    for geometry in geometries:
        sizes = json.loads(results.path(f"index_{geometry}.json").read_text())
        lines.append(
            [
                geometry,
                sizes["documents"],
                f"{sizes['index_bytes'] / MIB:.1f}",
                f"{sizes['all_indexes_bytes'] / MIB:.1f}",
            ]
        )

    return markdown_table(["geometry", "documents", f"{TIMEFIRST_INDEX_NAME} index (MiB)", "all indexes (MiB)"], lines)


def write_summary(results: Results) -> None:
    """Write the tables of the geometries measured so far."""

    measured = [geometry for geometry in GEOMETRIES if results.path(f"index_{geometry}.json").exists()]
    results.write_text(
        "summary.md",
        "# Accuracy",
        "Telescope fields. Borderline: within 1' of the edge of the field or 1 s of an end of the exposure. "
        "Errors: entry and exit instants against the reference.",
        field_table(results, measured),
        "Whole sky.",
        sky_table(results, measured),
        "Indexes.",
        size_table(results, measured),
    )


def main(geometries: list[str], limit: int | None) -> None:
    """Measure the accuracy on the collections of the given geometries, then write the tables."""

    results = Results("accuracy")
    client = admin_client()
    record_run(client, results, geometries=geometries, limit=limit)
    data = reference_data(results)

    for geometry in geometries:
        measure_geometry(client, results, geometry, limit, data)

    write_summary(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Accuracy of the queries against the independent reference.")
    parser.add_argument("--geometries", nargs="+", choices=GEOMETRIES, default=list(GEOMETRIES), help="default: all")
    parser.add_argument("--limit", type=int, help="use only the first requests (default: all)")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
