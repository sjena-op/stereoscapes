#!/usr/bin/env bash
set -euo pipefail

if [[ ! -x ".venv/bin/uvicorn" ]]; then
  echo "Virtual environment not found. Create it with:"
  echo "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  exit 1
fi

exec .venv/bin/uvicorn app.main:app --reload --port 8000
