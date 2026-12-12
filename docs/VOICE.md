# JARVIS voice

Status: **Run 10 (branch `run10`)**; voice reply model and one-command start: §10 and §3.5. The automated tests run on audio
files and fake devices. The Product Owner ran two live sessions on 2026-12-12 (§8): spoken replies, the Stop keys, barge-in
with Return, opening Safari and saving by voice worked; nothing was measured.

Specification: `deliverables/JARVIS_VOICE_PLAN.md` (the approved plan, outside the repo). Measurements:
`deliverables/VOICE_BENCHMARKS.md`. All accuracy numbers so far come from **synthetic audio**; the
live sessions produced no numbers.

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
| Live-session microphone library (pinned, NOT installed by default) | `voice/requirements-voice-live.txt`, installed only by `voice/live_setup.sh` | yes |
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
| `daemon.py` | the conversation loop: 80 ms frames → wake → VAD/endpoint → STT → rule commands, else `POST /voice/agent` (Run 5), else `POST /chat/stream` → sentence-by-sentence TTS; barge-in; hard Stop; spoken save confirmation; status pushes and the command long-poll |
| `demo_file_conversation.py` | developer demo (not imported by the daemon): one real conversation on files with the real models, the real backend in-process (temporary database, deleted) and the real Ollama |

Turn flow: wake ("Hey JARVIS", 0.5) → chime → listening (6 s) → speech → 700 ms of silence ends it → Parakeet →
filter (blank/filler/low confidence → "Sorry, I didn't catch that.") → control words by rules → `POST /voice/agent`
(Run 5: a tool result is spoken and opens no conversation; an agent error or "chat" falls through) → otherwise
`POST /sessions` (first utterance only) and `POST /chat/stream` → each finished sentence is made speakable and
synthesised while the model is still writing → follow-up window (8 s, no wake word needed) → standby.

