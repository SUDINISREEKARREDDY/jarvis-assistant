#!/usr/bin/env bash
# Live-session setup for the voice daemon (Run 5, R4; Run 6: also used by the live loop, run_voice.sh --live).
# For the Product Owner's approved live session ONLY (D7).
# NOT run by the engineer. See voice/LIVE_EVAL.md.
#
#   voice/live_setup.sh            install the pinned microphone library into voice-env, then run the checks
#   voice/live_setup.sh --check    only the post-install checks
#   voice/live_setup.sh --remove   uninstall it again (sounddevice, cffi, pycparser; numpy stays)
#
# What it does: installs exactly voice/requirements-voice-live.txt (binary wheels, SHA-256 pinned, no cache) into
# JARVIS_VOICE_ENV (default ~/Desktop/JARVIS-Development/voice-env), writes a marker file there, and checks the
# result. It never opens the microphone, never plays audio, needs no sudo/Homebrew, and changes nothing else.
# Listing the input devices does not open them and does not trigger the macOS Microphone prompt.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
VENV="${JARVIS_VOICE_ENV:-$HOME/Desktop/JARVIS-Development/voice-env}"
PY="$VENV/bin/python"
REQ="$HERE/requirements-voice-live.txt"
MARKER="$VENV/.jarvis-live-setup"

[ -x "$PY" ] || { echo "voice venv not found at $VENV" >&2; exit 2; }
cd "$REPO"

checks() {
  echo "== pip check"; "$PY" -m pip check
  echo "== versions"
  "$PY" -s -c 'import importlib.metadata as m; [print(p, m.version(p)) for p in ("sounddevice", "cffi", "pycparser", "numpy")]'
  echo "== input and output devices (listed only; nothing is opened, nothing is played)"
  "$PY" -s -c 'import sounddevice as sd; d = sd.query_devices(kind="input"); print("default input:", d["name"], int(d["default_samplerate"]), "Hz,", d["max_input_channels"], "channel(s)")'
  "$PY" -s -c 'import sounddevice as sd; d = sd.query_devices(kind="output"); print("default output:", d["name"], int(d["default_samplerate"]), "Hz,", d["max_output_channels"], "channel(s)")'
  echo "== voice tests (no models; microphone libraries stay blocked inside tests)"
  "$PY" -m pytest -q -p no:cacheprovider -m "not models" voice/tests
  echo "OK: the live session can start: measurements (voice/LIVE_EVAL.md, Step 3), then the live loop (Step 5:"
  echo "    JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_voice.sh --live)."
}

case "${1:-}" in
  --check) checks ;;
  --remove)
    "$PY" -m pip uninstall -y sounddevice cffi pycparser
    rm -f "$MARKER"
    echo "Removed. voice-env is back to its default (no microphone library)." ;;
  "")
    if [ "${JARVIS_VOICE_ALLOW_MICROPHONE:-}" != "1" ]; then
      echo "Refused: set JARVIS_VOICE_ALLOW_MICROPHONE=1 (Product Owner's approved live session only)." >&2; exit 2
    fi
    read -r -p "Install the microphone library into $VENV? Type YES: " answer
    [ "$answer" = "YES" ] || { echo "Not installed."; exit 2; }
    "$PY" -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r "$REQ"
    date "+installed %Y-%m-%d %H:%M:%S %Z from voice/requirements-voice-live.txt" > "$MARKER"
    checks ;;
  -h|--help) sed -n '2,14p' "$0" ;;
  *) echo "unknown option: $1" >&2; exit 2 ;;
esac
