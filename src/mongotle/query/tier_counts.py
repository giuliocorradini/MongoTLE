"""tier_counts.py

Number of stored segments per altitude tier over time.
"""

from datetime import datetime

from pymongo.collection import Collection

from .pipelines import tier_counts_pipeline


def count_by_tier(collection: Collection, t0: datetime, t1: datetime, *, hint=None) -> list[dict]:
    """Rows ``{bin, tier, n}``: segments of each tier in every interval of 10 minutes in ``[t0, t1)``."""

    options = {"hint": hint} if hint else {}
    return [{**row["_id"], "n": row["n"]} for row in collection.aggregate(tier_counts_pipeline(t0, t1), **options)]
