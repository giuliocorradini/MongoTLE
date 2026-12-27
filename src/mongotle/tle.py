"""tle.py

Two-line element sets (TLE), the text that describes the orbit of a satellite: the record of one object and the
parser of a whole set.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cached_property

from skyfield.api import EarthSatellite

from .times import timescale

# Alpha-5 catalog numbers: a leading letter stands for the first two digits, from A = 10 to Z = 33 (no I and O).
_ALPHA5 = {letter: value for value, letter in enumerate("ABCDEFGHJKLMNPQRSTUVWXYZ", start=10)}


@dataclass(frozen=True)
class TLERecord:
    """Two-line element set of one object, whose fields are at fixed columns of the two lines."""

    name: str
    _line1: str
    _line2: str

    @cached_property
    def norad_id(self) -> int:
        """Catalog number of the object."""

        number = self._line1[2:7].strip()
        return _ALPHA5[number[0]] * 10_000 + int(number[1:]) if number[0].isalpha() else int(number)

    @property
    def epoch(self) -> datetime:
        """Instant the elements refer to, stored as a two-digit year (from 1957) and a fractional day of the year."""

        short_year, day = int(self._line1[18:20]), float(self._line1[20:32])
        year = 2000 + short_year if short_year < 57 else 1900 + short_year
        return datetime(year, 1, 1, tzinfo=UTC) + timedelta(days=day - 1.0)

    @property
    def revolutions_per_day(self) -> float:
        """Mean motion."""

        return float(self._line2[52:63])

    def satellite(self) -> EarthSatellite:
        """Skyfield object that propagates the orbit."""

        return EarthSatellite(self._line1, self._line2, self.name, timescale())


def parse_tle_text(text: str) -> list[TLERecord]:
    """Parse element sets of two lines, or of three lines with the name first."""

    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    records = []

    for i, (line1, line2) in enumerate(zip(lines, lines[1:], strict=False)):
        if not (line1.startswith("1 ") and line2.startswith("2 ")):
            continue

        has_name = i > 0 and not lines[i - 1].startswith(("1 ", "2 "))
        name = lines[i - 1].removeprefix("0 ").strip() if has_name else f"CATALOG {line1[2:7].strip()}"
        records.append(TLERecord(name, line1, line2))

    return records
