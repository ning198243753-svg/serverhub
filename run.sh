#!/usr/bin/env sh
set -eu

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8080}"

exec python -m uvicorn main:app --host "$HOST" --port "$PORT"
