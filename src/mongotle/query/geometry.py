"""geometry.py

Geometry of the queries: observer, search cones of the tiers, interpolation of the tracks.

Everything is in the geocentric ICRF frame, the same of the stored positions: the observer is a point of the
WGS84 ellipsoid that rotates with the Earth.
"""

import math
from dataclasses import dataclass

import numpy as np
from skyfield.api import wgs84

from ..config import MU_KM3_S2, R_EARTH_KM, SEGMENT_SECONDS
from ..tiers import TIERS

CONE_MARGIN_RAD = math.radians(0.05)  # safety margin of every search cone
GEODETIC_MARGIN_RAD = math.radians(0.2)  # largest angle between the vertical and the geocentric direction
CONE_SAMPLE_SECONDS = 60  # sampling of the optical axis along the exposure

# The first and the last tier also hold the satellites outside the table, so their shells are extended.
_MIN_ALTITUDE_KM = 50.0
_MAX_ALTITUDE_KM = 400_000.0


@dataclass(frozen=True)
class Observer:
    """Ground observer: geodetic latitude and longitude in degrees, height above the ellipsoid in metres."""

    lat_deg: float
    lon_deg: float
    alt_m: float = 0.0


@dataclass(frozen=True)
class Cone:
    """Search cone of a tier: direction of the axis in degrees, half-angle in radians."""

    tier: str
    lon_deg: float
    lat_deg: float
    radius_rad: float


def lonlat_to_vec(lon_deg, lat_deg) -> np.ndarray:
    """Unit vectors, shape (..., 3), of the given directions in degrees."""

    lon, lat = np.radians(lon_deg), np.radians(lat_deg)
    return np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat) + 0 * lon], axis=-1)


def vec_to_lonlat(v) -> tuple[np.ndarray, np.ndarray]:
    """Longitude in [-180, 180] and latitude, in degrees, of vectors of any length."""

    v = np.asarray(v, dtype=float)
    norm = np.linalg.norm(v, axis=-1)
    lon = np.degrees(np.arctan2(v[..., 1], v[..., 0]))
    lat = np.degrees(np.arcsin(np.clip(v[..., 2] / norm, -1.0, 1.0)))
    return lon, lat


def unit(v) -> np.ndarray:
    """Vectors normalized along the last axis."""

    v = np.asarray(v, dtype=float)
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def angle_between(a, b) -> np.ndarray:
    """Angle (rad) between unit vectors, accurate also for very small angles."""

    cross = np.linalg.norm(np.cross(a, b), axis=-1)
    dot = np.sum(np.asarray(a) * np.asarray(b), axis=-1)
    return np.arctan2(cross, dot)


def observer_icrf_km(observer: Observer, times) -> np.ndarray:
    """Geocentric positions (n, 3) of the observer in km."""

    site = wgs84.latlon(observer.lat_deg, observer.lon_deg, elevation_m=observer.alt_m)
    return np.asarray(site.at(times).position.km).T


def zenith_icrf(observer: Observer, times) -> np.ndarray:
    """Unit vectors (n, 3) of the vertical, from the observer to a point 1 km above."""

    above = Observer(observer.lat_deg, observer.lon_deg, observer.alt_m + 1000.0)
    return unit(observer_icrf_km(above, times) - observer_icrf_km(observer, times))


def tier_shells() -> list[tuple[str, float, float]]:
    """Name, inner radius and outer radius (km from the centre of the Earth) of every tier."""

    lower = [_MIN_ALTITUDE_KM] + [tier.min_altitude for tier in TIERS[1:]]
    upper = [tier.max_altitude for tier in TIERS[:-1]] + [_MAX_ALTITUDE_KM]
    return [
        (tier.tier, R_EARTH_KM + low, R_EARTH_KM + high) for tier, low, high in zip(TIERS, lower, upper, strict=True)
    ]


def max_arc_rad(radius_km: float, seconds: float) -> float:
    """Longest arc covered in ``seconds`` at the given radius, at the escape velocity to include every orbit."""

    return math.sqrt(2.0 * MU_KM3_S2 / radius_km) / radius_km * seconds


