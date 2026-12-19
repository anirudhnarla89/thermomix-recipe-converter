#!/usr/bin/env bash
# Start the app. First run sets up a Python environment and installs packages.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
[ -f .env ] || { cp .env.example .env; echo "Created .env - fill it in, then run ./run.sh again."; exit 1; }
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
echo "Open http://localhost:${PORT}"
exec .venv/bin/uvicorn app.main:app --host "$HOST" --port "$PORT"
