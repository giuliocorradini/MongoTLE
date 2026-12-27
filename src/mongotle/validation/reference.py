"""reference.py

Independent correctness reference for the telescope field and whole-sky queries. It shares no code with the queries
and never touches MongoDB; only the table of the altitude tiers is used, to label the satellites.

Model
-----
* Catalog: frozen TLE snapshot (SHA-256 checked), Skyfield ``EarthSatellite`` objects.
* Satellite position: SGP4 (``SatrecArray``, same ``Satrec`` that Skyfield holds), TEME -> ICRF with
  Skyfield's own ``TEME.rotation_at`` (identical to ``EarthSatellite.at``; checked in the tests).
* Observer: ``wgs84.latlon(lat, lon, elevation_m).at(t)``, ICRF position in km. The observer rotates
  with the Earth, so a sidereally tracked pointing (fixed RA/DEC in ICRF) is handled correctly.
* Topocentric direction: ``(sat - observer).at(t)`` astrometric (geometric, no light time,
  no aberration, no refraction), on a 1 s grid of integer seconds from the frozen epoch.
* Field: north-up rectangle in the gnomonic (tangent plane) projection around the pointing, axes
  east (xi) / north (eta), half widths ``tan(h/2)`` and ``tan(v/2)`` (``h`` = east-west extent,
  ``v`` = north-south extent). Great circles are straight lines there, so consecutive 1 s samples are
  joined by a straight segment and clipped with Liang-Barsky.

Cheap prefilter (provably conservative)
---------------------------------------
Let ``theta_c = atan(hypot(tan(h/2), tan(v/2)))`` be the angular distance from the pointing to the
farthest field corner, so the field is contained in the cap of radius ``theta_c`` around the pointing.
A sample pair (A, B) joined by a great-circle arc of length ``l`` can touch the field only if some
arc point P has ``d(P, C) <= theta_c``. The nearer endpoint is at most ``l/2`` from P (P is on the arc),
hence by the triangle inequality ``min(d(A,C), d(B,C)) <= theta_c + l/2``. Pairs failing this test
cannot intersect the field and are dropped before the exact clipping. ``NEAR_ARCMIN`` is added to the
bound so the same candidates also feed the near-miss records.

Example:
    rows = sky_reference(Catalog(), Observer("modena", 44.6471, 10.9252, 34.0), t_s=600.0)
"""

import gzip
import hashlib
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path

import numpy as np
from sgp4.api import SatrecArray
from skyfield.api import EarthSatellite, load, wgs84
from skyfield.sgp4lib import TEME

from ..config import R_EARTH_KM
from ..tiers import tier_for_altitude

SNAPSHOT_PATH = Path(__file__).resolve().parents[3] / "data" / "snapshots" / "celestrak_active_2026-07-10.tle.gz"
SNAPSHOT_SHA256 = "da4979eac9e8b1d1716470b7d68380e0b70f42f794d21255b24aaefd7678e90e"
EPOCH = datetime(2026, 7, 10, 16, 31, 38, 323000, tzinfo=UTC)
ARCMIN = math.pi / (180.0 * 60.0)
NEAR_ARCMIN = 3.0  # near-miss records are kept up to this angular distance from the field
BORDER_ARCMIN = 1.0  # a transit closer than this to the field edge is borderline
BORDER_S = 1.0  # as is one that starts or ends closer than this to an end of the window
EXTRA_S = 30  # the analysis also covers this many seconds around the window
CHUNK = 400  # satellites propagated together

_TS = load.timescale(builtin=True)


def epoch_plus(seconds):
    """Skyfield Time for ``EPOCH + seconds`` (scalar or array of floats)."""

    sec = np.asarray(seconds, dtype=float)
    return _TS.utc(
        EPOCH.year, EPOCH.month, EPOCH.day, EPOCH.hour, EPOCH.minute, EPOCH.second + EPOCH.microsecond / 1e6 + sec
    )


def from_utc(moment: datetime) -> float:
    """Aware UTC datetime -> seconds from the epoch."""

    return (moment - EPOCH).total_seconds()


