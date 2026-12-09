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
_(M1–M3)_

## 4. Running the daemon on files
_(M1/M3)_

## 5. Endpoints
_(M2/M3)_

## 6. Security properties
_(M1–M5)_

## 7. Licences
_(M1: see `voice/models.md`)_

## 8. Live evaluation (later, needs Product Owner approval)
_(M6: `voice/LIVE_EVAL.md`)_
