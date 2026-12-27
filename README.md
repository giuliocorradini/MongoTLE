# MongoTLE

MongoTLE uses MongoDB to answer two questions about satellites: which ones will cross the field of a telescope during
an exposure, and which ones are above the horizon at a given instant.

It downloads the orbits of the active satellites (TLE sets), computes their positions in advance and stores them in
MongoDB, one document per satellite every 30 seconds, with a `2dsphere` index. The repository contains the ingestion,
a command line for the two queries and the benchmarks of the report, which is in [docs/](docs/) (in Italian).

## Install

You need Docker, Docker Compose and [uv](https://docs.astral.sh/uv/), which also installs Python 3.13 if missing.

```bash
git clone https://github.com/giuliocorradini/MongoTLE.git
cd MongoTLE
uv sync
cp .env.example .env    # then replace the two "change-me" passwords
```

## Start MongoDB and load the positions

```bash
docker compose up -d --wait
uv run python -m mongotle.ingest --hours 1
```

The ingestion downloads the current catalog from CelesTrak and stores the positions of the next hour, about 2 million
documents. Only the stored interval can be queried: use `--hours` to make it longer and `--start` to move it. Running
the ingestion again replaces the previous positions.

## Queries

The observer is in Modena by default; change it in `.env`, or with `--lat`, `--lon` and `--alt`. Without `--time` the
queries start now. `--help` lists all the options.

**Telescope field.** The satellites that cross a field 30' high and 40' wide around the galaxy M81 in a 10 minute
exposure, with the instants of entry and exit:

```bash
uv run python -m mongotle.cli --ra 148.9 --dec 69.4 --fov-v 30 --fov-h 40 --window 10
```

`--ra` and `--dec` are in degrees, `--fov-v` and `--fov-h` in arcminutes, `--window` in minutes. The field is small, so
an exposure may have no transits. The pointing must stay above the horizon for the whole exposure: from Modena, M81
always does.

**Whole sky.** The satellites at least 15 degrees above the horizon, starting from the zenith:

```bash
uv run python -m mongotle.cli --eps 15
```

The result is divided into pages. The last line prints necessary options for the next page.

## Benchmarks

### Catalogs

Benchmarks don't use the current catalog but two fixed ones, so that the results can be compared with the report.
CelesTrak only distributes the current catalog, so they are attached to the
[catalogs release](https://github.com/giuliocorradini/MongoTLE/releases/tag/catalogs) of this repository. Download both
into `data/snapshots/`, without renaming or decompressing them:

| File | Satellites | Used by |
|---|---|---|
| `celestrak_active_2026-07-10.tle.gz` | 15985 | all the benchmarks and the tests |
| `celestrak_active_2026-12-22.tle.gz` | 15744 | `update`, as the newer catalog |

They are gzip files with three lines per satellite: the name, then the two lines of the TLE. The content is checked
with SHA-256 when it is loaded, so a different catalog is rejected.

The orbital data are produced by USSPACECOM, published on [Space-Track.org](https://www.space-track.org) and were
downloaded from [CelesTrak](https://celestrak.org).

### Running them

```bash
scripts/run_benchmarks.sh           # all of them, in the right order
scripts/run_benchmarks.sh --cold    # also the measurements with cold caches
```

The whole series takes about 4 hours on an Apple M2 with 16 GB of memory and needs at least 25 GB of free disk space.
Each benchmark can also be run alone, with `uv run python -m mongotle.bench.<name>`:

| Name | What it does | Report |
|---|---|---|
| `accuracy` | compares the answers of the two queries with an independent computation | Section A.5 |
| `generation` | measures how many documents per second are computed, without the database | Section 5.6 |
| `index_fill` | builds the index before or after the load and compares time and size | Section 4.2 |
| `id_order` | compares an integer `_id` with an ObjectId: insertion time and size of the index | Section A.4 |
| `update` | compares four ways to update the positions while clients read them | Section 4.3 |
| `history` | times the telescope field with five indexes, from 1 to 34.6 million documents, with the time condition inside or outside the `$or` | Sections 5.2 and 5.3 |
| `whole_sky` | times the whole sky with the two compound indexes | Section 5.4 |
| `cache_states` | times the first request with warm and empty caches | Section 5.5 |
| `memory_pressure` | compares a compact and a bloated index as the memory shrinks | Section 5.5 |
| `ondemand` | compares the database with positions computed at every request | Section 5.6 |
| `accessory` | shows the plans of two simpler queries: the track of a satellite and the count per altitude tier | Section A.2 |

Some of them query a collection that must be loaded first:

- `history` is loaded by the benchmark with the same name; `whole_sky`, `cache_states` and `memory_pressure` use it.
- `history_313` is used by `cache_states`, `ondemand` and `accessory`. To load it:
  `uv run python -m mongotle.bench.dataset --collection history_313 --segments 313`

`ondemand` also reads the results of `generation` and `index_fill`, if there are any, to estimate the cost of the
stored positions.

The results are written to `bench_out/<name>/`, with the tables in `summary.md`. The benchmarks work in a separate
database, `mongotle_bench`. `cache_states` and `memory_pressure` restart the MongoDB container, and with `--cold` they
also run a privileged container that empties the page cache of the machine that hosts Docker.
