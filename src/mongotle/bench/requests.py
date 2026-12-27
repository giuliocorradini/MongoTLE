"""requests.py

Generates the 30 fixed requests of the latency benchmarks, with the independent reference.

All of them observe from Modena, start 1 to 15 minutes after the epoch and last 10 minutes on a field of 30' x 40';
for every minute there is a positive request and an empty one. Positive pointings follow a visible satellite (transit
by construction, offset by up to 30% of the field) and are rejected if any transit is borderline; empty pointings are
random above 30 degrees of elevation and rejected if any near miss is closer than 3'.

Example:
    python -m mongotle.bench.requests --output /tmp/requests.json
"""

import argparse
import json
import logging
from pathlib import Path

import numpy as np

from ..validation.correctness import DEFAULT_FOV, OBSERVERS, SEED, WINDOW_S, PointingSampler
from ..validation.reference import Catalog, evaluate_requests, iso, pointing_min_elevation
from .workload import REQUESTS_PATH

log = logging.getLogger(__name__)

MODENA = OBSERVERS[0]
MINUTES = range(1, 16)
CANDIDATES = {"positive": 30, "empty": 60}  # per minute
MIN_ELEVATION_DEG = {"positive": 5.0, "empty": 30.0}  # of the pointing, during the whole window
ATTEMPTS = 500
NEAR_MISS_ARCMIN = 3.0
NEAR_GAP_S = 5.0


def _pointing(sampler: PointingSampler, kind: str, t0: int) -> tuple[float, float] | None:
    """A pointing of the given kind, or None if there is no satellite to follow."""

    if kind == "empty":
        return sampler.random_pointing()

    tau = sampler.unaligned(t0 + WINDOW_S // 2 - 90, t0 + WINDOW_S // 2 + 90)
    visible = sampler.visible(tau)
    if not len(visible):
        return None

    ra, dec = sampler.radec_of(int(visible[0]), tau)
    return sampler.random_offset(ra, dec, DEFAULT_FOV)


def candidate_requests(catalog: Catalog) -> list[dict]:
    """Candidate requests, many for every minute and kind."""

    candidates = []

    for minute in MINUTES:
        t0 = 60 * minute
        sampler = PointingSampler(catalog, MODENA, np.random.default_rng([SEED, 3, minute]))

        for kind, wanted in CANDIDATES.items():
            made = 0

            for _ in range(ATTEMPTS):
                if made == wanted:
                    break

                pointing = _pointing(sampler, kind, t0)
                if pointing is None:
                    continue

                if pointing_min_elevation(MODENA, *pointing, t0, WINDOW_S) < MIN_ELEVATION_DEG[kind]:
                    continue

                candidates.append(
                    {
                        "id": f"{kind}-{minute:02d}-{made}",
                        "kind": kind,
                        "minute": minute,
                        "observer": MODENA.as_dict(),
                        "t0_s": t0,
                        "window_s": WINDOW_S,
                        "ra_deg": pointing[0],
                        "dec_deg": pointing[1],
                        "fov_v_arcmin": DEFAULT_FOV[0],
                        "fov_h_arcmin": DEFAULT_FOV[1],
                    }
                )
                made += 1

    return candidates


def _unambiguous(kind: str, result: dict, used: set[int]) -> bool:
    """Whether the reference result leaves no doubt about the answer; positives must not share satellites."""

    clear = all(
        near.get("miss_arcmin", 1e9) > NEAR_MISS_ARCMIN and near.get("time_gap_s", 1e9) > NEAR_GAP_S
        for near in result["near"]
    )

    if kind == "empty":
        return clear and not result["transits"]

    transits = result["transits"]
    return (
        clear
        and bool(transits)
        and not any(transit["borderline"] for transit in transits)
        and not used & {transit["norad_id"] for transit in transits}
    )


def select_requests(candidates: list[dict], results: list[dict]) -> list[dict]:
    """First unambiguous candidate of every minute and kind, with the satellites it must return."""

    by_id = {result["id"]: result for result in results}
    chosen, used = [], set()

    for minute in MINUTES:
        for kind in CANDIDATES:
            for candidate in candidates:
                if (candidate["minute"], candidate["kind"]) != (minute, kind):
                    continue

                result = by_id[candidate["id"]]

                if not _unambiguous(kind, result, used):
                    continue

                expected = sorted({transit["norad_id"] for transit in result["transits"]})
                used |= set(expected)
                chosen.append({**candidate, "expected_ids_reference": expected})
                break
            else:
                raise RuntimeError(f"no valid {kind} request for minute {minute}")

    return chosen


def main(output: Path) -> None:
    """Generate the requests and write them to ``output``."""

    catalog = Catalog()
    candidates = candidate_requests(catalog)
    chosen = select_requests(candidates, evaluate_requests(catalog, candidates))

    order = np.random.default_rng(SEED).permutation(len(chosen))  # fixed interleaving of positive and empty
    requests = [{**chosen[i], "time": iso(chosen[i]["t0_s"])} for i in order]

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(requests, indent=1))

    positive = [len(r["expected_ids_reference"]) for r in requests if r["kind"] == "positive"]
    log.info("%d requests in %s, satellites of the positive ones: %s", len(requests), output, positive)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate the requests of the latency benchmarks.")
    parser.add_argument("--output", type=Path, default=REQUESTS_PATH, help="file to write (default: %(default)s)")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    main(**vars(parser.parse_args()))
