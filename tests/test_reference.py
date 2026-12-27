"""test_reference.py

Unit tests of the independent reference implementation. No database and no code of the queries.
"""

import math

import numpy as np
import pytest

from mongotle.validation import reference as ref
from mongotle.validation.correctness import aggregate, check_sky_pages, evaluate_request

ARC = ref.ARCMIN


def test_gnomonic_roundtrip_and_axes():

    ra0, dec0 = 123.0, 40.0

    for xi, eta in [(0, 0), (0.01, -0.02), (-0.003, 0.004)]:
        u = ref.inverse_gnomonic(xi, eta, ra0, dec0)
        x, y, w = ref.gnomonic(u, ra0, dec0)
        assert x == pytest.approx(xi, abs=1e-12) and y == pytest.approx(eta, abs=1e-12) and w > 0

    # east is toward larger RA, north toward larger DEC
    ue = ref.unit_to_radec(ref.inverse_gnomonic(0.01, 0, ra0, dec0))
    un = ref.unit_to_radec(ref.inverse_gnomonic(0, 0.01, ra0, dec0))
    assert ue[0] > ra0 and un[1] > dec0

    # exact angular size: tan of the angle
    u = ref.inverse_gnomonic(0.01, 0, ra0, dec0)
    assert math.acos(u @ ref.radec_to_unit(ra0, dec0)) == pytest.approx(math.atan(0.01))

    # opposite hemisphere is not projectable
    x, y, w = ref.gnomonic(-ref.radec_to_unit(ra0, dec0), ra0, dec0)
    assert w < 0 and np.isnan(x)


def test_liang_barsky_cases():

    hw = hh = 1.0

    def f(*a):
        return tuple(np.asarray(v).item() for v in ref.liang_barsky(*a, hw, hh))

    hit, a, b = f(-2.0, 0.0, 2.0, 0.0)  # through the middle
    assert hit and a == pytest.approx(0.25) and b == pytest.approx(0.75)
    assert not f(-2.0, 1.5, 2.0, 1.5)[0]  # parallel, outside
    assert not f(-3.0, 0.0, -2.0, 0.0)[0]  # collinear but short

    hit, a, b = f(0.0, 0.0, 0.5, 0.5)  # fully inside
    assert hit and (a, b) == (0.0, 1.0)

    assert f(-2.0, 1.0, 2.0, 1.0)[0]  # grazing the edge counts (closed)
    assert not f(1.5, -3.0, 3.0, 3.0)[0]  # misses the corner

    hit, a, b = f(0.0, 5.0, 0.0, -5.0)  # vertical, vx==0
    assert hit and a == pytest.approx(0.4) and b == pytest.approx(0.6)


def test_segment_rect_distance_and_depth():

    d = ref.segment_rect_distance(np.array([-3.0]), np.array([2.0]), np.array([3.0]), np.array([2.0]), 1.0, 1.0)
    assert d[0] == pytest.approx(1.0, abs=1e-9)

    d = ref.segment_rect_distance(np.array([-3.0]), np.array([0.0]), np.array([3.0]), np.array([0.0]), 1.0, 1.0)
    assert d[0] == 0.0

    # horizontal path at eta=0.6 in a 1x1 half-size rectangle: deepest point 0.4 from the top edge
    dep = ref.penetration_depth(
        np.array([-2.0]), np.array([0.6]), np.array([4.0]), np.array([0.0]), np.array([0.0]), np.array([1.0]), 1.0, 1.0
    )
    assert dep[0] == pytest.approx(0.4)


def _track(xi0, eta0, rate_xi, rate_eta, n, ra0=200.0, dec0=-10.0):
    """Unit vectors of a satellite moving linearly in the tangent plane (1 sample per second)."""

    t = np.arange(n, dtype=float)
    return np.array([ref.inverse_gnomonic(xi0 + rate_xi * s, eta0 + rate_eta * s, ra0, dec0) for s in t]), t