def iso(seconds_from_epoch: float) -> str:
    """Seconds from the epoch -> ISO 8601 UTC string."""

    moment = EPOCH + timedelta(seconds=float(seconds_from_epoch))
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass
class Observer:
    """Named ground observer (geodetic degrees, height in metres)."""

    name: str
    lat: float
    lon: float
    elevation_m: float

    def topos(self):
        """Skyfield WGS84 position of the observer."""

        return wgs84.latlon(self.lat, self.lon, self.elevation_m)

    def as_dict(self) -> dict:
        """Dictionary form, as stored in the request files."""

        return asdict(self)


def teme_to_icrf_rotation(t):
    """Rotation matrices (T,3,3) mapping TEME to ICRF, as in ``EarthSatellite._at``."""

    rotation = np.asarray(TEME.rotation_at(t))  # (3,3,T) TEME -> ICRF is its transpose
    return np.transpose(rotation, (2, 1, 0))


class Catalog:
    """Frozen TLE catalog with vectorised SGP4."""

    def __init__(self):

        with gzip.open(SNAPSHOT_PATH, "rb") as file:
            raw = file.read()

        digest = hashlib.sha256(raw).hexdigest()
        if digest != SNAPSHOT_SHA256:
            raise ValueError(f"snapshot SHA-256 mismatch: {digest}")

        lines = raw.decode("ascii").splitlines()
        self.names, norad, self.sats = [], [], []
        i = 0

        while i + 2 < len(lines):
            name, line1, line2 = lines[i].strip(), lines[i + 1], lines[i + 2]

            if not (line1.startswith("1 ") and line2.startswith("2 ")):
                i += 1
                continue

            self.names.append(name)
            norad.append(int(line1[2:7]))
            self.sats.append(EarthSatellite(line1, line2, name, _TS))
            i += 3

        self.norad = np.array(norad, dtype=np.int64)
        self._satrecs = SatrecArray([satellite.model for satellite in self.sats])

    def __len__(self):
        return len(self.sats)

    def geocentric_icrf(self, seconds, indices=None):
        """Geocentric ICRF positions (S,T,3) in km at ``EPOCH + seconds``; NaN where SGP4 fails."""

        t = epoch_plus(seconds)
        satrecs = self._satrecs if indices is None else SatrecArray([self.sats[i].model for i in indices])

        jd = np.atleast_1d(t.whole)
        fraction = np.atleast_1d(t.tai_fraction - t._leap_seconds() / 86400.0)
        errors, positions, _ = satrecs.sgp4(jd, fraction)
        positions = np.where((errors != 0)[..., None], np.nan, positions)

        rotation = teme_to_icrf_rotation(t).reshape(-1, 3, 3)

        return np.einsum("tij,stj->sti", rotation, positions)

    @cached_property
    def tiers(self):
        """Tier of every satellite, from the mean geocentric range at five instants in the first 31.5 min."""

        positions = self.geocentric_icrf(np.array([0.0, 450.0, 900.0, 1350.0, 1800.0]))
        mean_radius = np.nanmean(np.linalg.norm(positions, axis=2), axis=1)

        tiers = np.array(["?"] * len(self), dtype=object)
        ok = np.isfinite(mean_radius)
        tiers[ok] = [tier_for_altitude(altitude).tier for altitude in mean_radius[ok] - R_EARTH_KM]

        return tiers


def observer_icrf(observer: Observer, seconds):
    """Observer ICRF position (T,3) km and geodetic up direction (T,3) at ``EPOCH + seconds``."""

    t = epoch_plus(seconds)
    position = observer.topos().at(t).position.km.T

    above = wgs84.latlon(observer.lat, observer.lon, observer.elevation_m + 1000.0).at(t).position.km.T
    up = above - position
    up /= np.linalg.norm(up, axis=1, keepdims=True)

    return position, up


def radec_to_unit(ra_deg, dec_deg):
    """RA/DEC in degrees -> unit vector."""

    a, d = math.radians(ra_deg), math.radians(dec_deg)
    return np.array([math.cos(d) * math.cos(a), math.cos(d) * math.sin(a), math.sin(d)])


def unit_to_radec(u) -> tuple[float, float]:
    """Unit vector -> (RA, DEC) in degrees."""

    u = np.asarray(u)
    ra = math.degrees(math.atan2(u[1], u[0])) % 360.0
    dec = np.degrees(np.arcsin(np.clip(u[2], -1, 1)))
    return float(ra), float(dec)


