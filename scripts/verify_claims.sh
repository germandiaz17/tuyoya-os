#!/usr/bin/env bash
# Runs scripts/verify_claims.py with the right BACKEND, FRONTEND and Python.
# Usage: scripts/verify_claims.sh [--fix] [--no-pytest]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [ -z "${BACKEND:-}" ]; then
  if [ -d backend ]; then BACKEND=backend; else BACKEND=be; fi
fi
if [ -z "${FRONTEND:-}" ]; then
  if [ -d frontend ]; then FRONTEND=frontend; else FRONTEND=fe; fi
fi
if [ -z "${PY:-}" ]; then
  for c in "$BACKEND/.venv/bin/python" venv/bin/python python3 python; do
    if command -v "$c" >/dev/null 2>&1 || [ -x "$c" ]; then
      if "$c" -c "import pytest, fastapi" >/dev/null 2>&1; then PY="$c"; break; fi
    fi
  done
fi
: "${PY:?no Python with pytest and fastapi found; set PY=/path/to/python}"
export BACKEND FRONTEND
exec "$PY" scripts/verify_claims.py "$@"
