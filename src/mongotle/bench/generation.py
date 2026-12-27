"""generation.py

Documents generated per second, from the orbital elements to the document, without a database: with one process and
with one per CPU.

Example:
    python -m mongotle.bench.generation --segments 63 313
"""

import argparse
import logging
import os
import resource
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor

from ..fetch import load_snapshot
from ..propagate import Window
from ..tle import TLERecord
from .dataset import SATELLITES_PER_TASK, dataset_window, documents_with_id
from .environment import record_run
from .mongo import admin_client
from .results import Results, markdown_table

log = logging.getLogger(__name__)

SEGMENTS = [63, 313]  # per satellite

_worker: dict = {}


def _init_worker(window: Window) -> None:
    _worker.update(window=window, times=window.times())


def _count_documents(record: TLERecord) -> int:
    return sum(1 for _ in documents_with_id(record, _worker["window"], _worker["times"]))


def _children_cpu_s() -> float:
    """CPU time of the processes that have ended."""

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def measure(records: Sequence[TLERecord], segments: int, processes: int) -> dict:
    """Generate the documents of every satellite and discard them."""

    cpu_before, started = _children_cpu_s(), time.perf_counter()
    initargs = (dataset_window(0, segments),)

    with ProcessPoolExecutor(processes, initializer=_init_worker, initargs=initargs) as pool:
        n_documents = sum(pool.map(_count_documents, records, chunksize=SATELLITES_PER_TASK))

    return {
        "segments": segments,
        "processes": processes,
        "documents": n_documents,
        "wall_s": time.perf_counter() - started,
        "cpu_s": _children_cpu_s() - cpu_before,
    }


def write_table(results: Results, rows: list[dict]) -> None:
    """Write the throughput as a Markdown table."""

    lines = [
        [
            *(row["segments"], row["processes"], row["documents"]),
            *(f"{row['wall_s']:.1f}", f"{row['cpu_s']:.1f}", f"{row['documents'] / row['wall_s']:.0f}"),
        ]
        for row in rows
    ]
    header = ["segments", "processes", "documents", "time (s)", "CPU (s)", "documents/s"]
    results.write_text("summary.md", "# Generation of the documents", markdown_table(header, lines))


def main(segments: list[int]) -> None:
    """Measure every number of segments with one process and with one per CPU."""

    results = Results("generation")
    record_run(admin_client(), results, segments=segments)
    records = load_snapshot()
    rows = []

    for n_segments in segments:
        for processes in (1, os.cpu_count()):
            rows.append(measure(records, n_segments, processes))
            log.info("%d segments, %d processes: %.1f s", n_segments, processes, rows[-1]["wall_s"])

    results.write_json("throughput.json", rows)
    write_table(results, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Documents generated per second.")
    parser.add_argument(
        "--segments", type=int, nargs="+", default=SEGMENTS, help="30 s segments per satellite (default: %(default)s)"
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
