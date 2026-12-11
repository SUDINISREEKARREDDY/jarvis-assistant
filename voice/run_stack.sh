#!/usr/bin/env bash
# One command for the guided live session (Run 7): checks, backend, then the live voice daemon.
#
#   voice/run_stack.sh --dry-run            run the read-only checks and print what would start; opens nothing
#   JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_stack.sh [--model NAME] [--echo headphones|speakers]
#                                           [--activation push_to_talk|wake_word|both]
#
# 1. Checks (read-only): Ollama reachable, the model installed, the voice models folder (sizes), the agent
#    config (backend.agent.selfcheck), the live-audio setup marker from voice/live_setup.sh, ports 8001 and 8000
#    free, the microphone permission flag.
# 2. Starts the backend (./run.sh) on 127.0.0.1:8001 with JARVIS_VOICE_ENABLED=true, JARVIS_AGENT_CONFIG_FILE and
#    JARVIS_PRIMARY_MODEL, in its own process group (Ctrl-C reaches only the daemon), and waits for /health.
# 3. Runs the live daemon (voice/run_voice.sh --live) in the foreground: it asks for YES and starts muted.
# 4. When the daemon ends (q, Ctrl-C, an error), stops the backend IT started: by its exact PID, after `ps -p`
#    shows the same process (same start time), with kill -INT (kill -TERM only if it is still running
#    after 15 s). It never stops anything it did not start.
#
# Environment (all optional):
#   JARVIS_PRIMARY_MODEL     the reply model (default: qwen3:4b-instruct-2507-q4_K_M, the Run 7 recommendation)
#   JARVIS_FALLBACK_MODEL    fallback model (default: none; e.g. qwen3:4b)
#   JARVIS_STREAM_PASSTHROUGH_MODELS  Run 8 (E7): models whose replies stream sentence by sentence. If you set it
#                            (even to empty), your value is used as it is. If unset, it is set to the chosen model
#                            ONLY when that model is in the built-in list of models measured not to reason
#                            (qwen3:4b-instruct-2507-q4_K_M, llama3.2:3b); never for qwen3:4b; otherwise empty.
#   JARVIS_AGENT_CONFIG_FILE agent config (default ~/Desktop/JARVIS-Development/jarvis-config/agent.json)
#   JARVIS_OLLAMA_URL        default http://127.0.0.1:11434
#   JARVIS_VOICE_ENV         voice venv (default ~/Desktop/JARVIS-Development/voice-env)
# Test hooks (used only by voice/tests/test_run_stack.py with fakes): JARVIS_STACK_PORT (a port above 18000),
#   JARVIS_STACK_BACKEND_CMD, JARVIS_STACK_DAEMON_CMD, JARVIS_STACK_PY, JARVIS_STACK_HEALTH_WAIT_S (default 60).
# Nothing is installed; no LaunchAgent; no audio is stored; nothing is killed by name.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
DEFAULT_MODEL="qwen3:4b-instruct-2507-q4_K_M"
MODEL="${JARVIS_PRIMARY_MODEL:-$DEFAULT_MODEL}"
FALLBACK="${JARVIS_FALLBACK_MODEL:-}"
AGENT="${JARVIS_AGENT_CONFIG_FILE:-$HOME/Desktop/JARVIS-Development/jarvis-config/agent.json}"
OLLAMA_URL="${JARVIS_OLLAMA_URL:-http://127.0.0.1:11434}"
VENV="${JARVIS_VOICE_ENV:-$HOME/Desktop/JARVIS-Development/voice-env}"
VPY="$VENV/bin/python"
PY="${JARVIS_STACK_PY:-$REPO/.venv/bin/python}"
PORT="${JARVIS_STACK_PORT:-8001}"
HEALTH_WAIT="${JARVIS_STACK_HEALTH_WAIT_S:-60}"
DRY=0
DAEMON_ARGS=()
# Run 8 (E7): measured in Run 7 (RUN7_MODEL_BENCH.md) to write no reasoning. qwen3:4b reasons: never listed here.
NON_REASONING_MODELS=("qwen3:4b-instruct-2507-q4_K_M" "llama3.2:3b")

