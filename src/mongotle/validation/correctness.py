"""correctness.py

Correctness campaign, computed without MongoDB and without the code of the queries: a deterministic set of
telescope fields built to stress the weak points of a query, their reference answers, the reference answers for the
whole sky, and the comparison of the answers of a query with them.

Example:
    requests = generate_requests(catalog)
    field_answers, sky_answers = reference_answers(catalog, requests)
"""

import statistics

import numpy as np

from .reference import (
    ARCMIN,
    BORDER_ARCMIN,
    BORDER_S,
    Catalog,
    Observer,
    evaluate_requests,
    field_transits,
    gnomonic,
    half_widths,
    inverse_gnomonic,
    iso,
    observer_icrf,
    pointing_min_elevation,
    sky_reference,
    topocentric_elevation,
    unit_to_radec,
)

SEED = 20261125
OBSERVERS = [
    Observer("modena", 44.6471, 10.9252, 34.0),
    Observer("equatorial_2800m", 0.0, -78.4, 2800.0),
    Observer("lat60n", 60.0, 25.0, 20.0),
    Observer("lat35s", -35.0, 149.0, 600.0),
]
T0_OFFSETS_S = [40, 403, 811, 1207]  # none is a multiple of 30 s; all within the first 31.5 min
WINDOW_S = 600
LONG_WINDOW_S = 1800
DEFAULT_FOV = (30.0, 40.0)  # (vertical, horizontal) arcmin
RANDOM_FIELDS = [(DEFAULT_FOV, 600), ((60.0, 60.0), 300), ((15.0, 20.0), 600)]  # field and window
SKY_EPS_DEG = (15.0, 30.0)
TIER_GROUPS = {"low": ("T0", "T1", "T2", "T3"), "mid": ("T4", "T5", "T6"), "high": ("T7", "T8", "T9", "T10", "T11")}
ATTEMPTS = 40  # instants tried for a request aimed at a satellite
RANDOM_ATTEMPTS = 500
SATELLITES_PER_ATTEMPT = 25


class PointingSampler:
    """Random instants, satellites and pointings for one observer, from one random generator."""

    def __init__(self, catalog: Catalog, observer: Observer, rng: np.random.Generator):
        self.catalog, self.observer, self.rng = catalog, observer, rng

    def visible(self, tau, groups=None, z_range=None, min_el=10.0):
        """Shuffled catalog indices visible at ``tau`` (optionally by tier group and zenith distance)."""

        _, elevation = topocentric_elevation(self.catalog, self.observer, tau)
        ok = np.isfinite(elevation) & (elevation >= min_el)

        if groups:
            ok &= np.isin(self.catalog.tiers, [tier for group in groups for tier in TIER_GROUPS[group]])

        if z_range:
            ok &= (90 - elevation >= z_range[0]) & (90 - elevation <= z_range[1])

        indices = np.nonzero(ok)[0]
        self.rng.shuffle(indices)

        return indices

    def track(self, satellite: int, times):
        """Unit directions (T,3) of one satellite seen by the observer."""

        times = np.asarray(times, float)
        geocentric = self.catalog.geocentric_icrf(times, [satellite])[0]
        position, _ = observer_icrf(self.observer, times)

        topocentric = geocentric - position
        return topocentric / np.linalg.norm(topocentric, axis=1, keepdims=True)

    def radec_of(self, satellite: int, tau) -> tuple[float, float]:
        """Pointing at the satellite at ``tau``."""

        return unit_to_radec(self.track(satellite, [tau])[0])

    def unaligned(self, low, high) -> int:
        """Random integer second in [low, high] with (tau mod 30) in [7, 23]."""

        while True:
            tau = int(self.rng.integers(low, high + 1))
            if 7 <= tau % 30 <= 23:
                return tau

    def random_offset(self, ra, dec, fov, fraction=0.3) -> tuple[float, float]:
        """Shift a pointing by a random tangent offset of up to ``fraction`` of the field size."""

        vertical, horizontal = fov
        xi = float(self.rng.uniform(-fraction, fraction)) * horizontal * ARCMIN
        eta = float(self.rng.uniform(-fraction, fraction)) * vertical * ARCMIN
        return unit_to_radec(inverse_gnomonic(xi, eta, ra, dec))

    def random_pointing(self) -> tuple[float, float]:
        """Pointing uniform on the sphere."""

        direction = self.rng.normal(size=3)
        direction /= np.linalg.norm(direction)
        return unit_to_radec(direction)


