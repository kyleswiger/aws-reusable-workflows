#!/usr/bin/env bash
# Runs the offline tests of scripts/factory/implement_*.py, so that lint.yml's *.test.sh glob finds them.
#   bash tests/factory_implement.test.sh
set -euo pipefail
python3 "$(dirname "$0")/factory_implement_test.py"
