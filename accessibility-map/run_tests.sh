#!/usr/bin/env bash
# Reproducible local test runner; uses only the Python standard library.
set -euo pipefail
cd "$(dirname "$0")"
python3 -m unittest discover -s tests -v
