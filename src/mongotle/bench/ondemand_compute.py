"""ondemand_compute.py

The telescope field and whole sky queries answered without a database, propagating the catalog for every request.

The positions of all the satellites come from one vectorized SGP4 call over the time grid of the request, followed by
one rotation from TEME to ICRF per instant. A second function propagates one satellite at a time with Skyfield, and
only serves to check the vectorized one.

The results follow the rules of the stored positions: they are evaluated on the grid of 30 s vertices that starts at
the epoch of the snapshot, a segment gets the same tier and track it would have in the database, and the candidates
are chosen with the same cones and refined in the same way. The satellites found must therefore be those found by
the database.

For the whole sky, ``mode="interp"`` interpolates the two vertices around the instant, as the database does, while
``mode="exact"`` evaluates SGP4 at the instant itself.

Example:
    catalog = OnDemandCatalog.load()
    sky_ondemand(catalog, observer, t)["rows"]
"""

import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
from sgp4.api import SatrecArray
from skyfield.api import EarthSatellite
from skyfield.timelib import Time

from ..config import R_EARTH_KM, SEGMENT_SECONDS, SNAPSHOT_EPOCH
from ..fetch import load_snapshot
from ..query.fov import plan_fov
from ..query.geometry import Cone, Observer, angle_between, lonlat_to_vec, observer_icrf_km, unit, zenith_icrf
from ..tiers import TIERS
from ..times import as_utc, utc_times
from ..tle import TLERecord
from ..validation.reference import teme_to_icrf_rotation

SEG_S = int(SEGMENT_SECONDS)
# tier index = number of tier upper bounds <= altitude (same rule as ``tier_for_altitude``)
_TIER_EDGES = np.array([t.max_altitude for t in TIERS[:-1]])
_TIER_NAMES = [t.tier for t in TIERS]


@dataclass
class OnDemandCatalog:
    """Satellites ready to be propagated."""

    norad: np.ndarray
    names: list[str]
    satellites: list[EarthSatellite] = field(repr=False)
    array: SatrecArray = field(repr=False)

    def __len__(self) -> int:
        """Number of satellites."""

        return len(self.norad)

    @classmethod
    def load(cls, records: list[TLERecord] | None = None) -> "OnDemandCatalog":
        """Catalog of the given TLE records, by default the whole snapshot."""

        records = load_snapshot() if records is None else records
        satellites = [record.satellite() for record in records]
        norad = np.array([r.norad_id for r in records], dtype=np.int64)
        array = SatrecArray([s.model for s in satellites])
        return cls(norad, [r.name for r in records], satellites, array)


def vertex_times(k_first: int, n_vertices: int) -> Time:
    """Instants of ``n_vertices`` vertices of the 30 s grid, from vertex ``k_first``."""

    return utc_times(SNAPSHOT_EPOCH, (k_first + np.arange(n_vertices)) * SEG_S)


def propagate_satellite_by_satellite(satellites: list[EarthSatellite], times: Time) -> np.ndarray:
    """Geocentric ICRF positions (satellite, instant, xyz) in km, NaN where SGP4 fails.

    One Skyfield call per satellite.
    """

    positions = np.empty((len(satellites), len(times), 3))

    for i, satellite in enumerate(satellites):
        positions[i] = satellite.at(times).position.km.T

    return positions


def propagate_vectorized(array: SatrecArray, times: Time) -> np.ndarray:
    """Same positions, with one SGP4 call for all the satellites and one TEME to ICRF rotation per instant."""

    jd = np.atleast_1d(times.whole)
    fr = np.atleast_1d(times.tai_fraction - times._leap_seconds() / 86400.0)

    errors, positions, _ = array.sgp4(jd, fr)
    positions = np.where((errors != 0)[..., None], np.nan, positions)
    rotation = teme_to_icrf_rotation(times).reshape(-1, 3, 3)

    return np.einsum("tij,stj->sti", rotation, positions)


