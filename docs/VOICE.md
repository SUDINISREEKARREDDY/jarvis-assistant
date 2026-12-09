# JARVIS voice

Status: **in progress (Run 4, branch `voice`)**. This document grows milestone by milestone and is completed in M6.

Specification: `deliverables/JARVIS_VOICE_PLAN.md` (the approved plan, outside the repo). Measurements:
`deliverables/VOICE_BENCHMARKS.md`. All accuracy numbers so far come from **synthetic audio**; no microphone has
ever been opened by JARVIS.

## 1. What it is
- A separate local **voice daemon** (`voice/`, its own virtual environment outside the repo) that listens for
  "Hey JARVIS", turns speech into text, sends it to the JARVIS backend as an ordinary local client of the session
  API, and speaks the answer.
- The backend stays the only place that stores anything. Voice conversations are ordinary in-memory sessions:
  nothing is saved without an explicit Yes, the default is No.
- No audio is ever stored, and no audio leaves the Mac.

## 2. Where things live
| What | Where | In git? |
|---|---|---|
| Daemon source and tests | `voice/` | yes |
| Pinned dependencies (with SHA-256) | `voice/requirements-voice.txt` | yes |
| Virtual environment | `~/Desktop/JARVIS-Development/voice-env/` (Python 3.11) | **no** |
| Models | `~/Desktop/JARVIS-Development/voice-models/` (or `JARVIS_VOICE_MODELS_DIR`) | **no** (never committed) |

## 3. Architecture
### 3.1 Voice engine (M1, `voice/`)
| Module | Role |
|---|---|
| `config.py` | validated settings from `JARVIS_VOICE_*` variables (backend URL must be loopback `http://host:port`; microphone off unless `JARVIS_VOICE_ALLOW_MICROPHONE=1`) |
| `audio_io.py` | sources (`FileSource`, `ArraySource`, `MicSource` — lazy library import, refuses without permission, never used in Run 4) and sinks (`NullSink`, `MemorySink`); no file sink |
| `ringbuffer.py` | 2 s pre-roll ring buffer (64 KB) and the 30 s utterance buffer (960 KB); both zeroed on clear |
| `wake.py` | openWakeWord `hey_jarvis_v0.1`, threshold 0.5 (0.8 while speaking in half-duplex); a wake only opens a window |
| `vad.py` | Silero VAD v6 through onnxruntime (no torch) + an endpointer (700 ms of silence ends an utterance) |
| `stt.py` | Parakeet TDT 0.6B v2 (parakeet-mlx), fallback whisper.cpp `small.en`; blank/filler filter; confidence |
| `tts.py` | Kokoro-82M int8 (`af_heart`), fallback macOS `say`; our own sentence splitter (batch and streaming); speech text never contains the wake name |
| `state.py` | the §4.3 state machine as pure logic with an injectable clock |
| `commands.py` | rule-based control phrases (stop listening, stop, end conversation, "remember…" refused); no voice "resume" |
| `check_models.py`, `models.md` | model manifest (size + SHA-256) and checker |

### 3.2 Voice conversation (M3)
| Module | Role |
|---|---|
| `backend_client.py` | the daemon's only network client: the backend on a loopback port, `trust_env=False`, no redirects; the per-boot token goes only to `/voice/*`; error bodies are reduced to a validated code |
| `daemon.py` | the conversation loop: 80 ms frames → wake → VAD/endpoint → STT → rule commands or `POST /chat/stream` → sentence-by-sentence TTS; barge-in; hard Stop; spoken save confirmation; status pushes and the command long-poll |
| `demo_file_conversation.py` | developer demo (not imported by the daemon): one real conversation on files with the real models, the real backend in-process (temporary database, deleted) and the real Ollama |

Turn flow: wake ("Hey JARVIS", 0.5) → chime → listening (6 s) → speech → 700 ms of silence ends it → Parakeet →
filter (blank/filler/low confidence → "Sorry, I didn't catch that.") → control words by rules → otherwise
`POST /sessions` (first utterance only) and `POST /chat/stream` → each finished sentence is made speakable and
synthesised while the model is still writing → follow-up window (8 s, no wake word needed) → standby.