def fov_semidiagonal_rad(height_arcmin: float, width_arcmin: float) -> float:
    """Angle between the centre of the field and its corners."""

    return math.atan(
        math.hypot(math.tan(math.radians(height_arcmin / 60.0) / 2), math.tan(math.radians(width_arcmin / 60.0) / 2))
    )


def ray_shell_directions(observer_km: np.ndarray, pointing: np.ndarray, radius_km: float) -> np.ndarray:
    """Geocentric directions of the points where the optical axis, from each observer position, meets a sphere."""

    b = observer_km @ pointing
    discriminant = b * b - (np.sum(observer_km * observer_km, axis=1) - radius_km * radius_km)
    distance = np.maximum(-b + np.sqrt(np.maximum(discriminant, 0.0)), 0.0)
    return unit(observer_km + distance[:, None] * pointing[None, :])


def cone_sample_indices(n_seconds: int) -> np.ndarray:
    """Seconds of the exposure where the optical axis is sampled: one per minute and the last one."""

    return np.array([*range(0, n_seconds, CONE_SAMPLE_SECONDS), n_seconds])


def motion_seconds(geometry: str) -> float:
    """Longest time a satellite moves away from its stored position within a segment.

    A ``Point`` is in the middle of its segment, while a ``LineString`` may be found at one of its ends.
    """

    return SEGMENT_SECONDS / 2 if geometry == "point" else SEGMENT_SECONDS


def fov_cones(
    observer_km: np.ndarray, pointing: np.ndarray, semidiagonal_rad: float, n_seconds: int, geometry: str = "point"
) -> list[Cone]:
    """Search cone of every tier for an exposure of ``n_seconds``, given the observer at every second.

    The stretch of optical axis inside the shell of a tier projects on a short arc: the cone is centred on its
    mean direction. The half-angle covers the arc, the field around the axis, the motion of a satellite within
    a segment and a small margin. A ``Point`` is in the middle of its segment, hence half of the motion; a
    ``LineString`` must be entirely inside the cone.
    """

    motion_s = motion_seconds(geometry)
    samples = observer_km[cone_sample_indices(n_seconds)]
    cones = []

    for tier, inner, outer in tier_shells():
        arc = np.vstack([ray_shell_directions(samples, pointing, radius) for radius in (inner, outer)])
        axis = unit(arc.mean(axis=0))
        excursion = float(angle_between(arc, axis[None, :]).max())

        lon, lat = vec_to_lonlat(axis)
        radius = excursion + semidiagonal_rad + max_arc_rad(inner, motion_s) + CONE_MARGIN_RAD
        cones.append(Cone(tier, float(lon), float(lat), radius))

    return cones


def doc_vertices(doc: dict) -> np.ndarray:
    """Ends of a segment, as rows ``[lon, lat, range_km]``."""

    if "track" in doc:
        return np.asarray(doc["track"], dtype=float)

    location, ranges = doc["location"], doc["range_km"]

    if location["type"] == "LineString":
        return np.column_stack([location["coordinates"], ranges])

    # MultiLineString: the ends are the first and the last vertex, the others are on the cut at lon = ±180
    first, last = location["coordinates"]
    return np.array([[*first[0], ranges[0][0]], [*last[-1], ranges[-1][-1]]])


def interpolate_vertices(vertices: np.ndarray, seconds: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Direction (unit vectors) and range (km) at the given seconds from the start of the segment.

    The direction moves along the great circle between the two ends, the range changes linearly.
    """

    start, end = lonlat_to_vec(vertices[:, 0], vertices[:, 1])
    fraction = np.asarray(seconds, dtype=float) / SEGMENT_SECONDS
    arc = angle_between(start, end)
    if np.sin(arc) < 1e-12:
        w0, w1 = 1.0 - fraction, fraction
    else:
        w0, w1 = np.sin((1.0 - fraction) * arc) / np.sin(arc), np.sin(fraction * arc) / np.sin(arc)

    directions = unit(w0[:, None] * start + w1[:, None] * end)
    return directions, vertices[0, 2] + fraction * (vertices[1, 2] - vertices[0, 2])