def tangent_basis(ra_deg, dec_deg):
    """Unit vectors (pointing, east, north) of the field frame."""

    a, d = math.radians(ra_deg), math.radians(dec_deg)
    pointing = radec_to_unit(ra_deg, dec_deg)
    east = np.array([-math.sin(a), math.cos(a), 0.0])
    north = np.array([-math.sin(d) * math.cos(a), -math.sin(d) * math.sin(a), math.cos(d)])
    return pointing, east, north


def gnomonic(u, ra_deg, dec_deg):
    """Gnomonic projection of unit vectors ``u`` (...,3) on the plane tangent at (ra, dec).

    Returns ``(xi, eta, w)`` with xi toward east, eta toward north and ``w = u . pointing``.
    Points with ``w <= 0`` are not projectable (NaN).
    """

    pointing, east, north = tangent_basis(ra_deg, dec_deg)
    w = u @ pointing

    with np.errstate(divide="ignore", invalid="ignore"):
        xi = np.where(w > 0, (u @ east) / w, np.nan)
        eta = np.where(w > 0, (u @ north) / w, np.nan)

    return xi, eta, w


def inverse_gnomonic(xi, eta, ra_deg, dec_deg):
    """Inverse of :func:`gnomonic`: tangent-plane offsets -> unit vector."""

    pointing, east, north = tangent_basis(ra_deg, dec_deg)
    v = pointing + xi * east + eta * north
    return v / np.linalg.norm(v)


def half_widths(fov_v_arcmin: float, fov_h_arcmin: float) -> tuple[float, float]:
    """Half width (east-west) and half height (north-south) of the field on the tangent plane."""

    return math.tan(math.radians(fov_h_arcmin / 60.0) / 2), math.tan(math.radians(fov_v_arcmin / 60.0) / 2)


def liang_barsky(x0, y0, x1, y1, hw, hh):
    """Clip segments P0->P1 against the rectangle [-hw,hw]x[-hh,hh] (vectorised).

    Returns ``(hit, t_in, t_out)`` with parameters in [0, 1]; ``hit`` is False when the clipped
    segment is empty. Boundary-touching counts as a hit (closed rectangle).
    """

    x0, y0, x1, y1 = (np.asarray(a, dtype=float) for a in (x0, y0, x1, y1))
    dx, dy = x1 - x0, y1 - y0

    t0 = np.zeros(np.broadcast(x0, x1).shape)
    t1 = np.ones_like(t0)
    ok = np.ones(t0.shape, dtype=bool)

    for p, q in ((-dx, x0 + hw), (dx, hw - x0), (-dy, y0 + hh), (dy, hh - y0)):
        parallel = p == 0
        ok &= ~(parallel & (q < 0))

        with np.errstate(divide="ignore", invalid="ignore"):
            r = np.where(parallel, 0.0, q / np.where(parallel, 1.0, p))

        t0 = np.where(~parallel & (p < 0), np.maximum(t0, r), t0)
        t1 = np.where(~parallel & (p > 0), np.minimum(t1, r), t1)

    hit = ok & (t0 <= t1) & np.isfinite(x0) & np.isfinite(x1) & np.isfinite(y0) & np.isfinite(y1)
    return hit, t0, t1


def _distance_to_rect(x, y, hw, hh):
    return np.hypot(np.maximum(np.abs(x) - hw, 0.0), np.maximum(np.abs(y) - hh, 0.0))


def segment_rect_distance(x0, y0, x1, y1, hw, hh, iterations=60):
    """Minimum distance (plane units) between segments and the rectangle (0 if they intersect).

    ``dist(P(s), rect)`` is convex in ``s``: ternary search.
    """

    low = np.zeros(np.broadcast(x0, x1).shape)
    high = np.ones_like(low)

    def distance(s):
        return _distance_to_rect(x0 + s * (x1 - x0), y0 + s * (y1 - y0), hw, hh)

    for _ in range(iterations):
        first, second = low + (high - low) / 3, high - (high - low) / 3
        left = distance(first) < distance(second)
        high = np.where(left, second, high)
        low = np.where(left, low, first)

    return distance((low + high) / 2)


