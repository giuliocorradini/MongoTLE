"""propagate.py

Propagation of a TLE into the documents of the materialized view.

Each document covers a segment of 30 seconds and holds the geocentric direction of the satellite as right
ascension and declination, in the reference frame of the star catalogs (ICRF).
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np

from .config import R_EARTH_KM, SEGMENT_SECONDS
from .tiers import tier_for_altitude
from .times import utc_times
from .tle import TLERecord

COS_MIN_ELEVATION = np.cos(np.radians(15))  # lowest elevation considered by ``gamma_max``


@dataclass(frozen=True)
class Window:
    """Time to precompute: ``n_segments`` segments from ``start``, stored with the given geometry.

    ``"point"`` stores the mean direction of the segment, ``"linestring"`` the arc between its ends (used only
    to compare the two geometries).
    """

    start: datetime
    n_segments: int
    geometry: str = "point"

    def times(self):
        """Skyfield times of the ends of the segments, common to all the satellites."""

        return utc_times(self.start, np.arange(self.n_segments + 1) * SEGMENT_SECONDS)


def mean_direction(lon_deg: np.ndarray, lat_deg: np.ndarray) -> list[float]:
    """Mean direction ``[lon, lat]`` in degrees, computed on unit vectors to be correct across lon = ±180."""

    lon, lat = np.radians(lon_deg), np.radians(lat_deg)
    x = np.sum(np.cos(lat) * np.cos(lon))
    y = np.sum(np.cos(lat) * np.sin(lon))
    z = np.sum(np.sin(lat))

    norm = np.sqrt(x * x + y * y + z * z)
    x, y, z = x / norm, y / norm, z / norm

    return [float(np.degrees(np.arctan2(y, x))), float(np.degrees(np.arcsin(np.clip(z, -1.0, 1.0))))]


def split_antimeridian(start: list[float], end: list[float]) -> tuple[dict, list]:
    """GeoJSON line between two ``[lon, lat, range_km]`` vertices, with the ranges of its vertices.

    GeoJSON lines cannot cross lon = ±180: an arc that does is cut there and becomes a ``MultiLineString``.
    """

    (lon0, lat0, r0), (lon1, lat1, r1) = start, end

    if abs(lon1 - lon0) <= 180.0:
        return {"type": "LineString", "coordinates": [[lon0, lat0], [lon1, lat1]]}, [r0, r1]

    unwrapped = lon1 - 360.0 if lon1 > lon0 else lon1 + 360.0
    edge = -180.0 if unwrapped < lon0 else 180.0
    fraction = (edge - lon0) / (unwrapped - lon0)

    lat, r = lat0 + fraction * (lat1 - lat0), r0 + fraction * (r1 - r0)
    pieces = [[[lon0, lat0], [edge, lat]], [[-edge, lat], [lon1, lat1]]]

    return {"type": "MultiLineString", "coordinates": pieces}, [[r0, r], [r, r1]]


def propagate_object(record: TLERecord, window: Window, times) -> Iterator[dict]:
    """Propagate one satellite with SGP4 and yield its documents, one per segment.

    ``times`` is ``window.times()``, computed once for the whole catalog. Segments where SGP4 fails are skipped.
    """

    ra, dec, distance = record.satellite().at(times).radec()  # satellite return an EarthSatellite, an SGP-4 object
    ra_deg = ra.hours * 15.0
    lon = np.where(ra_deg < 180.0, ra_deg, ra_deg - 360.0)  # GeoJSON longitudes are in [-180, 180]

    vertices = np.column_stack([lon, dec.degrees, distance.km])
    valid = np.isfinite(vertices).all(axis=1)

    for k in range(window.n_segments):
        if not (valid[k] and valid[k + 1]):
            continue

        ends = vertices[k : k + 2]
        radius = ends[:, 2].mean()
        altitude = float(radius - R_EARTH_KM)
        document = {
            "norad_id": record.norad_id,
            "name": record.name,
            "seg_start": window.start + timedelta(seconds=k * SEGMENT_SECONDS),
            "seg_end": window.start + timedelta(seconds=(k + 1) * SEGMENT_SECONDS),
            "alt_km_mean": altitude,
            "tier": tier_for_altitude(altitude).tier,
            "gamma_max": float(np.arccos(R_EARTH_KM / radius * COS_MIN_ELEVATION)),
        }

        if window.geometry == "point":
            document["location"] = {"type": "Point", "coordinates": mean_direction(ends[:, 0], ends[:, 1])}
            document["track"] = ends.tolist()
        else:
            document["location"], document["range_km"] = split_antimeridian(*ends.tolist())

        yield document
