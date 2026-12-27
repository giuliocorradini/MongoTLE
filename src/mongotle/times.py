"""times.py

Conversion of UTC datetimes into the time scales used to propagate the orbits and to rotate the Earth.
"""

from datetime import UTC, datetime
from functools import lru_cache

import numpy as np
from skyfield.api import load


@lru_cache(maxsize=1)
def timescale():
    """Skyfield timescale from the bundled data, without network access."""

    return load.timescale(builtin=True)


def as_utc(dt: datetime) -> datetime:
    """Datetime in UTC; without a time zone it is already UTC, as returned by pymongo."""

    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def utc_times(t0: datetime, offsets_s):
    """Skyfield times at ``t0`` plus the offsets in seconds."""

    t0 = as_utc(t0)
    seconds = t0.second + t0.microsecond / 1e6 + np.asarray(offsets_s, dtype=float)
    return timescale().utc(t0.year, t0.month, t0.day, t0.hour, t0.minute, seconds)
