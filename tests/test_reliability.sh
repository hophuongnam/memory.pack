#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
python3 tests/reliability.py "$@"
if [ "$#" -eq 0 ]; then python3 tests/benchmark_recall.py; fi
