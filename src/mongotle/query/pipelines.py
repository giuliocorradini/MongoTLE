"""pipelines.py

The MongoDB queries of the project, as they are sent to the server:

1. satellites in a telescope field: ``$or`` with one branch per altitude tier, each with ``$geoWithin`` and time;
2. all the satellites in the sky: ``$geoNear``, one independent query per altitude tier;
3. track of one satellite: ``find`` by satellite and time;
4. segments per altitude tier over time: ``$group``.

The first two use the index ``{tier: 1, seg_start: 1, location: "2dsphere"}``.
"""

from datetime import datetime, timedelta

from ..config import SEGMENT_SECONDS
from ..times import as_utc
from .geometry import Cone

SEGMENT = timedelta(seconds=SEGMENT_SECONDS)


FOV_FIELDS = {
    "norad_id": 1,
    "name": 1,
    "tier": 1,
    "seg_start": 1,
    "alt_km_mean": 1,
    "track": 1,
    "location": 1,
    "range_km": 1,  # only in the documents with a LineString
}


def _during(t0: datetime, window_s: float) -> dict:
    """Segments that overlap the exposure: the one in progress at ``t0`` started up to 30 s earlier."""

    t0 = as_utc(t0)
    return {
        "$gte": t0 - SEGMENT,
        "$lt": t0 + timedelta(seconds=window_s),
    }


def _inside(cone: Cone) -> dict:
    """Positions inside the search cone of a tier (a spherical cap: centre in degrees, radius in radians)."""

    return {
        "$geoWithin": {
            "$centerSphere": [[cone.lon_deg, cone.lat_deg], cone.radius_rad],
        }
    }


def fov_pipeline(cones: list[Cone], t0: datetime, window_s: float) -> list[dict]:
    """Segments that may cross the field during the exposure, with one ``$or`` branch per tier.

    The time is repeated in every branch because MongoDB plans each branch on its own: this way every index
    scan is limited to the exposure.
    """

    during = _during(t0, window_s)
    return [
        {
            "$match": {
                "$or": [
                    {
                        "tier": cone.tier,
                        "location": _inside(cone),
                        "seg_start": during,
                    }
                    for cone in cones
                ]
            }
        },
        {"$project": FOV_FIELDS},
    ]


def fov_pipeline_time_outside(cones: list[Cone], t0: datetime, window_s: float) -> list[dict]:
    """Same result as :func:`fov_pipeline` with the time written once, outside ``$or``.

    Kept for the experiment that compares the two forms: here no index scan is limited in time.
    """

    return [
        {
            "$match": {
                "seg_start": _during(t0, window_s),
                "$or": [
                    {
                        "tier": cone.tier,
                        "location": _inside(cone),
                    }
                    for cone in cones
                ],
            }
        },
        {"$project": FOV_FIELDS},
    ]


SKY_FIELDS = {
    "norad_id": 1,
    "name": 1,
    "tier": 1,
    "seg_start": 1,
    "dist_rad": 1,
    "track": 1,
    "location": 1,
    "range_km": 1,
}


def sky_pipeline(
    tier: str, zenith: tuple[float, float], min_distance: float, max_distance: float, limit: int, t: datetime
) -> list[dict]:
    """Satellites of one tier at instant ``t`` in a ring around the zenith, from the closest to the farthest.

    ``zenith`` is ``(lon, lat)`` in degrees, the distances are in radians. ``$geoNear`` must be the first stage
    and cannot be used inside ``$or``, hence one query per tier.
    """

    t = as_utc(t)
    return [
        {
            "$geoNear": {
                "near": list(zenith),
                "spherical": True,
                "distanceField": "dist_rad",
                "key": "location",
                "minDistance": min_distance,
                "maxDistance": max_distance,
                "query": {
                    "tier": tier,
                    "seg_start": {"$gt": t - SEGMENT, "$lte": t},
                },
            }
        },
        {"$limit": limit},
        {"$project": SKY_FIELDS},
    ]


TRACK_FIELDS = {"norad_id": 1, "seg_start": 1, "track": 1, "location": 1}


def track_filter(norad_id: int, t0: datetime, t1: datetime) -> dict:
    """Filter of the segments of one satellite that start in ``[t0, t1)``."""

    return {
        "norad_id": norad_id,
        "seg_start": {"$gte": as_utc(t0), "$lt": as_utc(t1)},
    }


def tier_counts_pipeline(t0: datetime, t1: datetime) -> list[dict]:
    """Number of segments per tier and interval of 10 minutes in ``[t0, t1)``.

    The first ``$project`` keeps only indexed fields, so an index on ``{seg_start, tier}`` covers the query.
    """

    return [
        {
            "$match": {
                "seg_start": {"$gte": as_utc(t0), "$lt": as_utc(t1)},
            }
        },
        {"$project": {"seg_start": 1, "tier": 1, "_id": 0}},
        {
            "$group": {
                "_id": {
                    "tier": "$tier",
                    "bin": {"$dateTrunc": {"date": "$seg_start", "unit": "minute", "binSize": 10}},
                },
                "n": {"$sum": 1},
            }
        },
        {"$sort": {"_id.bin": 1, "_id.tier": 1}},
    ]