def _signed_margin(track, times, ra, dec, fov) -> float:
    """Margin (arcmin) of a track against the field: depth if it crosses it, else minus the miss."""

    hits, misses = field_transits(track[None], times, ra, dec, fov[0], fov[1], near_arcmin=600.0)
    if len(hits["s"]):
        return float(hits["depth_arcmin"].max())

    if len(misses["s"]):
        return -float(misses["miss_arcmin"].min())

    return -1e6


def _edge_pointing(sampler: PointingSampler, satellite: int, tau, fov, target_arcmin):
    """Pointing for which the track of the satellite near ``tau`` has signed margin ``target_arcmin``.

    None if the satellite does not allow it.
    """

    times = np.arange(tau - 150.0, tau + 150.0 + 0.5, 1.0)
    track = sampler.track(satellite, times)
    middle = len(times) // 2
    ra0, dec0 = unit_to_radec(track[middle])

    xi, eta, _ = gnomonic(track[middle - 1 : middle + 2], ra0, dec0)
    direction = np.array([xi[2] - xi[0], eta[2] - eta[0]])
    if not np.hypot(*direction) > 0:
        return None

    direction /= np.hypot(*direction)
    across = np.array([-direction[1], direction[0]]) * (1 if sampler.rng.random() < 0.5 else -1)

    def pointing(offset):
        return unit_to_radec(inverse_gnomonic(offset * across[0], offset * across[1], ra0, dec0))

    def margin(offset):
        return _signed_margin(track, times, *pointing(offset), fov)

    low, high = 0.0, 4.0 * max(half_widths(*fov))

    if not (margin(low) > target_arcmin > margin(high)):
        return None

    for _ in range(60):
        mid = (low + high) / 2

        if margin(mid) > target_arcmin:
            low = mid
        else:
            high = mid

    return pointing((low + high) / 2)


