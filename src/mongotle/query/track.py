"""track.py

Track of one satellite over time.
"""

from datetime import datetime

from pymongo.collection import Collection

from .pipelines import TRACK_FIELDS, track_filter


def find_track(collection: Collection, norad_id: int, t0: datetime, t1: datetime, *, hint=None) -> list[dict]:
    """Segments of a satellite that start in ``[t0, t1)``, in order of time."""

    cursor = collection.find(track_filter(norad_id, t0, t1), TRACK_FIELDS).sort("seg_start", 1)
    return list(cursor.hint(hint) if hint else cursor)
