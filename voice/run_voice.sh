#!/usr/bin/env bash
# Start the JARVIS voice daemon (plan §4.1). Runs in its own venv OUTSIDE the repo.
#
#   voice/run_voice.sh --check            check the models folder (size + SHA-256) and exit
#   voice/run_voice.sh --demo [--out F]   one conversation on audio FILES with the real models and the real
#                                         backend in-process (voice.demo_file_conversation; waits for an idle
#                                         Ollama with qwen3:4b, else exits 3 "SKIPPED"); no microphone
#   voice/run_voice.sh --live-eval        live-microphone evaluation: NEEDS the Product Owner's approval
#                                         (see voice/LIVE_EVAL.md); refuses unless JARVIS_VOICE_ALLOW_MICROPHONE=1
#   voice/run_voice.sh --live [--echo headphones|speakers] [--activation push_to_talk|wake_word|both]
#                                         the live daemon (Run 6): microphone + speaker + backend. ONLY in the
#                                         Product Owner's guided session (voice/LIVE_EVAL.md, part B); refuses
#                                         unless JARVIS_VOICE_ALLOW_MICROPHONE=1 AND the pinned library from
#                                         voice/live_setup.sh is installed, then asks for YES. Push-to-talk is the
#                                         default; Stop: key s, the web UI's Stop button, or "stop listening".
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
  --demo)      shift; exec "$PY" -s -E -m voice.demo_file_conversation --idle-gate "$@" ;;
  --live-eval) shift; exec "$PY" -s -E -m voice.live_eval "$@" ;;
  --live)      shift; exec "$PY" -s -E -m voice.daemon "$@" ;;
  -h|--help)   sed -n '2,19p' "$0"; exit 0 ;;
  *)           sed -n '2,19p' "$0" >&2; exit 2 ;;
esac