def _outside_pointing(sampler: PointingSampler, satellite: int, limit, fov, side):
    """Pointing and instant of a transit that ends 3 s before ``limit`` (side "before") or starts 3 s after it.

    None if the satellite does not allow it.
    """

    tau = float(limit)

    for _ in range(4):
        times = np.arange(tau - 40.0, tau + 40.0 + 0.5, 1.0)
        track = sampler.track(satellite, times)
        ra, dec = unit_to_radec(track[len(times) // 2])
        hits, _ = field_transits(track[None], times, ra, dec, fov[0], fov[1])
        if not len(hits["s"]):
            return None

        entry, exit_ = hits["t_in"].min() - tau, hits["t_out"].max() - tau
        tau = float(limit) - 3.0 - exit_ if side == "before" else float(limit) + 3.0 - entry

    return sampler.radec_of(satellite, tau), tau


class _InstantRequests:
    """Requests of one observer at one instant, appended to a common list."""

    def __init__(self, sampler: PointingSampler, instant: int, t0: int, requests: list[dict]):
        self.sampler, self.instant, self.t0, self.requests = sampler, instant, t0, requests

    def add(self, case, ra, dec, fov=DEFAULT_FOV, window_s=WINDOW_S, **extra) -> None:
        """Append one request."""

        observer = self.sampler.observer
        same = sum(
            (r["case"], r["observer"]["name"], r["instant"]) == (case, observer.name, self.instant)
            for r in self.requests
        )
        self.requests.append(
            {
                "id": f"{observer.name}-i{self.instant}-{case}-{same}",
                "case": case,
                "observer": observer.as_dict(),
                "instant": self.instant,
                "t0_s": int(self.t0),
                "t0_utc": iso(self.t0),
                "window_s": int(window_s),
                "ra_deg": ra,
                "dec_deg": dec,
                "fov_v_arcmin": fov[0],
                "fov_h_arcmin": fov[1],
                "pointing_min_elevation_deg": pointing_min_elevation(observer, ra, dec, self.t0, window_s),
                **extra,
            }
        )

    def add_targeted(self, case, groups, instant_of, builder, z_range=None, min_el=10.0) -> None:
        """Append a request aimed at a visible satellite.

        ``instant_of()`` gives the instant; ``builder(satellite, tau)`` returns ``(pointing, extra)`` or None.
        """

        for _ in range(ATTEMPTS):
            tau = instant_of()

            for satellite in self.sampler.visible(tau, groups, z_range, min_el)[:SATELLITES_PER_ATTEMPT]:
                built = builder(int(satellite), tau)
                if built is None:
                    continue

                (ra, dec), extra = built

                if not pointing_min_elevation(self.sampler.observer, ra, dec, self.t0, WINDOW_S) >= 0.0:
                    continue

                self.add(case, ra, dec, target_norad=int(self.sampler.catalog.norad[satellite]), **extra)

                return

    def add_random(self, case, min_el, fov, window_s) -> None:
        """Append a random pointing that stays above ``min_el`` degrees for the whole window."""

        for _ in range(RANDOM_ATTEMPTS):
            ra, dec = self.sampler.random_pointing()
            if pointing_min_elevation(self.sampler.observer, ra, dec, self.t0, window_s) >= min_el:
                self.add(case, ra, dec, fov, window_s)

                return


def _add_transits(batch: _InstantRequests) -> None:
    """Transits near the middle of the window, on the edges of the field and at low elevation."""

    sampler, t0 = batch.sampler, batch.t0

    def mid_instant():
        return sampler.unaligned(t0 + WINDOW_S // 2 - 90, t0 + WINDOW_S // 2 + 90)

    def crossing(satellite, tau):

        ra, dec = sampler.radec_of(satellite, tau)
        return sampler.random_offset(ra, dec, DEFAULT_FOV), {"target_tau_s": float(tau)}

    for group in TIER_GROUPS:
        batch.add_targeted(f"transit_{group}", [group], mid_instant, crossing)

    for margin, case in ((2.0, "edge_inside_2arcmin"), (-2.0, "edge_outside_2arcmin")):

        def on_edge(satellite, tau, margin=margin):

            pointing = _edge_pointing(sampler, satellite, tau, DEFAULT_FOV, margin)
            return pointing and (pointing, {"target_tau_s": float(tau), "target_margin_arcmin": margin})

        batch.add_targeted(case, ["low", "mid"], mid_instant, on_edge)

    batch.add_targeted("low_elevation", ["low", "mid"], mid_instant, crossing, z_range=(70.0, 80.0))


def _add_window_limits(batch: _InstantRequests) -> None:
    """Transits just inside and just outside the two ends of the window."""

    sampler, t0 = batch.sampler, batch.t0

    def centred(satellite, tau):
        return sampler.radec_of(satellite, tau), {"target_tau_s": float(tau)}

    for case, tau in (("transit_t0_plus_5s", t0 + 5), ("transit_end_minus_5s", t0 + WINDOW_S - 5)):
        batch.add_targeted(case, ["low", "mid"], lambda tau=tau: tau, centred)

    for case, limit, side in (("just_before_window", t0, "before"), ("just_after_window", t0 + WINDOW_S, "after")):

        def outside(satellite, _tau, limit=limit, side=side):

            found = _outside_pointing(sampler, satellite, limit, DEFAULT_FOV, side)
            return found and (found[0], {"target_tau_s": found[1]})

        batch.add_targeted(case, ["low"], lambda limit=limit: limit, outside, min_el=15.0)


def generate_requests(catalog: Catalog, seed: int = SEED) -> list[dict]:
    """The deterministic set of field requests (all observers, instants and cases)."""

    requests: list[dict] = []

    for i, observer in enumerate(OBSERVERS):
        for instant, t0 in enumerate(T0_OFFSETS_S):
            sampler = PointingSampler(catalog, observer, np.random.default_rng([seed, i, instant]))
            batch = _InstantRequests(sampler, instant, t0, requests)
            _add_transits(batch)
            _add_window_limits(batch)

            for fov, window_s in RANDOM_FIELDS:
                batch.add_random("random_above_30deg", 30.0, fov, window_s)

            if instant == 0:
                batch.add_random("window_30min", 15.0, DEFAULT_FOV, LONG_WINDOW_S)

    return requests


def sky_requests(catalog: Catalog) -> list[dict]:
    """Reference answers for the whole sky: every observer, instant and minimum elevation."""

    answers = []

    for observer in OBSERVERS:
        for instant, t0 in enumerate(T0_OFFSETS_S):
            for eps in SKY_EPS_DEG:
                rows = sky_reference(catalog, observer, float(t0), eps)
                answers.append(
                    {
                        "id": f"{observer.name}-i{instant}-sky-eps{int(eps)}",
                        "observer": observer.as_dict(),
                        "t_s": t0,
                        "t_utc": iso(t0),
                        "eps_deg": eps,
                        "n": len(rows),
                        "rows": [{"norad_id": n, "z_deg": z, "tier": tier} for n, z, tier in rows],
                    }
                )

    return answers


def reference_answers(catalog: Catalog, requests: list[dict]) -> tuple[list[dict], list[dict]]:
    """Reference answers of the field requests and of the whole-sky requests."""

    return evaluate_requests(catalog, requests), sky_requests(catalog)


def _is_near(record: dict | None) -> bool:
    """Whether a satellite that is not in the reference transits is within the borderline band."""

    if record is None:
        return False

    if record["kind"] == "miss":
        return record["miss_arcmin"] <= BORDER_ARCMIN

    return record["time_gap_s"] <= BORDER_S


def evaluate_request(reference: dict, candidates: set[int], refined: list[dict]) -> dict:
    """Compare the answer of a query to one request with the reference.

    ``candidates`` are the NORAD ids returned by the database, ``refined`` the transits found by the client
    (``norad_id``, ``entry_s``, ``exit_s`` in seconds from the epoch). The satellites of borderline transits, and
    the false positives that are near misses, are counted apart (keys ``..._border``).
    """

    found = {row["norad_id"]: row for row in refined}
    near = {row["norad_id"]: row for row in reference["near"]}
    lists = ("lost_first", "lost_first_border", "lost_refine", "lost_refine_border", "false", "false_border")
    out = {
        "id": reference["id"],
        "transits": sum(not transit["borderline"] for transit in reference["transits"]),
        "transits_border": sum(bool(transit["borderline"]) for transit in reference["transits"]),
        "candidates": len(candidates),
        **{name: [] for name in lists},
        "entry_err_s": [],
        "exit_err_s": [],
    }

    for transit in reference["transits"]:
        norad_id = transit["norad_id"]
        suffix = "_border" if transit["borderline"] else ""

        if norad_id not in candidates:
            out["lost_first" + suffix].append(norad_id)
        elif norad_id not in found:
            out["lost_refine" + suffix].append(norad_id)
        else:
            out["entry_err_s"].append((norad_id, found[norad_id]["entry_s"] - transit["entry_s"]))
            out["exit_err_s"].append((norad_id, found[norad_id]["exit_s"] - transit["exit_s"]))

    for norad_id in found.keys() - {transit["norad_id"] for transit in reference["transits"]}:
        out["false_border" if _is_near(near.get(norad_id)) else "false"].append(norad_id)

    return out


def aggregate(per_request: list[dict]) -> dict:
    """Totals over the requests and statistics of the absolute entry and exit errors (seconds)."""

    totals = {name: sum(row[name] for row in per_request) for name in ("transits", "transits_border")}

    for name in ("lost_first", "lost_first_border", "lost_refine", "lost_refine_border", "false", "false_border"):
        totals[name] = sum(len(row[name]) for row in per_request)

    errors = [abs(e) for row in per_request for _, e in row["entry_err_s"] + row["exit_err_s"]]
    return totals | {
        "requests": len(per_request),
        "mean_candidates": statistics.mean(row["candidates"] for row in per_request),
        "error_median_s": statistics.median(errors) if errors else None,
        "error_max_s": max(errors, default=None),
    }


def check_sky_pages(
    ref_rows: list[dict],
    pages: list[tuple[list[tuple[int, float]], float]],
    z_tol_deg: float = 0.01,
    eps_deg: float = 15.0,
) -> dict:
    """Verify a paginated whole-sky traversal against the reference.

    ``pages``: list of ``(rows, z_k)`` with rows ``(norad_id, z_deg)`` as returned by the query.
    Checks: union equals the reference set (up to ``z_tol_deg`` on the elevation cut), no duplicates,
    within-page order (z, norad_id), and the guarantee that no satellite with ``z < z_k`` of page k
    appears in a later page.
    """

    expected = {row["norad_id"]: row["z_deg"] for row in ref_rows}
    seen: dict[int, float] = {}  # satellite -> largest z returned for it
    duplicates, unsorted_pages, violations = [], [], []

    for k, (rows, boundary) in enumerate(pages):
        keys = [(z, norad_id) for norad_id, z in rows]

        if keys != sorted(keys):
            unsorted_pages.append(k)

        for norad_id, z in rows:
            if norad_id in seen:
                duplicates.append(norad_id)

            seen[norad_id] = max(z, seen.get(norad_id, z))

        for later, (later_rows, _) in enumerate(pages[k + 1 :], start=k + 1):
            violations += [(k, later, norad_id) for norad_id, z in later_rows if z < boundary - z_tol_deg]

    z_cut = 90.0 - eps_deg - z_tol_deg
    missing = [norad_id for norad_id, z in expected.items() if norad_id not in seen and z < z_cut]
    extra = [norad_id for norad_id, z in seen.items() if norad_id not in expected and z < z_cut]
    return {
        "missing": missing,
        "extra": extra,
        "duplicates": duplicates,
        "unsorted_pages": unsorted_pages,
        "guarantee_violations": violations,
        "n_pages": len(pages),
        "ok": not (missing or extra or duplicates or unsorted_pages or violations),
    }
