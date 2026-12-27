"""explain.py

Execution plan of a query, reduced to what the experiments compare: stages, indexes, keys and documents examined.
"""

from collections.abc import Iterator

from pymongo.collection import Collection


def _nested(node) -> Iterator[dict]:
    """Every dictionary in ``node``, at any depth of nested dictionaries and lists."""

    if isinstance(node, dict):
        yield node

        for value in node.values():
            yield from _nested(value)
    elif isinstance(node, list):
        for value in node:
            yield from _nested(value)


def find_values(node, key: str) -> Iterator:
    """Every value stored under ``key``."""

    return (document[key] for document in _nested(node) if key in document)


def index_scans(node) -> Iterator[dict]:
    """Every ``IXSCAN`` stage of a plan."""

    return (document for document in _nested(node) if document.get("stage") == "IXSCAN")


def time_is_bounded(plan: dict) -> bool:
    """Whether every index scan of the plan reads only a range of ``seg_start``."""

    bounds = [scan["indexBounds"].get("seg_start", []) for scan in index_scans(plan)]
    return bool(bounds) and all(b and "MinKey" not in str(b) for b in bounds)


def explain_command(collection: Collection, command: dict) -> dict:
    """Run a ``find`` or ``aggregate`` command and summarize its plan and its execution."""

    output = collection.database.command({"explain": command, "verbosity": "executionStats"})
    plan = next(find_values(output, "winningPlan"))
    execution = next(find_values(output, "executionStats"))
    return {
        "stages": list(find_values(plan, "stage")),
        "indexes": sorted(set(find_values(plan, "indexName"))),
        "time_bounded": time_is_bounded(plan),
        "keys_examined": execution["totalKeysExamined"],
        "docs_examined": execution["totalDocsExamined"],
        "returned": execution["nReturned"],
        "execution_ms": execution["executionTimeMillis"],
        "plan": plan,
    }


def explain_pipeline(collection: Collection, pipeline: list[dict], **options) -> dict:
    """Execution plan of an aggregation; ``options`` are those of the command, such as ``hint``."""

    return explain_command(collection, {"aggregate": collection.name, "pipeline": pipeline, "cursor": {}, **options})
