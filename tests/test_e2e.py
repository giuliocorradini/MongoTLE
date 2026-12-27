"""test_e2e.py

End-to-end tests of the command line. The queries run on a MongoDB server (skipped if unreachable) through
``cli.main``, which reads a throw-away collection of the application database, and their printed output is
compared with the same queries run in-process. The parsing of the options needs no database.
"""

import math
import os
import re
import subprocess
import sys
from datetime import timedelta

import numpy as np
import pymongo
import pytest
from skyfield.api import wgs84

from conftest import FIXTURE_START
from mongotle import cli
from mongotle.config import TIMEFIRST_INDEX_KEYS, TIMEFIRST_INDEX_NAME, mongo_settings
from mongotle.query import fov, geometry, sky
from mongotle.times import utc_times
from test_query_unit import MODENA


@pytest.fixture(scope="module")
def coll(small_catalog):

    try:
        settings = mongo_settings()
        client = pymongo.MongoClient(settings.app_uri, serverSelectionTimeoutMS=3000)
        client.admin.command("ping")
    except Exception as exc:  # unreachable server, missing .env, authentication
        pytest.skip(f"MongoDB not reachable: {exc}")

    c = client[settings.db][f"e2e_{os.getpid()}"]
    c.drop()

    _, docs = small_catalog
    c.insert_many([dict(d) for d in docs])
    c.create_index(TIMEFIRST_INDEX_KEYS, name=TIMEFIRST_INDEX_NAME)

    yield c

    c.drop()
    client.close()


def _run_cli(capsys, coll, time, **options):

    arguments = {
        "time": time,
        "lat": MODENA.lat_deg,
        "lon": MODENA.lon_deg,
        "alt": MODENA.alt_m,
        "ra": None,
        "dec": None,
        "fov_v": None,
        "fov_h": None,
        "window": 10.0,
        "eps": 15.0,
        "page_size": 100,
        "cursor": None,
        "collection": coll.name,
    }
    cli.main(**(arguments | options))

    return capsys.readouterr().out


def _aimed_pointing(records, t0):
    """RA/Dec (deg) of the first object that stays well above the horizon, at the middle of a 10-minute window."""

    topos = wgs84.latlon(MODENA.lat_deg, MODENA.lon_deg, elevation_m=MODENA.alt_m)
    tmid = utc_times(t0, [301.4])
    zen = geometry.zenith_icrf(MODENA, utc_times(t0, [0.0, 300.0, 600.0]))

    for rec in records:
        satellite = rec.satellite()
        direction = geometry.unit(np.asarray((satellite - topos).at(tmid).position.km).T[0])
        if (zen @ direction).min() >= math.sin(math.radians(25)):
            ra, dec = (float(v) for v in geometry.vec_to_lonlat(direction))
            return ra, dec, rec.norad_id

    pytest.skip("no fixture object stays above 25 deg elevation in the window")


@pytest.mark.mongo
def test_cli_field_matches_library(capsys, coll, small_catalog):

    records, _ = small_catalog
    t0 = FIXTURE_START + timedelta(seconds=60.37)
    ra, dec, aimed = _aimed_pointing(records, t0)

    plan = fov.plan_fov(MODENA, t0, ra, dec, 30.0, 40.0, 600.0)
    expected = plan.refine(plan.run(coll))

    out = _run_cli(capsys, coll, t0, ra=ra, dec=dec, fov_v=30.0, fov_h=40.0, window=10.0)
    assert aimed in {r["norad_id"] for r in expected}
    assert out.strip().splitlines()[-1] == f"{len(expected)} transits"

    printed = [int(m) for m in re.findall(r"^\s*(\d+)\s+.*\sT\d+\s", out, re.M)]
    assert printed == [r["norad_id"] for r in expected]


@pytest.mark.mongo
def test_cli_sky_pages_follow_the_cursor(capsys, coll):

    t = FIXTURE_START + timedelta(minutes=5, seconds=7.4)
    expected = [r["norad_id"] for page in sky.sky_all(coll, MODENA, t, 15.0, 2) for r in page]
    got, cursor, pages = [], None, 0

    while True:
        out = _run_cli(capsys, coll, t, page_size=2, cursor=cursor)
        got += [int(m) for m in re.findall(r"^\s*(\d+)\s+.*\sT\d+\s", out, re.M)]
        pages += 1

        next_page = re.search(r"^next page: --time (\S+) --cursor (\S+)$", out, re.M)
        if not next_page or pages > 200:
            break

        assert next_page.group(1) == t.isoformat()
        cursor = next_page.group(2)

    assert pages > 1
    assert got == expected


def _cli_process(*args):
    return subprocess.run([sys.executable, "-m", "mongotle.cli", *args], capture_output=True, text=True, timeout=60)


def test_cli_rejects_an_incomplete_field():

    process = _cli_process("--ra", "210", "--dec", "45")
    assert process.returncode == 2
    assert "needs all of --ra, --dec, --fov-v and --fov-h" in process.stderr


def test_cli_help():

    process = _cli_process("--help")
    assert process.returncode == 0

    for option in ("--time", "--ra", "--dec", "--fov-v", "--fov-h", "--window", "--eps", "--page-size", "--cursor"):
        assert option in process.stdout
