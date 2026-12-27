"""test_ondemand.py

On-demand computation: vectorized propagation against the satellite by satellite one, vectorized helpers against
the code of the queries, comparison of the transits.
No database is required (frozen snapshot only).
"""

from datetime import timedelta

import numpy as np
import pytest

from mongotle.bench import ondemand_compute as od
from mongotle.bench.ondemand import transit_differences
from mongotle.bench.workload import field_arguments, load_requests
from mongotle.config import SNAPSHOT_EPOCH
from mongotle.fetch import load_snapshot
from mongotle.query.geometry import Observer, interpolate_vertices, lonlat_to_vec
from mongotle.tiers import TIERS, tier_for_altitude

MODENA = Observer(44.6471, 10.9252, 34.0)
T0 = SNAPSHOT_EPOCH + timedelta(seconds=300)


@pytest.fixture(scope="module")
def small():
    # a few LEO, MEO, GEO and eccentric objects (every 400th of the catalog)
    return od.OnDemandCatalog.load(load_snapshot()[::400])


def test_vectorized_positions_match_within_one_metre(small):

    k0, k1 = od.segment_range(T0, 600.0)
    times = od.vertex_times(k0, k1 - k0 + 2)
    a = od.propagate_satellite_by_satellite(small.satellites, times)
    b = od.propagate_vectorized(small.array, times)

    assert (np.isfinite(a).all(-1) == np.isfinite(b).all(-1)).all()
    ok = np.isfinite(a).all(-1)
    assert ok.any()
    assert np.linalg.norm(a[ok] - b[ok], axis=-1).max() * 1000.0 < 1.0


def test_segment_range_matches_closed_predicate():

    k0, k1 = od.segment_range(T0, 600.0)
    starts = [SNAPSHOT_EPOCH + timedelta(seconds=30 * k) for k in range(k0, k1 + 1)]

    assert starts[0] == T0 - timedelta(seconds=30) and starts[-1] < T0 + timedelta(seconds=600)
    assert starts[-1] + timedelta(seconds=30) >= T0 + timedelta(seconds=600)
    assert od.segment_range(SNAPSHOT_EPOCH + timedelta(seconds=10), 60.0)[0] == 0  # never before the first segment


def test_tier_index_matches_tier_for_altitude():

    alts = np.concatenate([np.linspace(-100, 45000, 3001), [t.max_altitude for t in TIERS]])
    names = [od._TIER_NAMES[i] for i in od.tier_index(alts)]
    assert names == [tier_for_altitude(float(a)).tier for a in alts]


def test_vectorized_interpolation_equals_interpolate_vertices():

    rng = np.random.default_rng(1)
    lon, lat = rng.uniform(-180, 180, (2, 50)), rng.uniform(-80, 80, (2, 50))
    r = rng.uniform(6600, 42000, (2, 50))
    f = 0.37
    d, rr = od.interpolate_pair(lonlat_to_vec(lon[0], lat[0]), lonlat_to_vec(lon[1], lat[1]), r[0], r[1], f)

    for i in range(50):
        verts = np.array([[lon[0, i], lat[0, i], r[0, i]], [lon[1, i], lat[1, i], r[1, i]]])
        dd, r1 = interpolate_vertices(verts, np.array([30.0 * f]))
        assert np.allclose(d[i], dd[0], atol=1e-12) and abs(rr[i] - r1[0]) < 1e-9


def satellite_by_satellite(monkeypatch, catalog, compute):
    """Run a query with the positions of the satellite by satellite propagation."""

    with monkeypatch.context() as patch:
        patch.setattr(
            od, "propagate_vectorized", lambda _, times: od.propagate_satellite_by_satellite(catalog.satellites, times)
        )

        return compute()


def test_both_propagations_return_identical_rows_on_the_full_catalog_requests(monkeypatch):

    requests = load_requests()
    catalog = od.OnDemandCatalog.load()
    positive = [r for r in requests if r["kind"] == "positive"][:2]
    empty = [r for r in requests if r["kind"] == "empty"][:1]

    for request in positive + empty:
        arguments = field_arguments(request, float(request["window_s"]))
        a = satellite_by_satellite(
            monkeypatch, catalog, lambda arguments=arguments: od.fov_ondemand(catalog, *arguments)
        )
        b = od.fov_ondemand(catalog, *arguments)
        assert a["ids"] == b["ids"] == request["expected_ids_reference"]

        for x, y in zip(a["rows"], b["rows"], strict=True):
            assert abs((x["ingress"] - y["ingress"]).total_seconds()) < 1e-6
            assert abs(x["min_sep_deg"] - y["min_sep_deg"]) < 1e-9


def test_sky_is_the_same_with_both_propagations_and_exact_is_close(small, monkeypatch):

    t = SNAPSHOT_EPOCH + timedelta(seconds=377)
    a = satellite_by_satellite(monkeypatch, small, lambda: od.sky_ondemand(small, MODENA, t, 0.0))
    b = od.sky_ondemand(small, MODENA, t, 0.0, "interp")
    e = od.sky_ondemand(small, MODENA, t, 0.0, "exact")

    assert [r["norad_id"] for r in a["rows"]] == [r["norad_id"] for r in b["rows"]]
    assert [r["z_deg"] for r in b["rows"]] == sorted(r["z_deg"] for r in b["rows"])

    exact = {r["norad_id"]: r for r in e["rows"]}

    for r in b["rows"]:  # interpolation error between 30 s vertices: well below 1 deg
        assert abs(exact[r["norad_id"]]["z_deg"] - r["z_deg"]) < 1.0 if r["norad_id"] in exact else True


def test_transit_differences_pairs_the_passages_of_the_same_satellite():

    def transit(seconds):

        start = SNAPSHOT_EPOCH + timedelta(seconds=seconds)
        return {"norad_id": 1, "ingress": start, "egress": start + timedelta(seconds=2), "min_sep_deg": 0.1}

    twice = [transit(10), transit(500)]
    assert transit_differences(twice, twice[::-1]) == {"time_s": 0.0, "separation_arcsec": 0.0}

    with pytest.raises(RuntimeError):
        transit_differences(twice, twice[:1])