Rules: wake never acts by itself; Stop (UI, voice "stop listening", or later a hotkey) closes the input, flushes the
output and cancels the turn, and only the UI or hotkey resumes; barge-in ("Hey JARVIS" while speaking, or the UI
"Stop speaking") stops playback at once and calls `POST /sessions/{id}/cancel`, so the interrupted reply is not
kept; "goodbye JARVIS"/"end conversation"/"save this conversation" ends the session and asks the backend's save
question; only "yes", "yes, save it", "save it" or "save the conversation", as the whole answer, within 10 s, with
STT confidence ≥ 0.5, saves; silence, timeout, "no", anything else, a barge-in or Stop is No. "Remember …" is
refused without the LLM. Errors are spoken generically ("I'm busy…", "I can't get an answer from the language
model…") and never read raw error text. For the 3 s after an error the three control commands are still heard
(Run 9): "stop listening", "stop" and "goodbye"; anything else said then is ignored. A command begun inside the 3 s may be
finished (at most 3 s more). In speakers mode the spoken notice itself can mix with the command; the key and the web page
always work.

Threads: Parakeet (MLX) runs on its own worker thread, because MLX streams are per thread (found in M3 when the
daemon moved STT off the event loop).

### 3.3 Agent (M4–M5, `backend/agent/`)
Intent routing (control words first, then fixed tool intents, then chat; LLM routing off by default), the tool
registry, the audit log, confirmations and the Tier 0–2 tools are documented in `docs/TOOLS.md`. Run 5 exposes it
only to the daemon, through the token-protected `POST /voice/agent` (§5). Replies: `control` (obeyed by the daemon),
`tool` (its `speech` is spoken; never raw error text), `confirm` (reserved: the daemon answers "I can't do that by
voice yet." and does nothing) or `chat` (the ordinary streamed turn). Tool turns create no session.

### 3.4 Live-evaluation harness (M6, `voice/live_eval.py`)
The Phase 1b measurement tool (wake detection over 9 conditions, false wakes per hour, word error rate). Prepared and
tested on arrays and fakes; no result with a microphone has been reported. See §8.

## 3.5 Quickstart (Run 5): approved folder, agent config, backend
- Approved folder: `~/JARVIS-Files` (0700, outside Desktop/Documents/Downloads, so no macOS prompt), with `hello.txt`.
- Agent config (outside the repo): `~/Desktop/JARVIS-Development/jarvis-config/agent.json` (folder 0700, file 0600):
  `{"approved_roots": ["/Users/<you>/JARVIS-Files"], "apps": ["Safari", "Notes", "Calendar", "Visual Studio Code"]}`.
  Since Run 10, Spotify, Google Chrome and Claude can be added to `apps`, and any other app to `custom_apps` (`TOOLS.md` §6.1).
- Check it (read-only, prints result codes only):
  `.venv/bin/python -m backend.agent.selfcheck --config ~/Desktop/JARVIS-Development/jarvis-config/agent.json`
- Start the backend with voice and the agent:
  `JARVIS_VOICE_ENABLED=true JARVIS_AGENT_CONFIG_FILE=$HOME/Desktop/JARVIS-Development/jarvis-config/agent.json ./run.sh`
- **One command (Run 7):** `voice/run_stack.sh --dry-run` checks everything and starts nothing;
  `JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_stack.sh [--echo headphones|speakers] [--model NAME]` starts the backend
  above on `127.0.0.1:8001` with voice, the agent and the voice model (§10), waits for `/health`, runs the live daemon
  in the foreground and, when it ends, stops only the backend it started (by its process number, `kill -INT`). It
  refuses if port 8001 or 8000 is in use and never stops anything it did not start. Only in the guided live session.
- Start the live daemon (Run 6): `JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_voice.sh --live [--echo headphones|speakers]
  [--activation push_to_talk|wake_word|both]`. **Only in the guided live session** (`voice/LIVE_EVAL.md`, Step 5): it
  refuses unless the pinned library from `voice/live_setup.sh` is installed, the models are present and the backend's
  voice token is readable, then asks for `YES`. Never run by the engineer.

## 4. Running the daemon on files
- Unit and end-to-end tests (no models): `voice-env/bin/python -m pytest -p no:cacheprovider -m "not models" voice/tests`
  — `test_daemon.py` (fake engines, scripted backend) and `test_daemon_backend.py` (the real backend in-process with a
  fake streaming Ollama; needs `voice/requirements-voice-test.txt` in voice-env).
- Real models on files: `voice-env/bin/python -m pytest -p no:cacheprovider -m models voice/tests`
  (`test_file_conversation_pipeline_with_fake_ollama`: real wake/VAD/Parakeet/Kokoro, fake LLM).
- Real LLM on files: `voice-env/bin/python -m voice.demo_file_conversation --idle-gate [--out results.json]
  [--model NAME]` — needs a running, idle Ollama with the model (default qwen3:4b); otherwise it exits 3 with
  "SKIPPED".

## 5. Endpoints
Session streaming (M2, exceptions E1 + E3; full reference in `docs/P1_API.md` §3): `POST /chat/stream` (SSE `start`,
`delta`…, then `done` | `error` | `cancelled`; sessions only; the transcript is updated only on `done`) and
`POST /sessions/{id}/cancel` (the in-flight streamed turn is dropped; idempotent).

Voice status and control (M3, exception E2, `backend/api/voice.py`; off unless `JARVIS_VOICE_ENABLED=true`):
| Route | Caller | Protection | Body / reply |
|---|---|---|---|
| `POST /voice/status` | daemon | per-boot token in `X-JARVIS-Voice-Token`; origin guard; ≤ 1 KB | fixed schema: `state`, `mic_open`, `speaking`, `echo_mode`, `wake_engine`, `wake_threshold`, `stt_engine`, `tts_engine`, `tts_voice`, `error` (code), `awaiting`, `tool_name`, `tool_tier`, `seq` — unknown fields are 422 |
| `POST /voice/commands` | daemon | token; origin guard | `{"wait_s": 0–10}` → `{"commands": [...]}` (long-poll) |
| `POST /voice/agent` (Run 5) | daemon | token; origin guard; ≤ 4 KB | `{"text": 1–1000 chars}` only (no ids, extra fields 422) → `{"kind": "control", "name"}` / `{"kind": "tool", "speech", "code"}` / `{"kind": "confirm", "prompt"}` / `{"kind": "chat"}`; 503 `agent_unavailable` if the agent config is invalid. Logged: kind and code only; the audit log keeps digests, never the text |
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

### 6.2 Streaming and cancel (M2)
- `POST /chat/stream` keeps every guarantee of `POST /chat`: the same limits, origin guard, request-size limit,
  request id, error shapes, turn lock and redaction. The transcript changes only when a turn completes (`done`); a
  failed or cancelled turn leaves it untouched. Session ids are never logged.
- Fallback and the single overflow retry happen only before the first delta, so the text a client has seen is never
  replaced. `<think>` blocks are filtered from the live stream.
- `POST /sessions/{id}/cancel` is idempotent and waits (≤ 10 s) for the turn to end before answering; server shutdown
  ends open streams with an error event instead of hanging.
- The non-streaming `POST /chat` is byte-for-byte unchanged (all earlier tests pass unchanged).

### 6.3 Voice routes and daemon (M3), tested in `tests/test_voice_api.py` and `voice/tests/`
- `/voice/*` is off unless `JARVIS_VOICE_ENABLED=true`. Daemon routes need the per-boot token (constant-time compare;
  401 otherwise). Page routes are read-only or origin-guarded; cross-site POSTs are refused.
- Status has a fixed schema of states, booleans, engine names and codes: no transcript, reply, session id or audio.
  Unknown fields are refused. Stale status is never shown (null when the daemon is offline).
- The token file is written atomically, 0600, never through a symlink, and removed at shutdown; the daemon reads it
  only if it is a regular 0600 file owned by the user, and sends it only to `/voice/*`.
- The daemon's HTTP client ignores proxy variables and redirects; the backend URL must be loopback.
- Saving by voice needs one of the four allowlisted phrases as the whole answer within 10 s at confidence ≥ 0.5;
  everything else, including silence, Stop and barge-in, is No. The UI save dialog still works as before.

### 6.4 Live evaluation (M6)
- `main()` is the only code that creates a `MicSource`; it refuses without `JARVIS_VOICE_ALLOW_MICROPHONE=1` and then
  requires a typed `YES`. The microphone is closed in `finally`.
- Only counts and timings are kept; no audio, no transcript text. The optional result file is new, 0600, no symlink.
- The harness opens no network connection.

### 6.5 Agent route and microphone source (Run 5)
- `/voice/agent` runs nothing without the token (tested: no audit line); the transcript is never logged or audited
  (tested with a marker word); tool turns create no session or conversation; `open` is never executed in tests.
- `MicSource` takes an injected stream opener (tests use a fake); the real opener imports the library lazily, only
  after the permission check; the queue is bounded; `close()` stops the stream, wakes a blocked reader and clears every
  buffer (tested; with the fake opener the reader wakes in well under 1 ms).
- The default voice-env must contain no microphone library (static test). After `voice/live_setup.sh`, only the pinned
  `sounddevice` is allowed, and tests still block importing it.
  The rules are in `voice/tests/env_rules.py` and are tested on fake folders for both states (Run 9).

### 6.6 Live loop and speaker (Run 6, `voice/live.py`, `SpeakerSink`)
- `SpeakerSink` mirrors `MicSource`: injected output opener; the same single lazy library loader
  (`_LazyAudioLibrary`, still exactly one `import_module` in `voice/`); refuses without the live permission flag; a
  bounded in-RAM queue (30 s; `play` waits for room, a stalled device drops new audio after a timeout); `flush()`
  drops queued audio at once (barge-in, Stop); `close()` makes the output silent at once and aborts/closes the stream
  (tested with a fake device: well under 200 ms, no sound after close). Nothing is written to disk.
- `voice/run_voice.sh --live` → `voice.daemon.main` → `voice.live.preflight` (permission flag, the live-setup marker and
  the pinned library version read from its metadata without importing it, models, voice token) → typed `YES` →
  `LiveSession`. It starts muted.
- Activation: push-to-talk by default (Return opens one listening window, exactly like a wake; muted stays muted);
  the wake word only with `--activation wake_word|both`. Stop in every form: key `s`, the page's Stop (command
  long-poll), the spoken "stop listening"; resume only by key `r` or the page.
- Replies wait for the speaker to play out before the follow-up or save window opens. Half duplex (`--echo speakers`):
  no capture while speaking, a raised wake threshold, and input frames dropped for `guard_after_sentence_s` after
  speaking.
- Shutdown (key `q`, end of input, SIGINT/SIGTERM): Stop, then the open voice session is ended and decided **No**,
  then the speaker and the microphone are closed. The whole loop is tested with fake devices through the real backend
  (`voice/tests/test_live_loop.py`); the Product Owner ran it once with real devices (§8).

## 7. Licences
See `voice/models.md` (manifest with SHA-256, sources, attribution). Key points: the openWakeWord pretrained model is
CC BY-NC-SA 4.0 (non-commercial, accepted for private use, D2); Parakeet weights are CC-BY-4.0 (attribution);
Kokoro Apache-2.0; Silero MIT; Whisper MIT; Piper is not used (D3).

## 8. Live evaluation (Product Owner session)
Guided script: `voice/LIVE_EVAL.md` (install with `voice/live_setup.sh`, permission on, the 1b protocol with
headphones or speakers and a push-to-talk fallback, results, permission off and verification, optional removal).
The engineer installed no microphone library and opened no device; the Product Owner did both.

**OWNER-REPORTED, 2026-12-12, about 16:10–17:00 IST:** owner-run live session, push-to-talk, headphones, spoken replies
worked, owner judged it good; no per-item results or timing recorded. It used `voice/run_stack.sh --echo headphones` in
Terminal.app on the MacBook Air, the default input and output devices and `qwen3:4b-instruct-2507-q4_K_M`.

**OWNER-REPORTED, evening of 2026-12-12:** the owner went through seven steps and reported "all 7 worked":
1. the time and sums asked by voice; 2. stop speaking with the `x` key; 3. barge-in by pressing Return while JARVIS speaks;
4. stop listening by key and by voice; 5. "open Safari"; 6. "goodbye JARVIS", answered with "yes, save it", and the saved
confirmation; 7. quit with `q`. No timings were recorded.

**Found in that session, fixed in Run 10:** "open Spotify" was answered with "I can't open apps", and "you just opened Safari" with "I
have no permission to open apps". The language model had made up both answers, because no rule matched and its prompt did not mention
the tools. Now the code refuses an app that is not allowed and names the allowed ones, and in voice mode the model is told what the
tools can do and just did (`TOOLS.md` §6.1). The fix is tested with fake devices, and the new prompt once with the real model on typed
text; it has not been tried live.

**Still untested live:** the wake word, false wakes, speakers mode, interrupting by voice and the Stop button in the web page. These
are tested with fake devices and synthetic audio only.

## 9. Known limitations
- All accuracy and latency numbers come from synthetic audio on files; real-room accuracy, real-microphone latency and
  echo behaviour are unmeasured.
- Sound-alike names ("Charvi", "Jervis" …) can wake the pretrained model (34/112 near-miss clips fired in Phase 0); a
  wake only opens a listening window, and the long-term fix is a custom model with speaker verification (Phase 6).
- On speakers (no headphones) barge-in by voice is limited; half-duplex raises the wake threshold while speaking.
- Sentence-by-sentence speaking works only for models listed in `JARVIS_STREAM_PASSTHROUGH_MODELS` (§11). For every other
  model the hold-back (E6) sends nothing before the reasoning or the reply ends.
- The live loop has been used with a real microphone and speaker in two owner-run sessions (§8). What they did not cover is
  listed there as untested.
- Tools by voice: open an allowlisted app, search/read in approved folders (`~/JARVIS-Files`), time, status and help.
  Anything needing a confirmation is refused by voice for now.

## 10. Reply model for voice (Run 7, 2026-12-10)
Measured in Run 7 (`deliverables/RUN7_MODEL_BENCH.md`, 12 prompts × 3 warm runs per model, through the real backend):

| model, voice mode | first answer word, median / p90 (MEASURED) | expected end of speech → first spoken word (DERIVED) | reasoning in the reply |
|---|---|---|---|
| **`qwen3:4b-instruct-2507-q4_K_M`** (recommended) | 1.19 s / 2.18 s | ≈ 2.4 s / 3.4 s | 0 of 36 |
| `llama3.2:3b` | 0.60 s / 2.19 s | ≈ 1.8 s / 3.4 s | 0 of 36 (once invented a weather forecast) |
| `qwen3:4b` (the backend default) | 11.37 s / 50.25 s | ≈ 12.6 s / 51.5 s | 8 of 36 |

"Expected" adds the Phase 0 file measurements (0.70 s endpoint silence, 0.108 s STT, 0.383 s first TTS audio, about
0.05 s audio start); it is not a real-microphone figure.

**How to choose the model.** The backend defaults in `backend/config.py` are unchanged (`qwen3:4b`, fallback
`llama3.2:3b`). Choose by environment variable when starting the backend:

```bash
JARVIS_PRIMARY_MODEL=qwen3:4b-instruct-2507-q4_K_M \
JARVIS_FALLBACK_MODEL=qwen3:4b \
JARVIS_VOICE_ENABLED=true JARVIS_AGENT_CONFIG_FILE=$HOME/Desktop/JARVIS-Development/jarvis-config/agent.json ./run.sh
```

- `JARVIS_PRIMARY_MODEL`: the model for every reply (web page and voice). Install it first:
  `ollama pull qwen3:4b-instruct-2507-q4_K_M` (2.5 GB).
- `JARVIS_FALLBACK_MODEL`: used only if the primary fails before any text. Optional: `qwen3:4b` (slow but present),
  or empty (`JARVIS_FALLBACK_MODEL=`) for no fallback. It must differ from the primary. If it is unset, the default
  `llama3.2:3b` is used.
- `voice/run_stack.sh` uses `qwen3:4b-instruct-2507-q4_K_M` by default (`--model NAME` for another one) and no
  fallback unless `JARVIS_FALLBACK_MODEL` is set.

**Voice mode.** The voice daemon creates its sessions with `{"mode": "voice"}` (`docs/P1_SESSION_API.md` §3.1). The
backend then adds one style line to the system prompt for that session only: "Your reply will be spoken aloud … one to
three short, plain sentences … no markdown …". Nothing else changes; the line is never saved or shown. In the
benchmark it cut reply length (median 104 → 84.5 characters), the first-word time (1.64 → 1.19 s) and markdown
(2 → 0) for the recommended model.

**Sentence streaming:** see §11 (Run 8, E7). Without it, the Run 6 fix (E6) holds back all streamed text until
`</think>` or the end of the reply, so a model that never reasons is released in one burst. Ollama's model
capabilities cannot tell the two kinds apart (it lists `thinking` for the instruct model too).

## 11. Sentence streaming for models that do not reason (Run 8, exception E7, 2026-12-11)

**What it does.** A model listed in `JARVIS_STREAM_PASSTHROUGH_MODELS` has its reply passed to the web page and the
voice daemon as it is written, so the daemon starts speaking the first sentence while the rest is still being
generated. Every model that is not listed keeps the Run 6 hold-back (nothing before `</think>` is ever sent). The
list is **empty by default**: nothing changes unless you set it.

**How to enable.**

```bash
JARVIS_PRIMARY_MODEL=qwen3:4b-instruct-2507-q4_K_M \
JARVIS_STREAM_PASSTHROUGH_MODELS=qwen3:4b-instruct-2507-q4_K_M \
JARVIS_VOICE_ENABLED=true JARVIS_AGENT_CONFIG_FILE=$HOME/Desktop/JARVIS-Development/jarvis-config/agent.json ./run.sh
```

- Comma-separated model names (`a,b`), spaces around names are ignored. An invalid name, an empty entry (`a,,b` or a
  trailing comma), a name listed twice or more than 16 names stop the backend with a message.
- `name` and `name:latest` are the same model; otherwise matching is exact (no prefixes).
- `voice/run_stack.sh` sets it for you ONLY when the chosen model is `qwen3:4b-instruct-2507-q4_K_M` or
  `llama3.2:3b` (measured not to reason in Run 7 and Run 8), never for `qwen3:4b`. If you set the variable yourself,
  even to empty (`JARVIS_STREAM_PASSTHROUGH_MODELS=`), your value is used. `--dry-run` prints the choice.

**Which models.** Only models you have measured not to write reasoning: today `qwen3:4b-instruct-2507-q4_K_M`
(0 of 72 Run 7 turns and 0 of 36 Run 8 turns with reasoning) and `llama3.2:3b` (0 of 72 in Run 7). **Never list
`qwen3:4b`**: it writes its reasoning without an opening tag (11 of 12 Run 8 turns).

**The risk.** If you list a model that does write reasoning, that reasoning is shown and spoken while it streams,
because nothing in the text says it is reasoning until `</think>` arrives. What is still protected: a literal
`<think>…</think>` block is removed, a partial tag at the end of a chunk is held, the `</think>` tag itself is never
shown, and the final reply (`done`) and the saved transcript are always `strip_reasoning` of the whole text.

**One token after the full stop.** The daemon's sentence splitter must not cut "Dr." or "3.5", so a sentence is
complete for it when the next token arrives (about 45 ms at the measured 22 tokens/s, DERIVED). A one-sentence
reply is spoken at the end of the reply.

**MEASURED (Run 8, 2026-12-11, real backend in-process, real Ollama 0.34.2, voice mode;
`deliverables/RUN8_PASSTHROUGH_BENCH.md`):**

| model, voice mode | pass-through | first answer word median / p90 | first complete sentence median / p90 | whole reply median | reasoning streamed |
|---|---|---|---|---|---|
| `qwen3:4b-instruct-2507-q4_K_M` (18 turns) | off | 1.37 s / 1.96 s | 1.37 s / 1.96 s | 1.37 s | 0 |
| `qwen3:4b-instruct-2507-q4_K_M` (18 turns) | **on** | **0.23 s / 0.23 s** | **0.77 s / 1.40 s** | 1.54 s | 0 |
| `qwen3:4b` (12 turns) | off | 14.46 s / 49.25 s | 15.51 s / 49.71 s | 16.74 s | 0 |

Real-model file demo (`voice/run_voice.sh --demo --model qwen3:4b-instruct-2507-q4_K_M [--passthrough]
--extra-question "Explain in three short sentences how a rainbow forms."`), end of speech → first audio, MEASURED,
one run each: a three-sentence reply **3.12 s off → 2.58 s on**; a one-sentence reply (cold model) 2.67 s off,
2.69 s on (a one-sentence reply is complete only at its end, so it gains nothing). Expected end of speech → first
spoken word with pass-through ON: ≈ 2.0 s median / 2.6 s p90 (DERIVED: Phase 0 file costs 1.24 s + the measured
first sentence). Not a real-room figure.

The demo's daemon reaches the in-process backend through a streaming transport (Run 8); httpx's `ASGITransport`
delivers a response only at its end, which hid any streaming in the Run 6/7 demos. `voice/run_stack.sh` uses a
real socket, which streams.

## 12. Set-up from nothing

These steps are put together from the pinned files in this repository. They have been used piece by piece on the one Mac
JARVIS was built on, **not yet from start to end on another Mac**. Nothing here runs by itself.

1. **The backend first:** follow the quick start in the [README](../README.md).
2. **Choose two folders** outside the repository, and set these in every terminal you use for voice. (Without them JARVIS
   looks in `~/Desktop/JARVIS-Development/`.)
   ```bash
   export JARVIS_VOICE_ENV="$HOME/jarvis-voice/env"
   export JARVIS_VOICE_MODELS_DIR="$HOME/jarvis-voice/models"
   export JARVIS_AGENT_CONFIG_FILE="$HOME/jarvis-voice/config/agent.json"
   ```
3. **The voice environment** (hash-checked packages, no microphone library yet):
   ```bash
   python3.11 -m venv "$JARVIS_VOICE_ENV"
   "$JARVIS_VOICE_ENV/bin/python" -m pip install --only-binary=:all: --require-hashes -r voice/requirements-voice.txt
   "$JARVIS_VOICE_ENV/bin/python" -m pip install --only-binary=:all: --require-hashes -r voice/requirements-voice-test.txt
   ```
4. **The speech models** (about 3.1 GB): download the files listed in [`../voice/models.md`](../voice/models.md) from the
   sources named there into `$JARVIS_VOICE_MODELS_DIR`, keeping the sub-folders (`oww/`, `vad/`, `kokoro/`, `whispercpp/`,
   `parakeet-tdt-0.6b-v2/`). Read the licences there: the wake-word model is non-commercial. Then check size and SHA-256:
   `voice/run_voice.sh --check`.
5. **One approved folder and the agent settings:**
   ```bash
   mkdir -m 700 -p "$HOME/JARVIS-Files" && echo "hello from JARVIS" > "$HOME/JARVIS-Files/hello.txt"
   mkdir -m 700 -p "$(dirname "$JARVIS_AGENT_CONFIG_FILE")"
   printf '{"approved_roots": ["%s/JARVIS-Files"]}\n' "$HOME" > "$JARVIS_AGENT_CONFIG_FILE"
   chmod 600 "$JARVIS_AGENT_CONFIG_FILE"
   .venv/bin/python -m backend.agent.selfcheck --config "$JARVIS_AGENT_CONFIG_FILE"
   ```
6. **Run the voice tests** (no microphone, no models):
   `"$JARVIS_VOICE_ENV/bin/python" -m pytest -p no:cacheprovider -m "not models" voice/tests`. The real-model tests and the file
   demo (`voice/run_voice.sh --demo`) also need the project's synthetic audio clips, which are not in the repository.
7. **The microphone library**, then the live session: `JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/live_setup.sh` (asks for `YES`),
   then `voice/run_stack.sh --dry-run`, and follow [`../voice/LIVE_EVAL.md`](../voice/LIVE_EVAL.md).
