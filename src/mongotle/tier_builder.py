"""tier_builder.py

Designs the altitude tiers for a catalog, from the altitudes of its satellites, and prints them.

A tier is closed when it holds too many satellites or when the parallax changes too much inside it.

Example:
    python -m mongotle.tier_builder --source snapshot
"""

import argparse
import logging
from typing import NamedTuple

import numpy as np

from .config import MU_KM3_S2, R_EARTH_KM
from .fetch import SOURCES, load_records
from .tiers import Tier
from .tle import TLERecord

log = logging.getLogger(__name__)


class TierDesign(NamedTuple):
    """Proposed tier, with its number of satellites and the parallax excursion between the lowest and the highest."""

    tier: Tier
    satellites: int
    excursion_deg: float


def altitude_km(record: TLERecord) -> float | None:
    """Mean altitude from the mean motion of the TLE (third Kepler law); ``None`` if the field is invalid."""

    try:
        revolutions_per_day = record.revolutions_per_day
    except ValueError:
        return None

    if revolutions_per_day <= 0:
        return None

    n = revolutions_per_day * 2.0 * np.pi / 86400.0
    return (MU_KM3_S2 / (n * n)) ** (1.0 / 3.0) - R_EARTH_KM


def parallax_rad(alt_km: float, zenith_distance: float) -> float:
    """Parallax (rad) of an object at ``alt_km`` seen at ``zenith_distance`` (rad)."""

    return float(np.arcsin(np.clip(R_EARTH_KM / (R_EARTH_KM + alt_km) * np.sin(zenith_distance), -1.0, 1.0)))


def build_tiers(
    altitudes: np.ndarray, shares: int = 5, max_excursion_deg: float = 5.0, zenith_distance_deg: float = 70.0
) -> list[TierDesign]:
    """Split the catalog into tiers, going up from the lowest satellite.

    A tier is closed when it holds ``1 / shares`` of the catalog, or when the parallax excursion between its
    lowest and highest satellites would exceed ``max_excursion_deg`` at ``zenith_distance_deg``. The first
    condition acts in the crowded low orbits, the second one in the sparse high orbits.
    """

    altitudes = np.sort(altitudes)
    zenith_distance, max_excursion = np.radians(zenith_distance_deg), np.radians(max_excursion_deg)
    parallax = [parallax_rad(altitude, zenith_distance) for altitude in altitudes]
    max_satellites = int(np.ceil(len(altitudes) / shares))

    designs, first = [], 0

    while first < len(altitudes):
        end = first + 1

        while (
            end < len(altitudes) and end - first < max_satellites and parallax[first] - parallax[end] <= max_excursion
        ):
            end += 1

        # The upper bound is the first satellite of the next tier, so the tiers leave no gaps.
        upper = altitudes[end] if end < len(altitudes) else np.ceil(altitudes[-1]) + 1.0
        tier = Tier(f"T{len(designs)}", float(altitudes[first]), float(upper))
        designs.append(TierDesign(tier, end - first, float(np.degrees(parallax[first] - parallax[end - 1]))))
        first = end

    return designs


def main(source: str, group: str, shares: int, max_excursion: float, max_altitude: float) -> None:
    """Design the tiers for a catalog and print them."""

    altitudes = [altitude_km(record) for record in load_records(source, group)]
    valid = np.array([altitude for altitude in altitudes if altitude is not None and 0 < altitude <= max_altitude])
    log.info("%d satellites, %d discarded", len(valid), len(altitudes) - len(valid))

    print("tier    from (km)      to (km)  satellites  excursion")
    for (name, low, high), satellites, excursion in build_tiers(valid, shares, max_excursion):
        print(f"{name:<4} {low:>12.1f} {high:>12.1f} {satellites:>11} {excursion:>9.2f}°")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Design the altitude tiers for a catalog.")
    parser.add_argument("--source", choices=SOURCES, default="celestrak", help="default: %(default)s")
    parser.add_argument("--group", default="active", help="CelesTrak group (default: %(default)s)")
    parser.add_argument(
        "--shares", type=int, default=5, help="a tier holds at most 1/SHARES of the catalog (default: 5)"
    )
    parser.add_argument("--max-excursion", type=float, default=5.0, help="parallax excursion, degrees (default: 5)")
    parser.add_argument("--max-altitude", type=float, default=50_000.0, help="ignore the higher objects, km")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
