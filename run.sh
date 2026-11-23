#!/usr/bin/env bash
# Start the JARVIS backend (localhost only, port 8001 by default).
#
# Usage:   ./run.sh
# Config:  JARVIS_* environment variables (see README.md), e.g.
#          JARVIS_ENABLE_DOCS=true ./run.sh
#
# Order of checks: virtualenv -> configuration (fails closed on a non-loopback
# host, port 8000 or a remote Ollama URL) -> port free -> Ollama reachable
# (warning only) -> start. Nothing is installed or downloaded by this script.
set -euo pipefail

cd "$(dirname "$0")"
PY=".venv/bin/python"

if [[ ! -x "$PY" ]]; then
  echo "error: .venv not found. Create it with:" >&2
  echo "  python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 11) else 1)'; then
  echo "error: .venv must use Python 3.11 (found $("$PY" -V 2>&1))" >&2
  exit 1
fi

# Validate configuration first; prints "HOST PORT".
if ! read -r HOST PORT < <("$PY" -m backend --check-config); then
  exit 2
fi
if [[ -z "${PORT:-}" ]]; then
  exit 2   # --check-config already printed the reason to stderr
fi

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "error: port $PORT is already in use:" >&2
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >&2 || true
  echo "If that is an older JARVIS instance, stop it first (Ctrl+C in its terminal)." >&2
  exit 1
fi

OLLAMA_URL="${JARVIS_OLLAMA_URL:-http://127.0.0.1:11434}"
if ! curl -s --noproxy '*' -m 3 "${OLLAMA_URL%/}/api/version" >/dev/null; then
  echo "warning: Ollama is not reachable at $OLLAMA_URL; /chat will return 503 until it is (run: ollama serve)" >&2
fi

echo "Starting JARVIS on http://$HOST:$PORT"
exec "$PY" -m backend
