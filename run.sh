#!/usr/bin/env bash
# Exalt Eye — Linux alpha launcher. Uses ./.venv when present.
set -euo pipefail
cd "$(dirname "$0")"
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python overlay.py "$@"
fi
exec python3 overlay.py "$@"
