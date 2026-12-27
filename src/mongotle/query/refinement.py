"""refinement.py

Second stage of the query on a telescope field, on the client: which candidates really cross the field, and when.

Every track is interpolated at steps of one second, projected on the plane of the image as seen by the observer,
and clipped against the rectangle of the field.
"""

import math
from collections import defaultdict
from datetime import datetime, timedelta

import numpy as np

from ..config import SEGMENT_SECONDS
from ..times import as_utc
from .geometry import doc_vertices, interpolate_vertices, unit


def focal_axes(pointing: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """East and north unit vectors of the image, which has the north up."""

    east = np.cross([0.0, 0.0, 1.0], pointing)
    if np.linalg.norm(east) < 1e-12:  # at a celestial pole the north is undefined: choose an axis
        east = np.cross([1.0, 0.0, 0.0], pointing)

    east = east / np.linalg.norm(east)
    return east, np.cross(pointing, east)


def gnomonic(directions: np.ndarray, pointing: np.ndarray, east: np.ndarray, north: np.ndarray):
    """Project directions on the plane of the image, where great circles are straight lines.

    Returns ``(x, y, valid)``: the directions behind the telescope are not valid.
    """

    depth = directions @ pointing
    valid = depth > 1e-6
    depth = np.where(valid, depth, 1.0)
    return (directions @ east) / depth, (directions @ north) / depth, valid


def clip_segments(x0, y0, x1, y1, half_width: float, half_height: float, s_max=1.0):
    """Clip straight segments against the field with the Liang-Barsky algorithm.

    The points of a segment are ``(1 - s) * start + s * end``, with ``s`` from 0 to ``s_max``. Returns
    ``(hit, s_in, s_out)``: whether the segment crosses the field and the interval of ``s`` inside it.
    """

    x0, y0, x1, y1 = (np.asarray(a, dtype=float) for a in (x0, y0, x1, y1))
    dx, dy = x1 - x0, y1 - y0

    s_in = np.zeros_like(x0)
    s_out = np.broadcast_to(np.asarray(s_max, dtype=float), x0.shape).copy()
    hit = np.ones(x0.shape, dtype=bool)

    for p, q in ((-dx, x0 + half_width), (dx, half_width - x0), (-dy, y0 + half_height), (dy, half_height - y0)):
        parallel = p == 0
        hit &= ~(parallel & (q < 0))

        s = q / np.where(parallel, 1.0, p)
        s_in = np.where(p < 0, np.maximum(s_in, s), s_in)
        s_out = np.where(p > 0, np.minimum(s_out, s), s_out)

    return hit & (s_in <= s_out), s_in, s_out


def _min_distance_from_centre(x0, y0, x1, y1, s_in, s_out) -> float:
    """Smallest distance from the centre of the field on the clipped segments."""

    dx, dy = x1 - x0, y1 - y0
    length2 = dx * dx + dy * dy
    closest = np.where(length2 > 0, -(x0 * dx + y0 * dy) / np.where(length2 > 0, length2, 1.0), 0.0)
    s = np.clip(closest, s_in, s_out)
    return float(np.hypot(x0 + s * dx, y0 + s * dy).min())


def refine_candidates(
    docs: list[dict],
    t0: datetime,
    window_s: float,
    fov_arcmin: tuple[float, float],
    pointing: np.ndarray,
    observer_km: np.ndarray,
) -> list[dict]:
    """Transits of the satellites whose track, as seen by the observer, really crosses the field.

    ``fov_arcmin`` is the height and the width of the field, ``pointing`` the unit vector of its centre and
    ``observer_km`` the position of the observer at every second of the exposure.
    """

    satellites = {}
    samples = defaultdict(dict)  # satellite -> {second of the exposure: (x, y, valid)}

    for doc, seconds, projected in _project_candidates(docs, t0, pointing, observer_km):
        satellites.setdefault(doc["norad_id"], {"name": doc.get("name"), "tier": doc.get("tier")})
        samples[doc["norad_id"]].update(zip(seconds, projected, strict=True))

    rows = [
        {"norad_id": norad_id, **satellite, **transit}
        for norad_id, satellite in satellites.items()
        for transit in _transits(samples[norad_id], t0, window_s, fov_arcmin)
    ]
    return sorted(rows, key=lambda row: (row["ingress"], row["norad_id"]))


def _project_candidates(docs: list[dict], t0: datetime, pointing: np.ndarray, observer_km: np.ndarray):
    """Yield each document with the seconds of the exposure it covers and its positions on the image."""

    east, north = focal_axes(pointing)

    for doc in docs:
        start = (as_utc(doc["seg_start"]) - t0).total_seconds()
        first = max(math.ceil(start), 0)
        last = min(math.floor(start + SEGMENT_SECONDS), len(observer_km) - 1)
        if last < first:
            continue

        seconds = np.arange(first, last + 1)
        directions, ranges = interpolate_vertices(doc_vertices(doc), seconds - start)
        seen = unit(ranges[:, None] * directions - observer_km[seconds])
        x, y, valid = gnomonic(seen, pointing, east, north)
        yield doc, seconds.tolist(), zip(x.tolist(), y.tolist(), valid.tolist(), strict=True)


def _transits(
    samples: dict[int, tuple[float, float, bool]], t0: datetime, window_s: float, fov_arcmin: tuple[float, float]
) -> list[dict]:
    """Ingress, egress and minimum separation of every passage of a satellite in the field."""

    seconds = np.array(sorted(samples))
    points = np.array([samples[second] for second in seconds.tolist()])
    x, y, valid = points[:, 0], points[:, 1], points[:, 2].astype(bool)

    # Steps between consecutive seconds that start before the end of the exposure
    steps = np.nonzero((np.diff(seconds) == 1) & (seconds[:-1] < window_s) & valid[:-1] & valid[1:])[0]
    x0, y0, x1, y1, start = x[steps], y[steps], x[steps + 1], y[steps + 1], seconds[steps]

    half_height, half_width = (math.tan(math.radians(side / 60.0) / 2) for side in fov_arcmin)
    s_max = np.minimum(1.0, window_s - start)  # the last step may be shorter than one second
    hit, s_in, s_out = clip_segments(x0, y0, x1, y1, half_width, half_height, s_max)

    inside = np.nonzero(hit)[0]
    if not inside.size:
        return []

    transits = []

    # In a long exposure a satellite may come back: a gap between the steps separates two passages
    for passage in np.split(inside, np.nonzero(np.diff(start[inside]) > 1)[0] + 1):
        separation = _min_distance_from_centre(*(a[passage] for a in (x0, y0, x1, y1, s_in, s_out)))
        transits.append(
            {
                "ingress": t0 + timedelta(seconds=float((start + s_in)[passage].min())),
                "egress": t0 + timedelta(seconds=float((start + s_out)[passage].max())),
                "min_sep_deg": math.degrees(math.atan(separation)),
            }
        )

    return transits
