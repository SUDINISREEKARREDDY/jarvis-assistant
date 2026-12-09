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

## 4. Running the daemon on files
_(M1/M3)_

## 5. Endpoints
_(M2/M3)_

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
