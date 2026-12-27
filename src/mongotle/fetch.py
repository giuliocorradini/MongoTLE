"""fetch.py

Reads the TLE sets, from which the orbits are propagated. There are three sources: the frozen snapshot of the
experiments, CelesTrak and Space-Track. The downloads are cached for two hours, as CelesTrak asks its users to do.

Example:
    python -m mongotle.fetch --source celestrak --group active
"""

import argparse
import gzip
import hashlib
import logging
import time
from collections.abc import Callable
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, OpenerDirector, Request, build_opener

from .config import DATA_DIR, SNAPSHOT, SNAPSHOT_OBJECTS, SNAPSHOT_SHA256, spacetrack_credentials
from .tle import TLERecord, parse_tle_text

log = logging.getLogger(__name__)

SOURCES = ("snapshot", "celestrak", "spacetrack")
CACHE_DIR = DATA_DIR / "tle_cache"
CACHE_MAX_AGE_S = 2 * 3600
USER_AGENT = "MongoTLE/0.1 (Big Data Analytics course project)"

CELESTRAK_URL = "https://celestrak.org/NORAD/elements/gp.php"
SPACETRACK_URL = "https://www.space-track.org"
# All on-orbit objects (no decay date) with a recent epoch, as 3-line sets.
SPACETRACK_QUERY = "/basicspacedata/query/class/gp/decay_date/null-val/epoch/%3Enow-30/orderby/norad_cat_id/format/3le"


def load_archive(path: Path, sha256: str) -> list[TLERecord]:
    """Records of a compressed TLE set in ``data/snapshots``, after checking that it is the expected one."""

    raw = gzip.decompress(path.read_bytes())
    digest = hashlib.sha256(raw).hexdigest()
    if digest != sha256:
        raise ValueError(f"{path.name}: SHA-256 mismatch: {digest}")

    return parse_tle_text(raw.decode("utf-8"))


def load_snapshot() -> list[TLERecord]:
    """Load the frozen snapshot and check that it is complete."""

    records = load_archive(SNAPSHOT, SNAPSHOT_SHA256)
    if len({record.norad_id for record in records}) != SNAPSHOT_OBJECTS or len(records) != SNAPSHOT_OBJECTS:
        raise ValueError(f"the snapshot must have {SNAPSHOT_OBJECTS} distinct NORAD IDs")

    return records


def _get(opener: OpenerDirector, url: str, data: bytes | None = None) -> str:

    request = Request(url, data=data, headers={"User-Agent": USER_AGENT})
    with opener.open(request, timeout=600) as response:
        return response.read().decode("utf-8", errors="replace")


def _download_celestrak(group: str) -> str:
    return _get(build_opener(), f"{CELESTRAK_URL}?{urlencode({'GROUP': group, 'FORMAT': 'tle'})}")


def _download_spacetrack() -> str:

    user, password = spacetrack_credentials()
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    _get(opener, f"{SPACETRACK_URL}/ajaxauth/login", urlencode({"identity": user, "password": password}).encode())

    return _get(opener, SPACETRACK_URL + SPACETRACK_QUERY)


def _cached(path: Path, download: Callable[[], str], refresh: bool) -> str:
    """Text of the cache file ``path``, downloaded again if it is missing, older than two hours or ``refresh``."""

    if not refresh and path.exists() and time.time() - path.stat().st_mtime < CACHE_MAX_AGE_S:
        log.info("using the cached %s", path)

        return path.read_text()

    log.info("downloading %s", path.stem)
    text = download()
    if not parse_tle_text(text):
        raise RuntimeError(f"the downloaded content is not a TLE set: {text[:200]!r}")

    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(text)
    partial.replace(path)  # atomic: an interrupted download never leaves a truncated cache file

    return text


def load_records(source: str = "celestrak", group: str = "active", refresh: bool = False) -> list[TLERecord]:
    """TLE records of ``source``: "snapshot", "celestrak" (one ``group``) or "spacetrack" (full catalog)."""

    match source:
        case "snapshot":
            return load_snapshot()
        case "celestrak":
            text = _cached(CACHE_DIR / f"celestrak_{group}.tle", lambda: _download_celestrak(group), refresh)
        case "spacetrack":
            text = _cached(CACHE_DIR / "spacetrack_full.tle", _download_spacetrack, refresh)
        case _:
            raise ValueError(f"unknown TLE source: {source!r}")

    return parse_tle_text(text)


def main(source: str, group: str, refresh: bool) -> None:
    """Fill the cache of a source and log how many objects it has."""

    records = load_records(source, group, refresh)
    log.info("%d objects, from %s to %s", len(records), records[0].name, records[-1].name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Download a TLE set into the cache.")
    parser.add_argument("--source", choices=SOURCES, default="celestrak", help="default: %(default)s")
    parser.add_argument("--group", default="active", help="CelesTrak group (default: %(default)s)")
    parser.add_argument("--refresh", action="store_true", help="download again even if the cache is recent")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