def penetration_depth(x0, y0, dx, dy, a, b, hw, hh):
    """Max over s in [a,b] of min(hw-|xi|, hh-|eta|) along P0 + s*D (concave: scan breakpoints)."""

    breakpoints = [a, b]

    with np.errstate(divide="ignore", invalid="ignore"):
        breakpoints.append(-x0 / dx)
        breakpoints.append(-y0 / dy)

        for sx in (1, -1):
            for sy in (1, -1):
                # hw - sx*xi(s) = hh - sy*eta(s)
                k = -sx * dx + sy * dy
                breakpoints.append((hh - hw + sx * x0 - sy * y0) / k)

    best = np.full(np.shape(a), -np.inf)

    for s in breakpoints:
        s = np.where(np.isfinite(s), s, a)
        s = np.clip(s, a, b)
        value = np.minimum(hw - np.abs(x0 + s * dx), hh - np.abs(y0 + s * dy))
        best = np.maximum(best, value)

    return best


def _angle_arcmin(plane_distance):
    return np.degrees(np.arctan(plane_distance)) * 60.0


def _near_field(u, ra_deg, dec_deg, theta_c, seg_len, near_arcmin):
    """``u . pointing`` of the samples, with satellite and sample indices of the segments that pass the prefilter."""

    w = u @ radec_to_unit(ra_deg, dec_deg)  # (S,T)
    separation = np.arccos(np.clip(w, -1, 1))
    bound = theta_c + seg_len / 2 + near_arcmin * ARCMIN

    with np.errstate(invalid="ignore"):
        near = np.fmin(separation[:, :-1], separation[:, 1:]) <= bound

    near &= (w[:, :-1] > 0) & (w[:, 1:] > 0)
    return w, *np.nonzero(near)


def _hits(x0, y0, x1, y1, a, b, hw, hh, times, step):
    """Times, distance from the centre and depth of segments that cross the field between ``a`` and ``b``."""

    dx, dy = x1 - x0, y1 - y0
    length2 = dx * dx + dy * dy

    with np.errstate(divide="ignore", invalid="ignore"):
        closest = np.where(length2 > 0, -(x0 * dx + y0 * dy) / length2, 0.0)

    closest = np.clip(closest, a, b)
    start = times[step]
    duration = times[step + 1] - start
    return {
        "t_in": start + a * duration,
        "t_out": start + b * duration,
        "min_sep_arcmin": _angle_arcmin(np.hypot(x0 + closest * dx, y0 + closest * dy)),
        "depth_arcmin": _angle_arcmin(np.maximum(penetration_depth(x0, y0, dx, dy, a, b, hw, hh), 0.0)),
    }


def field_transits(u, t_sec, ra_deg, dec_deg, fov_v_arcmin, fov_h_arcmin, seg_len=None, near_arcmin=NEAR_ARCMIN):
    """Transits of unit-direction tracks ``u`` (S,T,3) sampled at ``t_sec`` (T,) through the field.

    Returns ``(hits, misses)``, dicts of arrays with one row per (satellite row ``s``, 1 s segment):
      hits  : t_in, t_out (raw, seconds from epoch), min_sep_arcmin (to field centre over the in-field
              part), depth_arcmin (>= 0: deepest penetration measured from the nearest edge)
      misses: miss_arcmin of the segments within ``near_arcmin`` of the field.
    ``merge_transits`` joins the rows of each satellite. ``seg_len`` (S,T-1) is the length of the arcs.
    """

    hw, hh = half_widths(fov_v_arcmin, fov_h_arcmin)
    theta_c = math.atan(math.hypot(hw, hh))

    if seg_len is None:
        seg_len = np.arccos(np.clip(np.sum(u[:, :-1] * u[:, 1:], axis=2), -1, 1))

    w, rows, steps = _near_field(u, ra_deg, dec_deg, theta_c, seg_len, near_arcmin)
    _, east, north = tangent_basis(ra_deg, dec_deg)

    first, second = u[rows, steps], u[rows, steps + 1]
    w0, w1 = w[rows, steps], w[rows, steps + 1]
    x0, y0, x1, y1 = first @ east / w0, first @ north / w0, second @ east / w1, second @ north / w1

    crosses, a, b = liang_barsky(x0, y0, x1, y1, hw, hh)
    h = np.nonzero(crosses)[0]
    hits = {"s": rows[h], **_hits(x0[h], y0[h], x1[h], y1[h], a[h], b[h], hw, hh, t_sec, steps[h])}

    m = np.nonzero(~crosses)[0]
    distance = _angle_arcmin(segment_rect_distance(x0[m], y0[m], x1[m], y1[m], hw, hh))
    keep = distance <= near_arcmin

    return hits, {"s": rows[m][keep], "miss_arcmin": distance[keep]}


