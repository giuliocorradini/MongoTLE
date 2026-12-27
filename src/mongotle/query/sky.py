"""sky.py

All the satellites above a minimum elevation at a given instant, in pages.

The pages are rings around the zenith: after a page that ends at the zenith distance ``z``, the client has
received every satellite closer to the zenith than ``z``. The server keeps no state between two pages, since the
cursor holds the distance already served.

MongoDB orders the satellites by their distance from the zenith seen from the centre of the Earth, ``gamma``,
while the pages are ordered by the distance seen by the observer, ``z``. Within a tier the first one gives a safe
limit on the second one, and the exact elevation is computed on the client.
"""

import base64
import hashlib
import json
import math
from datetime import datetime
from typing import NamedTuple

import numpy as np
from pymongo.collection import Collection

from ..config import SEGMENT_SECONDS
from ..times import as_utc, utc_times
from .geometry import (
    CONE_MARGIN_RAD,
    GEODETIC_MARGIN_RAD,
    Observer,
    angle_between,
    doc_vertices,
    interpolate_vertices,
    max_arc_rad,
    motion_seconds,
    observer_icrf_km,
    tier_shells,
    unit,
    vec_to_lonlat,
    zenith_icrf,
)
from .pipelines import sky_pipeline

CURSOR_VERSION = 1
DEFAULT_EPS_DEG = 15.0  # minimum elevation
DEFAULT_TIER_LIMIT = 100  # documents per tier in a page


class SkyPage(NamedTuple):
    """Satellites of a page, zenith distance where it ends (degrees), cursor of the next page if there is one."""

    rows: list[dict]
    boundary_deg: float
    next_cursor: str | None


def gamma(z, r_km: float, r_obs_km: float):
    """Geocentric distance from the zenith of a satellite at radius ``r_km`` seen at zenith distance ``z`` (rad)."""

    return z - np.arcsin(np.clip(r_obs_km * np.sin(z) / r_km, -1.0, 1.0))


def z_for_gamma(target: float, r_km: float, r_obs_km: float) -> float:
    """Inverse of :func:`gamma`: largest ``z`` in [0, pi/2] with ``gamma(z) <= target``, by bisection."""

    if target <= 0.0:
        return 0.0

    if target >= gamma(math.pi / 2, r_km, r_obs_km):
        return math.pi / 2

    low, high = 0.0, math.pi / 2

    for _ in range(80):
        middle = 0.5 * (low + high)

        if gamma(middle, r_km, r_obs_km) <= target:
            low = middle
        else:
            high = middle

    return low


def request_hash(observer: Observer, t: datetime, eps_deg: float) -> str:
    """Identifier of a request, stored in its cursors."""

    request = [observer.lat_deg, observer.lon_deg, observer.alt_m, as_utc(t).isoformat(), eps_deg]
    return hashlib.sha256(json.dumps(request, separators=(",", ":")).encode()).hexdigest()[:16]


