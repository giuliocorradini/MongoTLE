"""fov.py

Satellites that cross the field of a telescope during an exposure.

The telescope follows the stars, so the pointing is fixed in the reference frame of the star catalogs (ICRF)
while the observer moves with the Earth. The plan of a request is executed in two stages:

1. ``run``, on the database: segments inside the search cones of the altitude tiers;
2. ``refine``, on the client: transits of the satellites that really cross the field.

Example:
    plan = plan_fov(observer, t0, ra_deg, dec_deg, fov_v_arcmin, fov_h_arcmin, window_s)
    transits = plan.refine(plan.run(collection))
"""

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import NamedTuple

import numpy as np
from pymongo.collection import Collection

from ..times import as_utc, utc_times
from .geometry import (
    Cone,
    Observer,
    cone_sample_indices,
    fov_cones,
    fov_semidiagonal_rad,
    lonlat_to_vec,
    observer_icrf_km,
    zenith_icrf,
)
from .pipelines import fov_pipeline, fov_pipeline_time_outside
from .refinement import refine_candidates

SEARCH_SLICE_S = 30 * 60  # longest exposure searched with a single set of cones


class PointingBelowHorizon(ValueError):
    """The pointing goes below the horizon during the exposure."""


class Search(NamedTuple):
    """Query on a slice of the exposure, with the cones it searches."""

    cones: list[Cone]
    pipeline: list[dict]


@dataclass
class FovPlan:
    """A request ready to be executed: :meth:`run` finds the candidates, :meth:`refine` the transits."""

    t0: datetime
    window_s: float
    fov_arcmin: tuple[float, float]  # height (north), width (east)
    searches: list[Search]  # one for every slice of the exposure
    pointing: np.ndarray = field(repr=False)  # unit vector
    observer_km: np.ndarray = field(repr=False)  # position at every second of the exposure

    def run(self, collection: Collection) -> list[dict]:
        """First stage: segments that may cross the field."""

        return [document for search in self.searches for document in collection.aggregate(search.pipeline)]

    def refine(self, docs: list[dict]) -> list[dict]:
        """Second stage: one row per transit, with satellite, ingress, egress and minimum separation."""

        return refine_candidates(docs, self.t0, self.window_s, self.fov_arcmin, self.pointing, self.observer_km)


def plan_fov(
    observer: Observer,
    t0: datetime,
    ra_deg: float,
    dec_deg: float,
    fov_v_arcmin: float,
    fov_h_arcmin: float,
    window_s: float = 600.0,
    *,
    geometry: str = "point",
    repeat_time_in_clauses: bool = True,  # False only in the benchmarks, which compare the two forms of the query
) -> FovPlan:
    """Compute the search cones and the queries of a request.

    As the Earth rotates the search cones move, and a single cone for a long exposure would be very wide. A long
    exposure is therefore searched in slices, each with its own cones.

    ``geometry`` ("point" or "linestring") must match the collection. ``repeat_time_in_clauses=False`` selects
    the form of the query with the time outside ``$or``, used only by the experiments.

    Raises:
        PointingBelowHorizon: if the pointing goes below the horizon during the exposure.
        ValueError: if the exposure is not positive or the geometry is unknown.
    """

    if window_s <= 0:
        raise ValueError("the exposure must be longer than 0 seconds")

    if geometry not in ("point", "linestring"):
        raise ValueError("geometry must be 'point' or 'linestring'")

    t0 = as_utc(t0)
    n_seconds = math.ceil(window_s)
    times = utc_times(t0, np.arange(n_seconds + 1))
    observer_km = observer_icrf_km(observer, times)
    pointing = lonlat_to_vec(ra_deg, dec_deg)

    zenith = zenith_icrf(observer, times[cone_sample_indices(n_seconds)])
    lowest = math.degrees(math.asin(np.clip((zenith @ pointing).min(), -1.0, 1.0)))
    if lowest < 0.0:
        raise PointingBelowHorizon(f"RA {ra_deg}, DEC {dec_deg} goes down to {lowest:.2f} deg of elevation")

    semidiagonal = fov_semidiagonal_rad(fov_v_arcmin, fov_h_arcmin)
    build_pipeline = fov_pipeline if repeat_time_in_clauses else fov_pipeline_time_outside
    searches = []

    for start in range(0, n_seconds, SEARCH_SLICE_S):
        length = min(SEARCH_SLICE_S, window_s - start)
        cones = fov_cones(observer_km[start:], pointing, semidiagonal, math.ceil(length), geometry)
        searches.append(Search(cones, build_pipeline(cones, t0 + timedelta(seconds=start), length)))

    return FovPlan(
        t0=t0,
        window_s=window_s,
        fov_arcmin=(fov_v_arcmin, fov_h_arcmin),
        searches=searches,
        pointing=pointing,
        observer_km=observer_km,
    )