def segment_range(t0: datetime, window_s: float) -> tuple[int, int]:
    """First and last segment index with ``seg_start in [t0 - 30 s, t0 + window_s)``."""

    elapsed = (as_utc(t0) - SNAPSHOT_EPOCH).total_seconds()
    k_first = max(0, math.ceil((elapsed - SEG_S) / SEG_S - 1e-9))
    k_last = math.ceil((elapsed + window_s) / SEG_S - 1e-9) - 1
    return k_first, k_last


def to_track(xyz: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """ICRF km to longitude, latitude (degrees) and range (km), as stored in ``track``."""

    distance = np.linalg.norm(xyz, axis=-1)
    lon = np.degrees(np.arctan2(xyz[..., 1], xyz[..., 0]))
    lat = np.degrees(np.arcsin(np.clip(xyz[..., 2] / distance, -1.0, 1.0)))
    return lon, lat, distance


def tier_index(alt_km: np.ndarray) -> np.ndarray:
    """Tier index of altitudes in km."""

    return np.searchsorted(_TIER_EDGES, alt_km, side="right")


def select_candidates(xyz: np.ndarray, cones: list[Cone]) -> tuple[np.ndarray, np.ndarray]:
    """Satellite index and segment offset of the segments that fall in the cone of their tier.

    A segment with a non-finite vertex is skipped. Its tier comes from the mean range of its two vertices, its
    location is their mean direction.
    """

    distance = np.linalg.norm(xyz, axis=-1)
    valid = np.isfinite(distance[:, :-1]) & np.isfinite(distance[:, 1:])
    tier = tier_index(0.5 * (distance[:, :-1] + distance[:, 1:]) - R_EARTH_KM)

    directions = xyz / distance[..., None]
    location = directions[:, :-1] + directions[:, 1:]
    location /= np.linalg.norm(location, axis=-1, keepdims=True)

    hit = np.zeros(valid.shape, dtype=bool)

    for number, cone in enumerate(cones):
        selected = np.nonzero((tier == number) & valid)
        cosine = location[selected] @ lonlat_to_vec(cone.lon_deg, cone.lat_deg)
        hit[selected] = cosine >= math.cos(cone.radius_rad)

    return np.nonzero(hit)


def build_documents(
    catalog: OnDemandCatalog, xyz: np.ndarray, k_first: int, satellite_index: np.ndarray, offsets: np.ndarray
) -> list[dict]:
    """The selected segments in the form of the stored documents."""

    lon, lat, distance = to_track(xyz)
    documents = []

    for s, k in zip(satellite_index.tolist(), offsets.tolist(), strict=True):
        track = [[float(lon[s, k + j]), float(lat[s, k + j]), float(distance[s, k + j])] for j in (0, 1)]
        altitude = 0.5 * (track[0][2] + track[1][2]) - R_EARTH_KM
        documents.append(
            {
                "norad_id": int(catalog.norad[s]),
                "name": catalog.names[s],
                "tier": _TIER_NAMES[int(tier_index(altitude))],
                "seg_start": SNAPSHOT_EPOCH + timedelta(seconds=SEG_S * (k_first + k)),
                "track": track,
            }
        )

    return documents


def fov_ondemand(
    catalog: OnDemandCatalog,
    observer: Observer,
    t0: datetime,
    ra_deg: float,
    dec_deg: float,
    fov_v_arcmin: float,
    fov_h_arcmin: float,
    window_s: float = 600.0,
) -> dict:
    """One telescope field request.

    Returns the transits (``rows``), the satellites (``ids``) and the time of each stage in milliseconds.
    """

    started = time.perf_counter()
    plan = plan_fov(observer, t0, ra_deg, dec_deg, fov_v_arcmin, fov_h_arcmin, window_s)
    k_first, k_last = segment_range(t0, window_s)
    times = vertex_times(k_first, k_last - k_first + 2)
    planned = time.perf_counter()

    xyz = propagate_vectorized(catalog.array, times)
    propagated = time.perf_counter()

    satellite_index, offsets = select_candidates(xyz, plan.searches[0].cones)
    documents = build_documents(catalog, xyz, k_first, satellite_index, offsets)
    selected = time.perf_counter()

    rows = plan.refine(documents)
    finished = time.perf_counter()

    return {
        "rows": rows,
        "ids": sorted({r["norad_id"] for r in rows}),
        "candidates": len(documents),
        "plan_ms": (planned - started) * 1e3,
        "propagate_ms": (propagated - planned) * 1e3,
        "select_ms": (selected - propagated) * 1e3,
        "refine_ms": (finished - selected) * 1e3,
        "total_ms": (finished - started) * 1e3,
    }


def interpolate_pair(dir0: np.ndarray, dir1: np.ndarray, r0: np.ndarray, r1: np.ndarray, fraction: float):
    """Interpolate many pairs of vertices: spherical for the directions, linear for the ranges."""

    omega = angle_between(dir0, dir1)
    sine = np.sin(omega)
    small = sine < 1e-12
    divisor = np.where(small, 1.0, sine)

    w0 = np.where(small, 1.0 - fraction, np.sin((1.0 - fraction) * omega) / divisor)
    w1 = np.where(small, fraction, np.sin(fraction * omega) / divisor)
    directions = unit(w0[:, None] * dir0 + w1[:, None] * dir1)

    return directions, r0 + fraction * (r1 - r0)


def _positions_at(catalog: OnDemandCatalog, elapsed: float, mode: str) -> tuple[np.ndarray, np.ndarray, float, float]:
    """Positions of all the satellites ``elapsed`` seconds after the epoch, and whether each one is valid.

    The last two values are the ``time.perf_counter`` readings before and after the propagation.
    """

    k = int(math.floor(elapsed / SEG_S))  # segment with seg_start in (t - 30 s, t]

    if mode == "interp":
        times = vertex_times(k, 2)
    elif mode == "exact":
        times = utc_times(SNAPSHOT_EPOCH, [elapsed])
    else:
        raise ValueError(f"unknown mode: {mode}")

    planned = time.perf_counter()
    xyz = propagate_vectorized(catalog.array, times)
    propagated = time.perf_counter()

    if mode == "exact":
        return xyz[:, 0], np.isfinite(xyz[:, 0]).all(axis=1), planned, propagated

    lon, lat, distance = to_track(xyz)
    vertices = lonlat_to_vec(lon, lat)
    fraction = (elapsed - k * SEG_S) / SEG_S
    directions, ranges = interpolate_pair(vertices[:, 0], vertices[:, 1], distance[:, 0], distance[:, 1], fraction)
    return ranges[:, None] * directions, np.isfinite(distance).all(axis=1), planned, propagated


def sky_ondemand(
    catalog: OnDemandCatalog, observer: Observer, t: datetime, eps_deg: float = 15.0, mode: str = "interp"
) -> dict:
    """All the satellites with elevation >= ``eps_deg`` at ``t``, ordered by (zenith distance, norad_id)."""

    started = time.perf_counter()
    t = as_utc(t)
    instant = utc_times(t, [0.0])
    observer_km = observer_icrf_km(observer, instant)[0]
    zenith = zenith_icrf(observer, instant)[0]

    positions, valid, planned, propagated = _positions_at(catalog, (t - SNAPSHOT_EPOCH).total_seconds(), mode)
    line_of_sight = np.where(valid[:, None], positions, 0.0) - observer_km
    distance = np.linalg.norm(line_of_sight, axis=1)
    direction = line_of_sight / np.where(distance > 0, distance, 1.0)[:, None]
    z = np.arctan2(np.linalg.norm(np.cross(direction, zenith), axis=1), direction @ zenith)

    keep = np.nonzero(valid & (z <= math.pi / 2 - math.radians(eps_deg)))[0]
    keep = keep[np.lexsort((catalog.norad[keep], z[keep]))]
    rows = [
        {
            "norad_id": int(catalog.norad[i]),
            "name": catalog.names[i],
            "z_deg": math.degrees(z[i]),
            "elevation_deg": 90.0 - math.degrees(z[i]),
            "range_km": float(distance[i]),
        }
        for i in keep.tolist()
    ]

    finished = time.perf_counter()

    return {
        "rows": rows,
        "plan_ms": (planned - started) * 1e3,
        "propagate_ms": (propagated - planned) * 1e3,
        "select_ms": (finished - propagated) * 1e3,
        "total_ms": (finished - started) * 1e3,
    }
