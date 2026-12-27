"""results.py

Files written by the benchmarks: one directory per experiment under ``bench_out/`` (or the directory in the
environment variable ``BENCH_OUT``), with JSON lines for the raw measurements and Markdown for the tables.
"""

import json
import statistics
from collections.abc import Iterable, Sequence
from pathlib import Path

from ..config import BENCH_OUT

MIB = 2**20


class Results:
    """Output directory of one experiment."""

    def __init__(self, name: str):

        self.directory = BENCH_OUT / name
        self.directory.mkdir(parents=True, exist_ok=True)

    def path(self, name: str) -> Path:
        """Path of a file of the experiment."""

        return self.directory / name

    def append(self, name: str, row: dict) -> None:
        """Append one measurement to a JSON lines file, so that an interrupted run loses nothing."""

        with self.path(name).open("a") as file:
            file.write(json.dumps(row, default=str) + "\n")

    def read(self, name: str) -> list[dict]:
        """Rows of a JSON lines file, empty if it does not exist."""

        path = self.path(name)
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def write_json(self, name: str, content: dict | list) -> None:
        """Write a JSON file."""

        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content, indent=1, default=str) + "\n")

    def write_text(self, name: str, *blocks: str) -> None:
        """Write a text file made of blocks separated by an empty line."""

        self.path(name).write_text("\n\n".join(blocks) + "\n")


def percentile(values: Iterable[float], fraction: float) -> float:
    """Nearest-rank percentile."""

    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


def latency_summary(values_ms: Sequence[float]) -> dict:
    """Median, 95th percentile and extremes of a series of latencies in milliseconds."""

    return {
        "n": len(values_ms),
        "p50_ms": statistics.median(values_ms),
        "p95_ms": percentile(values_ms, 0.95),
        "min_ms": min(values_ms),
        "max_ms": max(values_ms),
    }


def markdown_table(header: Sequence[str], rows: Iterable[Sequence]) -> str:
    """Render a Markdown table."""

    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(str(cell) for cell in line) + " |" for line in lines)
