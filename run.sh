#!/usr/bin/env sh
# Dev machine (macOS/Linux): create venv on first run, install deps, start the UI.
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
if [ ! -x .venv/bin/python ]; then
  "$PY" -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
fi
.venv/bin/python -m pip install -q -r requirements.txt
exec .venv/bin/python -m ppa serve "$@"
