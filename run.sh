#!/usr/bin/env bash
# Start the eTIMS demo on http://127.0.0.1:${PORT:-8000}
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
export PORT="${PORT:-8000}"
if [ "${1:-}" = "--reset" ]; then rm -rf data; echo "Demo data reset."; fi
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "$PORT"