def encode_cursor(request: str, z_done: float) -> str:
    """Opaque cursor with the identifier of the request and the zenith distance already served (rad)."""

    payload = json.dumps({"v": CURSOR_VERSION, "h": request, "z": z_done}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(cursor: str, request: str) -> float:
    """Zenith distance already served; raises ``ValueError`` if the cursor is not valid for this request."""

    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        version, owner, z_done = payload["v"], payload["h"], float(payload["z"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"malformed cursor: {exc}") from exc

    if version != CURSOR_VERSION:
        raise ValueError(f"unsupported cursor version {version}")

    if owner != request:
        raise ValueError("the cursor belongs to another request (observer, instant or minimum elevation differ)")

    if not 0.0 <= z_done <= math.pi / 2:
        raise ValueError("cursor out of range")

    return z_done


def mongo_fetch(collection: Collection, t: datetime):
    """Function ``fetch(tier, zenith, min_distance, max_distance, limit)`` that queries one tier."""

    def fetch(tier, zenith, min_distance, max_distance, limit):
        return list(collection.aggregate(sky_pipeline(tier, zenith, min_distance, max_distance, limit, t)))

    return fetch


def _observed(doc: dict, t: datetime, observer_km: np.ndarray, zenith: np.ndarray) -> tuple[float, dict]:
    """Zenith distance (rad) of a candidate at instant ``t``, with its row for the client."""

    elapsed = np.clip((t - as_utc(doc["seg_start"])).total_seconds(), 0.0, SEGMENT_SECONDS)
    directions, ranges = interpolate_vertices(doc_vertices(doc), np.array([elapsed]))
    line_of_sight = ranges[0] * directions[0] - observer_km
    z = float(angle_between(unit(line_of_sight), zenith))

    return z, {
        "norad_id": doc["norad_id"],
        "name": doc.get("name"),
        "tier": doc["tier"],
        "z_deg": math.degrees(z),
        "elevation_deg": 90.0 - math.degrees(z),
        "range_km": float(np.linalg.norm(line_of_sight)),
    }


def sky_page(
    collection: Collection | None,
    observer: Observer,
    t: datetime,
    eps_deg: float = DEFAULT_EPS_DEG,
    cursor: str | None = None,
    tier_limit: int = DEFAULT_TIER_LIMIT,
    *,
    fetch=None,
    geometry: str = "point",
) -> SkyPage:
    """One page of the satellites above ``eps_deg``, ordered by zenith distance.

    ``cursor`` comes from the previous page. ``fetch`` replaces the access to MongoDB (see :func:`mongo_fetch`).
    ``geometry`` ("point" or "linestring") must match the collection.
    """

    t = as_utc(t)
    request = request_hash(observer, t, eps_deg)
    z_done = decode_cursor(cursor, request) if cursor else 0.0
    z_max = math.pi / 2 - math.radians(eps_deg)

    if z_done >= z_max:
        return SkyPage([], math.degrees(z_max), None)

    times = utc_times(t, [0.0])
    observer_km = observer_icrf_km(observer, times)[0]
    zenith = zenith_icrf(observer, times)[0]

    r_obs = float(np.linalg.norm(observer_km))
    lon, lat = vec_to_lonlat(observer_km)

    fetch = fetch or mongo_fetch(collection, t)
    motion_s = motion_seconds(geometry)

    def query_tier(tier: str, inner: float, outer: float, limit: int) -> tuple[list, float]:
        """Candidates of a tier and zenith distance within which they are certainly complete."""

        margin = GEODETIC_MARGIN_RAD + max_arc_rad(inner, motion_s) + CONE_MARGIN_RAD
        min_distance = max(0.0, float(gamma(z_done, inner, r_obs)) - margin)
        max_distance = min(math.pi, float(gamma(z_max, outer, r_obs)) + margin)

        docs = fetch(tier, (float(lon), float(lat)), min_distance, max_distance, limit)
        candidates = [_observed(doc, t, observer_km, zenith) for doc in docs]

        if len(docs) < limit:
            return candidates, z_max

        return candidates, z_for_gamma(max(doc["dist_rad"] for doc in docs) - margin, outer, r_obs)

    shells = {tier: (inner, outer) for tier, inner, outer in tier_shells()}
    limits = dict.fromkeys(shells, tier_limit)
    results = {tier: query_tier(tier, *shell, tier_limit) for tier, shell in shells.items()}

    while True:
        # The page ends where the first tier stops being complete
        last_tier = min(results, key=lambda tier: results[tier][1])
        z_end = min(results[last_tier][1], z_max)
        if z_end > z_done:
            break

        limits[last_tier] *= 2  # the page would be empty: ask that tier for more documents
        results[last_tier] = query_tier(last_tier, *shells[last_tier], limits[last_tier])

    is_last = z_end >= z_max
    in_page = {}  # one row per satellite: at the boundary between two tiers it may be found twice

    for z, row in sorted(
        (candidate for candidates, _ in results.values() for candidate in candidates),
        key=lambda candidate: (candidate[0], candidate[1]["norad_id"]),
    ):
        if z_done <= z < z_end or (is_last and z == z_max):
            in_page.setdefault(row["norad_id"], row)

    next_cursor = None if is_last else encode_cursor(request, z_end)
    return SkyPage(list(in_page.values()), math.degrees(z_end), next_cursor)


def sky_all(
    collection: Collection | None,
    observer: Observer,
    t: datetime,
    eps_deg: float = DEFAULT_EPS_DEG,
    tier_limit: int = DEFAULT_TIER_LIMIT,
    *,
    fetch=None,
) -> list[list[dict]]:
    """Every page, one after the other."""

    pages, cursor = [], None

    while True:
        rows, _, cursor = sky_page(collection, observer, t, eps_deg, cursor, tier_limit, fetch=fetch)
        pages.append(rows)

        if cursor is None:
            return pages