def _intervals(hits) -> dict[int, list[tuple]]:
    """``satellite row -> [(t_in, t_out, depth, min_sep), ...]`` sorted by time."""

    intervals = {}
    columns = (hits[name].tolist() for name in ("s", "t_in", "t_out", "depth_arcmin", "min_sep_arcmin"))

    for s, *interval in zip(*columns, strict=True):
        intervals.setdefault(int(s), []).append(tuple(interval))

    return {s: sorted(rows) for s, rows in intervals.items()}


def merge_transits(hits, misses, window):
    """Merge the segment rows into one record per satellite row ``s``.

    Transits are clipped to ``window = (t0, t1)``; those that do not overlap it go to ``outside``, with raw times
    and ``time_gap_s``, the distance from the window. Returns ``(inside, outside, near)``, dicts ``s -> record``;
    ``near`` holds the smallest miss in arcmin.
    """

    w0, w1 = window
    inside, outside = {}, {}

    for s, intervals in _intervals(hits).items():
        selected = [interval for interval in intervals if interval[1] >= w0 and interval[0] < w1]

        if selected:
            t_in = min(interval[0] for interval in selected)
            t_out = max(interval[1] for interval in selected)
            inside[s] = {
                "raw_entry": t_in,
                "raw_exit": t_out,
                "entry": max(t_in, w0),
                "exit": min(t_out, w1),
                "min_sep_arcmin": min(interval[3] for interval in selected),
                "edge_margin_arcmin": max(interval[2] for interval in selected),
                "n_intervals": len(selected),
            }
        else:
            t_in, t_out = intervals[0][0], intervals[-1][1]
            gap = (w0 - t_out) if t_out < w0 else (t_in - w1)
            outside[s] = {"raw_entry": t_in, "raw_exit": t_out, "time_gap_s": float(gap)}

    near = {}

    for s, miss in zip(misses["s"].tolist(), misses["miss_arcmin"].tolist(), strict=True):
        near[s] = min(near.get(s, math.inf), miss)

    return inside, outside, near


def pointing_min_elevation(observer: Observer, ra_deg, dec_deg, t0, window_s, step_s=10.0):
    """Minimum geometric elevation (deg) of the fixed ICRF pointing over [t0, t0 + window]."""

    times = np.unique(np.append(np.arange(t0, t0 + window_s, step_s), t0 + window_s))
    _, up = observer_icrf(observer, times)
    return float(np.degrees(np.arcsin(np.clip(up @ radec_to_unit(ra_deg, dec_deg), -1, 1))).min())


def _window(request: dict) -> tuple[float, float]:
    return float(request["t0_s"]), float(request["t0_s"]) + float(request["window_s"])


def _accumulate(found: list, requests: list[dict], keys: list[int], tracks, grid, indices) -> None:
    """Add to ``found`` the records of the requests of one observer for a block of satellites."""

    arcs = np.arccos(np.clip(np.sum(tracks[:, :-1] * tracks[:, 1:], axis=2), -1, 1))

    for k in keys:
        request = requests[k]
        t0, t1 = _window(request)

        a = int(t0 - EXTRA_S - grid[0])
        b = int(math.ceil(t1) + EXTRA_S - grid[0])
        hits, misses = field_transits(
            tracks[:, a : b + 1],
            grid[a : b + 1],
            request["ra_deg"],
            request["dec_deg"],
            request["fov_v_arcmin"],
            request["fov_h_arcmin"],
            seg_len=arcs[:, a:b],
        )
        for target, source in zip(found[k], merge_transits(hits, misses, (t0, t1)), strict=True):
            for s, record in source.items():
                target[int(indices[s])] = record


def _borderline(record: dict, window: tuple[float, float]) -> list[str]:
    """Reasons why a transit is too close to a limit to be required of the query."""

    reasons = []

    if record["edge_margin_arcmin"] <= BORDER_ARCMIN:
        reasons.append("edge_margin")

    ends = (record["raw_entry"], record["raw_exit"])

    if min(abs(end - limit) for end in ends for limit in window) <= BORDER_S:
        reasons.append("window_time")

    return reasons


