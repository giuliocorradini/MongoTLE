"""tiers.py

Altitude tiers of the satellites: the table used to store the positions and to query them.

A satellite seen by an observer is displaced from its geocentric direction by the parallax, which depends on
its altitude. Within a tier the parallax changes little, so each tier can be searched in a narrow cone.
"""

from typing import NamedTuple


class Tier(NamedTuple):
    """Band of altitudes in km, upper bound excluded."""

    tier: str
    min_altitude: float
    max_altitude: float


# Designed on the CelesTrak "active" catalog (15923 objects) and frozen, because the tier is stored in
# every document: a new table requires a new ingestion.
TIERS = [
    Tier("T0", 174.1, 463.3),
    Tier("T1", 463.3, 477.9),
    Tier("T2", 477.9, 490.2),
    Tier("T3", 490.2, 556.6),
    Tier("T4", 556.6, 956.7),
    Tier("T5", 956.7, 1489.8),
    Tier("T6", 1489.8, 2795.0),
    Tier("T7", 2795.0, 4551.2),
    Tier("T8", 4551.2, 7503.8),
    Tier("T9", 7503.8, 16099.4),
    Tier("T10", 16099.4, 29119.8),
    Tier("T11", 29119.8, 39773.0),
]


def tier_for_altitude(alt_km: float) -> Tier:
    """Tier containing the altitude; values outside the table belong to the first or to the last tier."""

    return next((tier for tier in TIERS if alt_km < tier.max_altitude), TIERS[-1])