def test_fast_crossing_between_1s_samples_is_detected():
    """~2 deg/s crossing of a 30'x40' field: both 1 s samples lie outside, the segment crosses it."""

    rate = math.radians(2.0)
    u, t = _track(-1.0 * rate / 2 - 0.0, 0.0, rate, 0.0, 4)  # samples at -rate/2 + k*rate
    # sample xi = -0.5*rate, +0.5*rate -> both outside the half width tan(20') = 0.0058; rate/2 = 0.017
    assert abs(-0.5 * rate) > math.tan(math.radians(20 / 60))

    hits, _ = ref.field_transits(u[None], t, 200.0, -10.0, 30.0, 40.0)
    assert len(hits["s"]) == 1

    dt = hits["t_out"][0] - hits["t_in"][0]
    assert 0 < dt < 1.0
    assert dt == pytest.approx((40 * ARC) / rate, rel=0.01)  # width / rate
    assert hits["min_sep_arcmin"][0] == pytest.approx(0.0, abs=1e-6)
    assert hits["depth_arcmin"][0] == pytest.approx(15.0, abs=0.01)  # nearest edge: half of 30'


def test_crossing_between_30s_vertices_missed_by_vertex_check():
    """Vertices every 30 s: neither vertex is in the field, but the 1 s reconstruction crosses it."""

    rate = math.radians(0.85)
    n = 61
    t = np.arange(n, dtype=float)
    u = np.array([ref.inverse_gnomonic((s - 15.2) * rate, 0.0, 50.0, 10.0) for s in t])

    hw = math.tan(math.radians(20 / 60))
    vx, vy, w = ref.gnomonic(u[::30], 50.0, 10.0)
    assert not np.any((np.abs(vx) <= hw) & (np.abs(vy) <= math.tan(math.radians(15 / 60))))

    hits, _ = ref.field_transits(u[None], t, 50.0, 10.0, 30.0, 40.0)
    assert len(hits["s"]) >= 1

    inside, outside, near = ref.merge_transits(
        hits, {"s": np.zeros(0, int), "i": np.zeros(0, int), "miss_arcmin": np.zeros(0)}, (0.0, 60.0)
    )
    assert 14.5 < inside[0]["entry"] < inside[0]["exit"] < 15.6


def test_window_clipping_and_outside_records():

    rate = math.radians(0.5)
    t = np.arange(0, 100, dtype=float)
    u = np.array([ref.inverse_gnomonic((s - 50.0) * rate, 0.0, 10.0, 0.0) for s in t])
    hits, misses = ref.field_transits(u[None], t, 10.0, 0.0, 30.0, 40.0)

    ins, outs, _ = ref.merge_transits(hits, misses, (49.9, 80.0))  # transit straddles the start
    assert ins[0]["entry"] == pytest.approx(49.9) and ins[0]["raw_entry"] < 49.9

    ins, outs, _ = ref.merge_transits(hits, misses, (60.0, 80.0))  # entirely before the window
    assert not ins and outs[0]["time_gap_s"] == pytest.approx(60.0 - outs[0]["raw_exit"])


def test_near_miss_distance():

    rate = math.radians(1.0)
    t = np.arange(0, 20, dtype=float)

    # horizontal path 17' above the centre: field half height 15' -> miss by 2'
    u = np.array([ref.inverse_gnomonic((s - 10) * rate, math.tan(17 * ARC), 10.0, 0.0) for s in t])
    hits, misses = ref.field_transits(u[None], t, 10.0, 0.0, 30.0, 40.0)

    assert len(hits["s"]) == 0
    assert misses["miss_arcmin"].min() == pytest.approx(2.0, abs=0.01)


@pytest.fixture(scope="module")
def catalog():
    return ref.Catalog()


