"""cli.py

Command line of the queries: which satellites cross the field of a telescope or, when no field is given, which
satellites are above the horizon.

Example:
    python -m mongotle.cli --time 2026-07-10T17:00:00Z --ra 210 --dec 45 --fov-v 30 --fov-h 40 --window 10
    python -m mongotle.cli --time 2026-07-10T17:00:00Z --eps 15
"""

import argparse
import logging
from datetime import UTC, datetime

from pymongo import MongoClient

from .config import DEFAULT_COLLECTION, SITE_ALT_M, SITE_LAT_DEG, SITE_LON_DEG, mongo_settings
from .query.fov import plan_fov
from .query.geometry import Observer
from .query.sky import DEFAULT_EPS_DEG, DEFAULT_TIER_LIMIT, SkyPage, sky_page


def print_transits(transits: list[dict]) -> None:
    """Print one line per transit in the field."""

    print(" NORAD  name                      tier  ingress (UTC)        egress (UTC)         min separation")
    for row in transits:
        print(
            f"{row['norad_id']:>6}  {row['name']:<24.24}  {row['tier']:<4}  {row['ingress']:%Y-%m-%d %H:%M:%S}  "
            f"{row['egress']:%Y-%m-%d %H:%M:%S}  {row['min_sep_deg'] * 60:.2f}'"
        )

    print(f"{len(transits)} transits")


def print_sky(page: SkyPage, time: datetime) -> None:
    """Print the satellites of a page, from the zenith down, and the options that give the next page."""

    print(" NORAD  name                      tier  elevation  distance (km)")
    for row in page.rows:
        print(
            f"{row['norad_id']:>6}  {row['name']:<24.24}  {row['tier']:<4}  {row['elevation_deg']:>8.2f}°  "
            f"{row['range_km']:>13.1f}"
        )

    print(f"{len(page.rows)} satellites down to {90 - page.boundary_deg:.2f}° of elevation")
    if page.next_cursor:
        print(f"next page: --time {time.isoformat()} --cursor {page.next_cursor}")


def main(
    time: datetime,
    lat: float,
    lon: float,
    alt: float,
    ra: float | None,
    dec: float | None,
    fov_v: float | None,
    fov_h: float | None,
    window: float,
    eps: float,
    page_size: int,
    cursor: str | None,
    collection: str,
) -> None:
    """Run the query on the telescope field if there is one, otherwise the query on the whole sky."""

    settings = mongo_settings()
    observer = Observer(lat, lon, alt)

    with MongoClient(settings.app_uri) as client:
        positions = client[settings.db][collection]

        if fov_v is None:
            print_sky(sky_page(positions, observer, time, eps, cursor, page_size), time)
        else:
            plan = plan_fov(observer, time, ra, dec, fov_v, fov_h, window * 60)
            candidates = plan.run(positions)
            print_transits(plan.refine(candidates))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Satellites in a telescope field, or in the whole sky without a field."
    )
    parser.add_argument(
        "--time", type=datetime.fromisoformat, default=datetime.now(UTC), help="ISO 8601 instant, UTC (default: now)"
    )
    parser.add_argument("--collection", default=DEFAULT_COLLECTION, help="default: %(default)s")

    site = parser.add_argument_group("observer (default: the site in .env)")
    site.add_argument("--lat", type=float, default=SITE_LAT_DEG, help="latitude, degrees north")
    site.add_argument("--lon", type=float, default=SITE_LON_DEG, help="longitude, degrees east")
    site.add_argument("--alt", type=float, default=SITE_ALT_M, help="height above the WGS84 ellipsoid, metres")

    field = parser.add_argument_group(
        "telescope field",
        "Pointing in equatorial coordinates of the ICRF, the reference frame fixed to the distant stars used by "
        "modern catalogs (practically the same as J2000). The telescope follows the stars from --time on.",
    )
    field.add_argument("--ra", type=float, help="right ascension of the centre, degrees")
    field.add_argument("--dec", type=float, help="declination of the centre, degrees")
    field.add_argument("--fov-v", type=float, help="height of the field (north-south), arcminutes")
    field.add_argument("--fov-h", type=float, help="width of the field (east-west), arcminutes")
    field.add_argument("--window", type=float, default=10.0, help="length of the exposure, minutes (default: 10)")

    sky = parser.add_argument_group("whole sky")
    sky.add_argument(
        "--eps", type=float, default=DEFAULT_EPS_DEG, help="minimum elevation, degrees (default: %(default)g)"
    )
    sky.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_TIER_LIMIT,
        help="satellites per altitude tier in a page (default: %(default)s)",
    )
    sky.add_argument("--cursor", help="next page: value printed at the end of the previous one (same --time)")

    args = parser.parse_args()
    if len({value is None for value in (args.ra, args.dec, args.fov_v, args.fov_h)}) > 1:
        parser.error("a telescope field needs all of --ra, --dec, --fov-v and --fov-h")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main(**vars(args))
