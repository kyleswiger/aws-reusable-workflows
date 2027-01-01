#!/usr/bin/env bash
# The groomer's tests: offline, standard library only. Run from anywhere.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -B -m unittest discover -s tests -p 'factory_groom*_test.py'