Rules: wake never acts by itself; Stop (UI, voice "stop listening", or later a hotkey) closes the input, flushes the
output and cancels the turn, and only the UI or hotkey resumes; barge-in ("Hey JARVIS" while speaking, or the UI
"Stop speaking") stops playback at once and calls `POST /sessions/{id}/cancel`, so the interrupted reply is not
kept; "goodbye JARVIS"/"end conversation"/"save this conversation" ends the session and asks the backend's save
question; only "yes", "yes, save it", "save it" or "save the conversation", as the whole answer, within 10 s, with
STT confidence ≥ 0.5, saves; silence, timeout, "no", anything else, a barge-in or Stop is No. "Remember …" is
refused without the LLM. Errors are spoken generically ("I'm busy…", "I can't get an answer from the language
model…") and never read raw error text.

Threads: Parakeet (MLX) runs on its own worker thread, because MLX streams are per thread (found in M3 when the
daemon moved STT off the event loop).

## 4. Running the daemon on files
- Unit and end-to-end tests (no models): `voice-env/bin/python -m pytest -p no:cacheprovider -m "not models" voice/tests`
  — `test_daemon.py` (fake engines, scripted backend) and `test_daemon_backend.py` (the real backend in-process with a
  fake streaming Ollama; needs `voice/requirements-voice-test.txt` in voice-env).
- Real models on files: `voice-env/bin/python -m pytest -p no:cacheprovider -m models voice/tests`
  (`test_file_conversation_pipeline_with_fake_ollama`: real wake/VAD/Parakeet/Kokoro, fake LLM).
- Real LLM on files: `voice-env/bin/python -m voice.demo_file_conversation --idle-gate [--out results.json]` — needs a
  running, idle Ollama with qwen3:4b; otherwise it exits 3 with "SKIPPED".

## 5. Endpoints
Session streaming (M2, exceptions E1 + E3; full reference in `docs/P1_API.md` §3): `POST /chat/stream` (SSE `start`,
`delta`…, then `done` | `error` | `cancelled`; sessions only; the transcript is updated only on `done`) and
`POST /sessions/{id}/cancel` (the in-flight streamed turn is dropped; idempotent).

Voice status and control (M3, exception E2, `backend/api/voice.py`; off unless `JARVIS_VOICE_ENABLED=true`):
| Route | Caller | Protection | Body / reply |
|---|---|---|---|
| `POST /voice/status` | daemon | per-boot token in `X-JARVIS-Voice-Token`; origin guard; ≤ 1 KB | fixed schema: `state`, `mic_open`, `speaking`, `echo_mode`, `wake_engine`, `wake_threshold`, `stt_engine`, `tts_engine`, `tts_voice`, `error` (code), `awaiting`, `tool_name`, `tool_tier`, `seq` — unknown fields are 422 |
| `POST /voice/commands` | daemon | token; origin guard | `{"wait_s": 0–10}` → `{"commands": [...]}` (long-poll) |
| `GET /voice/status` | page | read-only; no text or ids | `{"enabled", "daemon": "online"/"offline"/"disabled", "heartbeat_age_s", "status"}`; `status` is null when offline (stale state is never shown) |
| `GET /voice/events` | page | read-only | the same as SSE, on change, re-checked every 2 s, keep-alive every 15 s |
| `POST /voice/control` | page | origin guard (cross-site refused) | `{"action": "stop_listening" | "resume" | "stop_speaking" | "end_conversation"}`; 409 `voice_offline` / `voice_disabled`; Stop is queued first |

The token is created at startup (`secrets.token_urlsafe(32)`), written atomically with mode 0600 to
`JARVIS_VOICE_TOKEN_FILE` (default `<database folder>/voice.token`, never following a symlink), never logged, and
removed at shutdown. The daemon reads it only if it is a regular 0600 file owned by the user. The daemon is
"offline" after 5 s without a heartbeat (it pushes every 2 s and on every change).

Web interface: a "Voice" section in the status panel (microphone state, state label, echo mode, engines, heartbeat
age; Stop listening / Resume, Stop speaking, End conversation) and an always-visible microphone indicator with
Stop/Resume in the top bar while the daemon is online. Demo states: `/app/?mock=1&voice=<state>` (any of the 11
states, or `offline`).

## 6. Security properties
### 6.1 Voice engine (M1), each enforced by a test in `voice/tests/test_static.py` or `test_units.py`
- No module imports a microphone library at import time; only `MicSource.open()` may, lazily, and only with
  explicit permission. Microphone libraries are not installed in voice-env and are blocked during tests.
- No audio writer in the daemon (wave write mode, soundfile, `.tofile`, binary writes, numpy save are absent). The only
  temporary audio is the `say` fallback's own output file, created in a private 0700 temp folder and deleted at once.
- No listening socket or server; the only HTTP client is the backend client on a validated loopback URL.
- Log calls never format transcript, reply, audio or id values; no f-string log messages.
- No shell execution; `say` runs with a fixed argv and gets the text on stdin.

## 7. Licences
See `voice/models.md` (manifest with SHA-256, sources, attribution). Key points: the openWakeWord pretrained model is
CC BY-NC-SA 4.0 (non-commercial, accepted for private use, D2); Parakeet weights are CC-BY-4.0 (attribution);
Kokoro Apache-2.0; Silero MIT; Whisper MIT; Piper is not used (D3).

## 8. Live evaluation (later, needs Product Owner approval)
_(M6: `voice/LIVE_EVAL.md`)_