usage() { sed -n '2,29p' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1; shift ;;
    --model) [ $# -ge 2 ] || { echo "--model needs a name" >&2; exit 2; }; MODEL="$2"; shift 2 ;;
    --echo|--activation)
      [ $# -ge 2 ] || { echo "$1 needs a value" >&2; exit 2; }; DAEMON_ARGS+=("$1" "$2"); shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Strict values only (they end up in the environment of the backend).
if ! [[ "$MODEL" =~ ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$ ]]; then echo "invalid model name" >&2; exit 2; fi
if [ -n "$FALLBACK" ] && ! [[ "$FALLBACK" =~ ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$ ]]; then
  echo "invalid JARVIS_FALLBACK_MODEL" >&2; exit 2
fi
if [ "$FALLBACK" = "$MODEL" ]; then echo "JARVIS_FALLBACK_MODEL must differ from the model" >&2; exit 2; fi
# Sentence streaming (E7): a value the user set always wins (also an empty one); otherwise only a built-in model.
if [ "${JARVIS_STREAM_PASSTHROUGH_MODELS+set}" = set ]; then
  PASSTHROUGH="$JARVIS_STREAM_PASSTHROUGH_MODELS"
  PT_WHY="set by you"
  IFS=',' read -r -a _pt <<<"$PASSTHROUGH"
  for n in ${_pt[@]+"${_pt[@]}"}; do
    n="${n#"${n%%[![:space:]]*}"}"; n="${n%"${n##*[![:space:]]}"}"
    if ! [[ "$n" =~ ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$ ]]; then
      echo "invalid JARVIS_STREAM_PASSTHROUGH_MODELS" >&2; exit 2
    fi
  done
else
  PASSTHROUGH=""
  PT_WHY="off: $MODEL is not in the built-in list of models measured not to reason"
  for k in "${NON_REASONING_MODELS[@]}"; do
    if [ "$MODEL" = "$k" ]; then PASSTHROUGH="$MODEL"; PT_WHY="on: $MODEL was measured not to reason"; fi
  done
fi
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || { [ "$PORT" != 8001 ] && [ "$PORT" -le 18000 ]; } || [ "$PORT" -gt 65535 ]; then
  echo "JARVIS_STACK_PORT must be 8001 or a test port above 18000" >&2; exit 2
fi
if ! [[ "$HEALTH_WAIT" =~ ^[0-9]+$ ]] || [ "$HEALTH_WAIT" -lt 1 ] || [ "$HEALTH_WAIT" -gt 300 ]; then
  echo "JARVIS_STACK_HEALTH_WAIT_S must be 1-300" >&2; exit 2
fi

problems=0
ok()   { echo "  ok    $*"; }
bad()  { echo "  FAIL  $*"; problems=$((problems + 1)); }
note() { echo "  note  $*"; }

listening() {   # prints the listener PIDs on a TCP port (empty if free)
  lsof -nP -t -iTCP:"$1" -sTCP:LISTEN 2>/dev/null || true
}

echo "JARVIS live stack: checks"
[ -x "$PY" ] && ok "backend venv" || bad "backend venv not found at $PY"
[ -x "$VPY" ] && ok "voice venv" || bad "voice venv not found at $VENV"

if curl -s --noproxy '*' -m 3 "${OLLAMA_URL%/}/api/version" >/dev/null 2>&1; then
  ok "Ollama reachable at $OLLAMA_URL"
  tags="$(curl -s --noproxy '*' -m 5 "${OLLAMA_URL%/}/api/tags" 2>/dev/null || true)"
  if [ -x "$PY" ] && printf '%s' "$tags" | "$PY" -c 'import json,sys
m=sys.argv[1]; d=json.load(sys.stdin)
sys.exit(0 if any(x.get("name") == m for x in d.get("models", [])) else 1)' "$MODEL" 2>/dev/null; then
    ok "model $MODEL installed"
  else
    bad "model $MODEL is not installed (ollama list); choose another with --model or JARVIS_PRIMARY_MODEL"
  fi
else
  bad "Ollama is not reachable at $OLLAMA_URL (start it: ollama serve)"
fi

if [ -x "$VPY" ] && (cd "$REPO" && "$VPY" -s -E -m voice.check_models --quick >/dev/null 2>&1); then
  ok "voice models folder (sizes)"
else
  bad "voice models missing or wrong (voice/run_voice.sh --check shows the details)"
fi

if [ -f "$AGENT" ] && [ -x "$PY" ] && (cd "$REPO" && "$PY" -m backend.agent.selfcheck --config "$AGENT" >/dev/null 2>&1); then
  ok "agent config valid ($AGENT)"
else
  bad "agent config missing or invalid: $AGENT (check: .venv/bin/python -m backend.agent.selfcheck --config <file>)"
fi

if [ -f "$VENV/.jarvis-live-setup" ]; then
  ok "live-audio library installed (voice/live_setup.sh marker)"
else
  bad "live-audio library not installed: run JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/live_setup.sh first (LIVE_EVAL.md Step 1)"
fi

for p in "$PORT" 8000; do
  pids="$(listening "$p")"
  if [ -n "$pids" ]; then
    bad "port $p is in use (PID $(echo $pids | tr '\n' ' ')); this script never stops it: close that program first"
  else
    ok "port $p free"
  fi
done

if [ "${JARVIS_VOICE_ALLOW_MICROPHONE:-}" = "1" ]; then
  ok "JARVIS_VOICE_ALLOW_MICROPHONE=1"
else
  bad "JARVIS_VOICE_ALLOW_MICROPHONE=1 is not set (only for the guided live session)"
fi
[ -f "$REPO/frontend/dist/index.html" ] && ok "web UI built" || note "web UI not built: cd frontend && npm run build (the voice loop works without it)"

if [ -n "${JARVIS_STACK_BACKEND_CMD:-}" ]; then read -r -a BACKEND_CMD <<<"$JARVIS_STACK_BACKEND_CMD"; else BACKEND_CMD=("$REPO/run.sh"); fi
if [ -n "${JARVIS_STACK_DAEMON_CMD:-}" ]; then read -r -a DAEMON_CMD <<<"$JARVIS_STACK_DAEMON_CMD"; else DAEMON_CMD=("$HERE/run_voice.sh" --live); fi
DAEMON_CMD+=(${DAEMON_ARGS[@]+"${DAEMON_ARGS[@]}"})

echo
echo "Plan:"
echo "  backend: JARVIS_HOST=127.0.0.1 JARVIS_PORT=$PORT JARVIS_VOICE_ENABLED=true JARVIS_AGENT_CONFIG_FILE=$AGENT"
echo "           JARVIS_PRIMARY_MODEL=$MODEL JARVIS_FALLBACK_MODEL=${FALLBACK:-<none>}"
echo "           JARVIS_STREAM_PASSTHROUGH_MODELS=${PASSTHROUGH:-<none>} (sentence streaming $PT_WHY)"
echo "           ${BACKEND_CMD[*]}"
echo "  wait for http://127.0.0.1:$PORT/health, then: JARVIS_VOICE_ALLOW_MICROPHONE=1 ${DAEMON_CMD[*]}"
echo "  on exit: stop the backend by its PID (kill -INT after ps -p)"

if [ "$DRY" = 1 ]; then
  echo
  if [ "$problems" -eq 0 ]; then echo "DRY RUN: all checks passed; nothing was started."; else
    echo "DRY RUN: $problems check(s) failed; nothing was started."; fi
  exit 0
fi
if [ "$problems" -ne 0 ]; then
  echo; echo "Refused: $problems check(s) failed (see above). Nothing was started." >&2
  exit 2
fi

LOGDIR="$(mktemp -d "${TMPDIR:-/tmp}/jarvis-stack.XXXXXX")"
chmod 700 "$LOGDIR"
LOG="$LOGDIR/backend.log"            # backend log lines carry no message text (P0/P1 logging rules)
BPID=""
BSIG=""

# Identity of a process = its PID plus its start time (unchanged when run.sh execs Python; a reused PID has a
# different start time). Empty when the PID is gone.
proc_sig() { ps -p "$1" -o lstart= 2>/dev/null || true; }

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if [ -n "$BPID" ]; then
    if [ -n "$BSIG" ] && [ "$(proc_sig "$BPID")" = "$BSIG" ]; then
      echo "Stopping the backend (PID $BPID) ..."
      kill -INT "$BPID" 2>/dev/null || true
      for _ in $(seq 1 150); do [ -n "$(proc_sig "$BPID")" ] || break; sleep 0.1; done
      if [ "$(proc_sig "$BPID")" = "$BSIG" ]; then
        echo "The backend is still running after 15 s; sending TERM to PID $BPID." >&2
        kill -TERM "$BPID" 2>/dev/null || true
        for _ in $(seq 1 50); do [ -n "$(proc_sig "$BPID")" ] || break; sleep 0.1; done
      fi
      [ -z "$(proc_sig "$BPID")" ] && echo "Backend stopped." || echo "warning: backend PID $BPID did not stop" >&2
    elif [ -n "$(proc_sig "$BPID")" ]; then
      echo "warning: PID $BPID is no longer the backend this script started; not touched." >&2
    fi
  fi
  if [ "$rc" -ne 0 ] && [ -s "$LOG" ]; then echo "--- last backend log lines ---" >&2; tail -n 15 "$LOG" >&2; fi
  rm -rf "$LOGDIR"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo
echo "Starting the backend on http://127.0.0.1:$PORT ..."
set -m                                  # own process group: Ctrl-C in this terminal reaches only the daemon
env JARVIS_HOST=127.0.0.1 JARVIS_PORT="$PORT" JARVIS_VOICE_ENABLED=true JARVIS_AGENT_CONFIG_FILE="$AGENT" \
    JARVIS_PRIMARY_MODEL="$MODEL" JARVIS_FALLBACK_MODEL="$FALLBACK" JARVIS_STREAM_PASSTHROUGH_MODELS="$PASSTHROUGH" \
    "${BACKEND_CMD[@]}" >"$LOG" 2>&1 </dev/null &
BPID=$!
set +m
BSIG="$(proc_sig "$BPID")"

healthy=0
for _ in $(seq 1 $((HEALTH_WAIT * 2))); do
  [ -n "$(proc_sig "$BPID")" ] || break
  if curl -s --noproxy '*' -m 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/health" 2>/dev/null | grep -q '^200$'; then
    healthy=1; break
  fi
  sleep 0.5
done
if [ "$healthy" != 1 ]; then
  echo "The backend did not become healthy within $HEALTH_WAIT s." >&2
  exit 1
fi
if ! listening "$PORT" | grep -qx "$BPID"; then
  echo "Port $PORT is not served by the backend this script started (PID $BPID); stopping." >&2
  exit 1
fi
echo "Backend PID $BPID: $(ps -p "$BPID" -o command= 2>/dev/null || true)"

cat <<EOF

JARVIS is running.
  Web page:   http://127.0.0.1:$PORT/app/   (the Voice panel shows the daemon's state)
  Model:      $MODEL
  Keys (each followed by Return): Return = talk, s = STOP listening, x = stop speaking, r = resume,
              e = end the conversation, q = quit (Ctrl-C also quits and stops the backend).
  Microphone: macOS asks once "Terminal would like to access the microphone" (Allow). Turn it off again
              afterwards: System Settings > Privacy & Security > Microphone (voice/LIVE_EVAL.md Step 6).

EOF

set +e
JARVIS_VOICE_ALLOW_MICROPHONE=1 JARVIS_VOICE_BACKEND_URL="http://127.0.0.1:$PORT" "${DAEMON_CMD[@]}"
DRC=$?
set -e
echo "The voice daemon ended (exit $DRC)."
exit "$DRC"