def _transit(catalog: Catalog, i: int, record: dict, window: tuple[float, float]) -> dict:
    return {
        "norad_id": int(catalog.norad[i]),
        "name": catalog.names[i],
        "tier": str(catalog.tiers[i]),
        "entry_s": record["entry"],
        "exit_s": record["exit"],
        "entry": iso(record["entry"]),
        "exit": iso(record["exit"]),
        "min_sep_arcmin": record["min_sep_arcmin"],
        "edge_margin_arcmin": record["edge_margin_arcmin"],
        "n_intervals": record["n_intervals"],
        "borderline": _borderline(record, window),
    }


def _result(catalog: Catalog, request: dict, inside: dict, outside: dict, near: dict) -> dict:
    """Transits of a request, and the satellites that nearly are in them."""

    def by_norad(indices):
        return sorted(indices, key=lambda i: catalog.norad[i])

    window = _window(request)
    transits = [_transit(catalog, i, inside[i], window) for i in by_norad(inside)]
    near_list = []

    for i in by_norad(set(outside) | set(near)):
        if i in inside:
            continue

        record = {"norad_id": int(catalog.norad[i]), "tier": str(catalog.tiers[i])}

        if i in outside:
            record |= {"kind": "outside_window", "time_gap_s": outside[i]["time_gap_s"]}
        else:
            record |= {"kind": "miss", "miss_arcmin": near[i]}

        near_list.append(record)

    return {"id": request["id"], "n_transits": len(transits), "transits": transits, "near": near_list}


def evaluate_requests(catalog: Catalog, requests: list[dict]) -> list[dict]:
    """Reference results of the requests (grouped by observer, satellites processed in chunks).

    Each request: ``observer`` (name, lat, lon, elevation_m), ``t0_s`` (seconds from the epoch,
    integer), ``window_s``, ``ra_deg``, ``dec_deg``, ``fov_v_arcmin``, ``fov_h_arcmin``.
    """

    low = int(math.floor(min(r["t0_s"] for r in requests))) - EXTRA_S - 1
    high = int(math.ceil(max(r["t0_s"] + r["window_s"] for r in requests))) + EXTRA_S + 1
    grid = np.arange(low, high + 1, dtype=float)
    by_observer: dict[str, list[int]] = {}

    for k, request in enumerate(requests):
        by_observer.setdefault(request["observer"]["name"], []).append(k)

    positions = {
        name: observer_icrf(Observer(**requests[keys[0]]["observer"]), grid)[0] for name, keys in by_observer.items()
    }
    found = [({}, {}, {}) for _ in requests]  # per request: inside, outside, near, keyed by catalog index

    for first in range(0, len(catalog), CHUNK):
        indices = np.arange(first, min(first + CHUNK, len(catalog)))
        geocentric = catalog.geocentric_icrf(grid, indices)

        for name, keys in by_observer.items():
            topocentric = geocentric - positions[name][None]
            tracks = topocentric / np.linalg.norm(topocentric, axis=2, keepdims=True)
            _accumulate(found, requests, keys, tracks, grid, indices)

    return [_result(catalog, request, *records) for request, records in zip(requests, found, strict=True)]


def topocentric_elevation(catalog: Catalog, observer: Observer, t_s: float, indices=None):
    """Unit directions (S,3) from the observer and elevations (deg) at ``EPOCH + t_s``."""

    times = np.array([float(t_s)])
    geocentric = catalog.geocentric_icrf(times, indices)[:, 0]
    position, up = observer_icrf(observer, times)

    topocentric = geocentric - position[0]
    u = topocentric / np.linalg.norm(topocentric, axis=1, keepdims=True)

    return u, np.degrees(np.arcsin(np.clip(u @ up[0], -1, 1)))


def sky_reference(catalog: Catalog, observer: Observer, t_s: float, eps_deg: float = 15.0):
    """Satellites with geometric topocentric elevation >= eps at ``EPOCH + t_s``.

    Rows ``(norad_id, z_deg, tier)`` sorted by (zenith distance, norad_id). Elevation is measured
    from the WGS84 geodetic horizon of the observer (``wgs84.latlon`` normal).
    """

    _, elevation = topocentric_elevation(catalog, observer, t_s)
    ok = np.isfinite(elevation) & (elevation >= eps_deg)
    rows = [(int(catalog.norad[i]), float(90.0 - elevation[i]), str(catalog.tiers[i])) for i in np.nonzero(ok)[0]]
    return sorted(rows, key=lambda row: (row[1], row[0]))
