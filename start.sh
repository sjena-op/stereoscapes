#!/usr/bin/env bash
set -euo pipefail

if [[ ! -x ".venv/bin/uvicorn" ]]; then
  echo "Virtual environment not found. Create it with:"
  echo "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  exit 1
fi

ROOT_PATH_ARGS=()
if [[ -n "${ROOT_PATH:-}" ]]; then
  ROOT_PATH_ARGS=(--root-path "$ROOT_PATH")
fi

exec .venv/bin/uvicorn app.main:app --reload --host 0.0.0.0 --port 10000 --proxy-headers "${ROOT_PATH_ARGS[@]}"
