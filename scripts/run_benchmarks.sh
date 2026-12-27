#!/usr/bin/env bash
# Run every benchmark of the report, in the order they need each other.
#
#   scripts/run_benchmarks.sh           caches of the kernel always warm
#   scripts/run_benchmarks.sh --cold    also with cold caches: runs a privileged container that empties the page cache
#
# Nothing else should use MongoDB or the computer in the meantime.
set -euo pipefail
cd "$(dirname "$0")/.."

bench() {
    echo "== $*"
    uv run python -m "mongotle.bench.$1" "${@:2}"
}

bench accuracy
bench generation
bench index_fill
bench id_order
bench update
bench history                                                # loads "history", up to 34.6 million documents
bench whole_sky --collection history
bench dataset --collection history_313 --segments 313
bench cache_states --collections history_313 history "$@"
bench ondemand --collection history_313                      # reads the results of generation and index_fill
bench accessory --collection history_313
bench memory_pressure --collection history "$@"              # last: it copies the largest collection
