#!/usr/bin/env bash
# Start the JARVIS voice daemon (plan §4.1). Runs in its own venv OUTSIDE the repo.
#
#   voice/run_voice.sh --check            check the models folder (size + SHA-256) and exit
#   voice/run_voice.sh --file IN.wav      run one conversation from a WAV file (no microphone)
#   voice/run_voice.sh --live-eval        live-microphone evaluation: NEEDS the Product Owner's approval
#                                         (see voice/LIVE_EVAL.md); refuses unless JARVIS_VOICE_ALLOW_MICROPHONE=1
#   voice/run_voice.sh --stop             ask a running daemon to stop listening (via the backend)
#
# Environment: JARVIS_VOICE_ENV (default ~/Desktop/JARVIS-Development/voice-env),
#              JARVIS_VOICE_MODELS_DIR (default ~/Desktop/JARVIS-Development/voice-models).
# Nothing is installed by this script; no LaunchAgent is created; no audio is stored.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
VENV="${JARVIS_VOICE_ENV:-$HOME/Desktop/JARVIS-Development/voice-env}"
PY="$VENV/bin/python"

if [ ! -x "$PY" ]; then
  echo "voice venv not found at $VENV" >&2
  echo "create it: python3.11 -m venv \"$VENV\" && \"$VENV/bin/python\" -m pip install --only-binary=:all: --require-hashes -r \"$HERE/requirements-voice.txt\"" >&2
  exit 2
fi

# Offline: never download models or packages at run time; no telemetry; no proxies for loopback.
export HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 TRANSFORMERS_OFFLINE=1
export NO_PROXY="127.0.0.1,localhost,::1"

cd "$REPO"
case "${1:-}" in
  --check)     shift; exec "$PY" -s -E -m voice.check_models "$@" ;;
  --live-eval) shift; exec "$PY" -s -E -m voice.live_eval "$@" ;;
  ""|-h|--help) sed -n '2,13p' "$0"; exit 0 ;;
  *)           exec "$PY" -s -E -m voice.daemon "$@" ;;
esac
