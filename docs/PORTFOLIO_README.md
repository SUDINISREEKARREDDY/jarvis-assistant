# JARVIS: a local, privacy-first assistant for macOS

*A portfolio overview, written 2026-12-10 (Run 6, branch `run6`). The project README is [`../README.md`](../README.md);
this page does not replace it. Every claim below is either tested (with the test named) or marked as untested.*

## What it is

JARVIS is a personal AI assistant that runs entirely on one Mac (built and tested on a MacBook Air M5 with 16 GB RAM):

- **Chat** in a web interface served from `127.0.0.1:8001`, with replies streamed word by word and a Stop button.
- **Opt-in memory:** a conversation is kept only if you say yes at the end; secrets are redacted before anything is
  stored; separate, explicit memories you manage yourself.
- **Voice** (a separate, optional process): "Hey JARVIS" or push-to-talk, local speech-to-text, streamed spoken
  replies, barge-in and Stop. It has run on audio files only; see [Limitations](#honest-limitations).
- **A small agent** with risk tiers: time and date, status, opening one of four allowlisted apps, and searching and
  reading text files in one approved folder. No shell, no AppleScript, nothing above Tier 2.

The language model is `qwen3:4b` through [Ollama](https://ollama.com), with `llama3.2:3b` as the fallback.

## Why local and privacy-first

- **Prompts never leave the Mac.** The backend listens on loopback only, talks only to an Ollama on loopback, ignores
  HTTP proxy settings, and refuses port 8000 and remote Ollama URLs at start-up.
- **Forgetting is the default.** Unsaved conversations live in RAM and disappear on No, silence, timeout, restart or
  shutdown. Audio is never written to disk.
- **No telemetry, no accounts, no paid APIs.** Logs contain request IDs, status codes, timings and counts, never
  message text, transcripts or audio.

## Features (what is tested)

| Feature | Tested by |
|---|---|
| Chat with fallback model and safe errors | `tests/test_chat.py`, `tests/test_errors.py`, `tests/test_network_failures.py` |
| Streaming chat (SSE) with cancel; reasoning never streamed (Run 6) | `tests/test_chat_stream.py`, `tests/test_turn_cancel.py`, `tests/test_reasoning_stream.py` |
| Opt-in saving, secret redaction, conversations and memories API | `tests/test_session_consent.py`, `tests/test_secret_scanner.py`, `tests/test_conversations_api.py`, `tests/test_memories_api.py` |
| SQLite storage, backups, crash-safe restore | `tests/test_storage_*.py`, `tests/test_backup_restore.py`, `tests/test_restore_crash_safety.py` |
| Web security (loopback, host allowlist, origin checks, CSP) | `tests/test_security.py`, `tests/test_frontend_static.py` |
| Web interface (jsdom) | `frontend/src/__tests__/` |
| Voice pipeline on audio files with the real wake, VAD, STT and TTS models | `voice/tests/` (`-m models`) |
| Live voice loop with **fake** microphone and speaker through the real backend (Run 6) | `voice/tests/test_live_loop.py`, `test_speaker_sink.py`, `test_mic_source.py` |
| Agent routing, tiers, approved folders, audit log | `tests/test_agent*.py`, `tests/test_voice_agent.py` |

### Test counts (2026-12-10, Run 6, MEASURED)

| Suite | Command | Result |
|---|---|---|
| Backend, offline | `.venv/bin/python -m pytest -m "not integration"` | 1544 passed, 15 deselected |
| Voice (incl. real-model tests on files) | `voice-env/bin/python -m pytest -p no:cacheprovider voice/tests` | 345 passed |
| Web interface | `cd frontend && npx vitest run` | 71 passed |

The 15 deselected backend tests are live integration tests that need Ollama. Their Run 6 result is in the run
report, not here.

## Honest limitations

- **No real microphone or speaker has ever been used.** The live voice loop is wired and tested with fake devices
  only. Real-room wake accuracy, false wakes per hour, real latency and echo behaviour are unmeasured until the
  owner's guided session ([`../voice/LIVE_EVAL.md`](../voice/LIVE_EVAL.md)).
- **Voice accuracy numbers come from synthetic audio** (text-to-speech clips), not human speakers.
- **The wake-word model is non-commercial** (CC BY-NC-SA 4.0) and sound-alike names can trigger it (34 of 112
  near-miss clips in the Phase 0 test). A wake only opens a listening window; it cannot confirm anything.
- **Slow first word:** `qwen3:4b` writes its reasoning even with `think: false`. JARVIS now holds that back, so the
  first spoken or shown word arrives only after the reasoning ends. MEASURED on 5 prompts: median 14.5 s to the first
  answer word (before the fix, the first *visible* text came in about 0.3 s, but it was reasoning, in 5 of 5).
- A reply cut by the token limit before `</think>` can still contain reasoning (seen in 1 of 10 probe prompts).
- The web interface is tested in jsdom and over HTTP, not in a real browser or with a screen reader.
- Single user, single Mac, one instance per database. Other processes of the same macOS user can read its files.
- Unsaved chats are lost on a crash, by design. `fsync` on macOS does not flush the drive cache.

## Security model

In short (diagrams in [`ARCHITECTURE.md`](ARCHITECTURE.md) §4):

1. **Network:** loopback only, for JARVIS and for Ollama; no outbound calls; no CORS.
2. **Browser:** host-header allowlist against DNS rebinding; cross-site writes refused (`Origin`, `Sec-Fetch-Site`);
   strict Content-Security-Policy; replies rendered as plain text.
3. **Voice daemon:** a per-boot random token in an owner-only file; without it, `/voice/*` daemon routes do nothing.
4. **Agent:** Tiers 0–2 only; approved folders only (none by default); a document read "taints" the request, so later
   Tier 2 steps need a Yes and Tier 3+ is refused; an append-only audit log with argument digests, no text.
5. **Devices:** the microphone and speaker need an environment flag, a separately installed pinned library, and a
   typed `YES`; the library is imported lazily in exactly one place and tests block it.
6. **Data:** owner-only file modes, no symlinks followed, parameterised SQL, redaction before storage, secure delete.

## Quick start

Requirements: macOS on Apple Silicon, Python 3.11, Ollama with `qwen3:4b` and `llama3.2:3b`, Node.js (only to build
the web interface).

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.lock
cd frontend && npm ci --ignore-scripts && npm run build && cd ..
./run.sh                      # then open http://127.0.0.1:8001/app/
                              # demo without a model: http://127.0.0.1:8001/app/?mock=1
```

Voice (optional, separate environment and models): see [`VOICE.md`](VOICE.md).

## Licences of models and notable dependencies

| Component | Licence | Note |
|---|---|---|
| openWakeWord pretrained models ("hey jarvis") | CC BY-NC-SA 4.0 | **non-commercial**; private use accepted (decision D2) |
| Parakeet TDT 0.6B v2 (NVIDIA; MLX conversion by mlx-community) | CC-BY-4.0 | **attribution required** |
| Kokoro-82M (hexgrad; ONNX by thewh1teagle) | Apache-2.0 | |
| Silero VAD | MIT | |
| Whisper small.en (OpenAI; ggml by ggerganov) | MIT | fallback STT |
| qwen3:4b, llama3.2:3b | their own model licences | downloaded by you through Ollama, not distributed here |

Models are never committed; hashes and sources are in [`../voice/models.md`](../voice/models.md). The repository
itself has **no licence file yet**: choosing one is the owner's decision
([`PUBLIC_RELEASE_CHECKLIST.md`](PUBLIC_RELEASE_CHECKLIST.md)).

## What I learned and the decisions behind it

Each point names the evidence; nothing here is claimed beyond what was tested or measured.

- **Measure the model, not its documentation.** `think: false` did not stop `qwen3:4b` from writing reasoning
  (10 of 10 probe prompts, Ollama 0.34.2). The fix holds streamed text back until the closing tag, and was chosen
  over `think: true` because that variant was slower (median 12.2 s to first content) and once returned no content
  (1 of 10). Evidence: the probe file and `tests/test_reasoning_stream.py` (45 tests, plus 9 mutants all caught).
- **Make "no" the default and test it.** The save flow, the voice "yes" allowlist and the shutdown path all decide No
  unless you clearly say yes; tests check that nothing reaches the database otherwise.
- **Inject the device.** The microphone and speaker take an injected opener, so the whole live loop (push-to-talk,
  streamed reply, playback, barge-in, three forms of Stop, SIGINT) runs in tests with fakes, while a static test proves
  the audio library is imported in only one place. Mutation checks: 13 of 13 safety mutants caught.
- **Keep the surface small.** No tool above Tier 2, no shell, no AppleScript; one approved folder; the web page cannot
  call tools. Fewer features, but each one has a test for its refusal path.
- **Write down what was not done.** Every run report lists what is untested; the live microphone session is a guided
  script for the owner rather than something claimed.