def test_catalog_integrity_and_skyfield_agreement(catalog):

    assert len(catalog) == 15985

    obs = ref.Observer("t", 44.6471, 10.9252, 34.0)
    secs = np.array([0.0, 333.0, 1700.0])
    i = 4321

    geo = catalog.geocentric_icrf(secs, [i])[0]
    sat, tt = catalog.sats[i], ref.epoch_plus(secs)
    assert np.abs(geo - sat.at(tt).position.km.T).max() < 1e-6

    pos, up = ref.observer_icrf(obs, secs)
    topo = (sat - obs.topos()).at(tt)
    assert np.abs((geo - pos) - topo.position.km.T).max() < 1e-6

    # elevation agrees with Skyfield's geometric altaz of the topocentric vector (no refraction)
    alt, _, _ = topo.altaz()
    u = (geo - pos) / np.linalg.norm(geo - pos, axis=1, keepdims=True)
    el = np.degrees(np.arcsin((u * up).sum(1)))
    assert np.abs(el - alt.degrees).max() < 0.02  # altaz() uses the same geodetic frame


def test_sky_reference_sorted_and_thresholded(catalog):

    obs = ref.Observer("t", 44.6471, 10.9252, 34.0)
    rows = ref.sky_reference(catalog, obs, 600.0, 15.0)

    assert 100 < len(rows) < 3000
    assert [(r[1], r[0]) for r in rows] == sorted((r[1], r[0]) for r in rows)
    assert max(r[1] for r in rows) <= 75.0 + 1e-9
    assert len(ref.sky_reference(catalog, obs, 600.0, 40.0)) < len(rows)


def test_evaluate_request_metrics():

    rref = {
        "id": "x",
        "transits": [
            {"norad_id": 1, "tier": "T0", "entry_s": 10.0, "exit_s": 12.0, "borderline": []},
            {"norad_id": 2, "tier": "T0", "entry_s": 20.0, "exit_s": 21.0, "borderline": []},
            {"norad_id": 3, "tier": "T1", "entry_s": 30.0, "exit_s": 31.0, "borderline": []},
            {"norad_id": 4, "tier": "T1", "entry_s": 40.0, "exit_s": 41.0, "borderline": ["edge_margin"]},
        ],
        "near": [
            {"norad_id": 8, "tier": "T2", "kind": "miss", "miss_arcmin": 0.5},
            {"norad_id": 9, "tier": "T2", "kind": "miss", "miss_arcmin": 2.0},
        ],
    }

    candidates = {1, 2, 8, 9, 10}
    refined = [
        {"norad_id": 1, "entry_s": 10.5, "exit_s": 12.0},
        {"norad_id": 8, "entry_s": 0, "exit_s": 1},
        {"norad_id": 9, "entry_s": 0, "exit_s": 1},
        {"norad_id": 10, "entry_s": 0, "exit_s": 1},
    ]

    m = evaluate_request(rref, candidates, refined)
    assert m["lost_first"] == [3] and m["lost_first_border"] == [4]
    assert m["lost_refine"] == [2] and m["lost_refine_border"] == []
    assert sorted(m["false"]) == [9, 10] and m["false_border"] == [8]
    assert m["entry_err_s"] == [(1, 0.5)]

    totals = aggregate([m])
    assert totals["transits"] == 3 and totals["transits_border"] == 1
    assert totals["lost_first"] == 1 and totals["false"] == 2 and totals["error_max_s"] == 0.5


def test_check_sky_pages():

    refrows = [{"norad_id": n, "z_deg": z} for n, z in [(1, 1.0), (2, 2.0), (3, 3.0), (4, 3.0)]]
    good = [([(1, 1.0), (2, 2.0)], 2.5), ([(3, 3.0), (4, 3.0)], 90.0)]
    assert check_sky_pages(refrows, good)["ok"]

    bad = [([(1, 1.0), (3, 3.0)], 3.5), ([(2, 2.0), (4, 3.0)], 90.0)]
    r = check_sky_pages(refrows, bad)
    assert not r["ok"] and r["guarantee_violations"]

    assert check_sky_pages(refrows, good[:1], eps_deg=15.0)["missing"] == [3, 4]
