"""config.py

Constants shared by the whole package, and settings read from the environment or from the file ``.env``: MongoDB and
Space-Track credentials, observation site, benchmarks.
"""

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parents[2]  # of the repository
DATA_DIR = ROOT / "data"

DEFAULT_COLLECTION = "positions"

# Benchmarks
BENCH_DB = os.getenv("MONGO_BENCH_DB", "mongotle_bench")  # used with the root credentials
BENCH_OUT = Path(os.getenv("BENCH_OUT", ROOT / "bench_out"))  # directory of the results
MONGO_CONTAINER = os.getenv("MONGO_CONTAINER", "mongotle-mongo")  # name in docker-compose.yml

R_EARTH_KM = 6371.0  # mean radius
MU_KM3_S2 = 398_600.4418  # gravitational parameter of the Earth

SEGMENT_SECONDS = 30.0  # time covered by one document

# Index of the positions collection: equality on the tier, then the time, then the region of sky.
TIMEFIRST_INDEX_NAME = "timefirst"
TIMEFIRST_INDEX_KEYS = [("tier", 1), ("seg_start", 1), ("location", "2dsphere")]

# Catalog of 10 July 2026, common to all the experiments; the epoch is the start of every stored history.
SNAPSHOT = DATA_DIR / "snapshots" / "celestrak_active_2026-07-10.tle.gz"
SNAPSHOT_SHA256 = "da4979eac9e8b1d1716470b7d68380e0b70f42f794d21255b24aaefd7678e90e"
SNAPSHOT_OBJECTS = 15985
SNAPSHOT_EPOCH = datetime(2026, 7, 10, 16, 31, 38, 323000, tzinfo=UTC)

# Default observation site
SITE_LAT_DEG = float(os.getenv("OBS_LAT", "44.6471"))
SITE_LON_DEG = float(os.getenv("OBS_LON", "10.9252"))
SITE_ALT_M = float(os.getenv("OBS_ALT_M", "34"))


@dataclass(frozen=True)
class MongoSettings:
    """MongoDB server and database. Each URI needs only the credentials of its own user."""

    db: str
    host: str
    port: int
    replica_set: str

    def _uri(self, user: str, password: str, auth_source: str) -> str:
        return (
            f"mongodb://{quote_plus(user)}:{quote_plus(password)}@{self.host}:{self.port}/{self.db}"
            f"?authSource={auth_source}&replicaSet={self.replica_set}"
        )

    @property
    def app_uri(self) -> str:
        """Connection URI of the application user, who can only access the database ``db``."""

        return self._uri(_required("MONGO_APP_USERNAME"), _required("MONGO_APP_PASSWORD"), self.db)

    @property
    def admin_uri(self) -> str:
        """Connection URI of the root user."""

        return self._uri(_required("MONGO_ROOT_USERNAME"), _required("MONGO_ROOT_PASSWORD"), "admin")


def _required(name: str) -> str:

    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name} (see .env.example)")

    return value


def spacetrack_credentials() -> tuple[str, str]:
    """User and password of the Space-Track account, needed only to download from there."""

    return _required("SPACETRACK_USER"), _required("SPACETRACK_PASS")


@lru_cache(maxsize=1)
def mongo_settings() -> MongoSettings:
    """Read the MongoDB settings from the environment."""

    return MongoSettings(
        db=os.getenv("MONGO_DB", "mongotle"),
        host=os.getenv("MONGO_ADVERTISED_HOST", "localhost"),
        port=int(os.getenv("MONGO_PORT", "27017")),
        replica_set=os.getenv("MONGO_REPLICA_SET", "rs0"),
    )
