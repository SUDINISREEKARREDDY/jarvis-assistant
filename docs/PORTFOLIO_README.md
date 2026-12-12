# JARVIS: a local, privacy-first assistant for macOS

*A portfolio overview, updated 2026-12-12 (Run 10, branch `run10`). The project README is [`../README.md`](../README.md);
this page does not replace it. Every claim below is tested (with the test named), labelled as reported by the owner, or marked as untested.*

## What it is

JARVIS is a personal AI assistant that runs entirely on one Mac (built and tested on a MacBook Air M5 with 16 GB RAM):

- **Chat** in a web interface served from `127.0.0.1:8001`, with replies streamed word by word and a Stop button.
- **Opt-in memory:** a conversation is kept only if you say yes at the end; secrets are redacted before anything is
  stored; separate, explicit memories you manage yourself on a Memories screen (list, add, edit, delete with a
  confirmation).
- **Voice** (a separate, optional process): "Hey JARVIS" or push-to-talk, local speech-to-text, streamed spoken
  replies, barge-in and Stop. Tested on audio files and fake devices, and used live by the owner in two sessions; see
  [Limitations](#honest-limitations).
- **A small agent** with risk tiers: time, date and time zone, simple arithmetic, unit conversion, status, opening
  allowlisted apps (four by default, four more if you list them), and searching and reading text files in one approved folder. No shell, no AppleScript, nothing
  above Tier 2.

See it in three minutes: [`DEMO_SCRIPT.md`](DEMO_SCRIPT.md). Diagrams: [`ARCHITECTURE.md`](ARCHITECTURE.md).

The language model is `qwen3:4b` through [Ollama](https://ollama.com), with `llama3.2:3b` as the fallback. For
voice, Run 7 measured and recommends `qwen3:4b-instruct-2507-q4_K_M`, chosen with an environment variable
(first answer word 1.19 s median vs 11.37 s; [`VOICE.md`](VOICE.md) §10).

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
| Memories screen: add, edit, delete with confirmation, limits, never automatic (Run 7) | `frontend/src/__tests__/memories.test.jsx` |
| Voice-mode sessions (short, speakable replies; style never saved) (Run 7) | `tests/test_voice_mode.py`, `voice/tests/test_backend_client.py` |
| One-command live stack that stops only what it started (Run 7, with fakes) | `voice/tests/test_run_stack.py` |
| Sentence streaming for models listed as non-reasoning (E7, Run 8); unlisted models keep the hold-back | `tests/test_stream_passthrough.py`, `voice/tests/test_daemon_passthrough.py` |
| Apps that are not allowed are refused by the code with the live list; the model knows what the tools can do and did (Run 10) | `tests/test_app_refusals.py`, `tests/test_voice_capabilities.py` |
| Local tools: arithmetic without `eval`, unit conversion, date and time zone (Run 8) | `tests/test_agent_local_tools.py` |
| Security rules mapped to the tests that check them; static checks (Run 8) | [`SECURITY_EVIDENCE.md`](SECURITY_EVIDENCE.md), `tests/test_security_static.py` |
| Fuzzing and simulated long runs; failures of the speech engines (Run 8) | `soak/`, `tests/test_fuzz_backend.py`, `voice/tests/test_soak.py`, `test_fuzz.py`, `test_daemon_failures.py` |

### Test counts (2026-12-12, Run 10, MEASURED)

| Suite | Command | Result |
|---|---|---|
| Backend, offline | `.venv/bin/python -m pytest -m "not integration"` | 2155 passed, 15 deselected |
| Voice (incl. real-model tests on files) | `voice-env/bin/python -m pytest -p no:cacheprovider voice/tests` | 538 passed |
| Web interface | `cd frontend && npx vitest run` | 87 passed |

The 15 deselected backend tests are live integration tests that need Ollama. Their result is in the run
report, not here.

## Honest limitations

- **Two live sessions, no measurements (OWNER-REPORTED, 2026-12-12).** First: push-to-talk, headphones, spoken replies worked. Then
  a list of seven steps, of which the owner reported "all 7 worked": time and sums by voice, stopping the speech with a key, barge-in
  with Return, stopping the listening by key and by voice, opening Safari, saving after "yes, save it", and quitting
  ([`../voice/LIVE_EVAL.md`](../voice/LIVE_EVAL.md)). Still untested live: the wake word, false wakes, speakers mode, interrupting by
  voice, and the Run 10 fix below. Real-room accuracy and real latency are unmeasured.
- **Voice accuracy numbers come from synthetic audio** (text-to-speech clips), not human speakers. In the Run 8 test
  (SYNTHETIC, 180 command sentences per condition) 0.8% of words were wrong in quiet and 3–6% at 10 dB above steady noise;
  the wake word was found in 95% of clean clips and in 61–85% at 5 dB; about one in five sound-alike phrases also woke it.
- **The wake-word model is non-commercial** (CC BY-NC-SA 4.0) and sound-alike names can trigger it (34 of 112
  near-miss clips in the Phase 0 test). A wake only opens a listening window; it cannot confirm anything.
- **Slow first word with the default model:** `qwen3:4b` writes its reasoning even with `think: false`. JARVIS holds
  that back, so the first word arrives only after the reasoning ends: median 11.4 s, p90 50 s (Run 7, 36 voice-mode
  turns). The fix is to choose a non-reasoning model: `qwen3:4b-instruct-2507-q4_K_M` gives a median of 1.19 s (p90
  2.18 s) through the same backend. The expected end of speech → first spoken word is about 2.4 s; this is DERIVED
  from file measurements, not measured with a microphone.
- **Sentence streaming is opt-in per model (Run 8, E7):** with `JARVIS_STREAM_PASSTHROUGH_MODELS` set to the instruct
  model, the first answer word arrived after 0.23 s and the first complete sentence after 0.77 s (medians, 18 turns,
  MEASURED through the backend). If a model that does write reasoning were listed, its reasoning would be shown while
  it streams; the list is empty by default and `run_stack.sh` only lists two measured models.
- With `qwen3:4b`, a reply cut by the token limit before `</think>` can still contain reasoning (1 of 10 probe
  prompts in Run 6; 11 of 72 benchmark turns in Run 7, mostly how-tos). The recommended voice model never reasons.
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

Voice (optional, separate environment and models): see [`VOICE.md`](VOICE.md). Faster replies:
`ollama pull qwen3:4b-instruct-2507-q4_K_M`, then `JARVIS_PRIMARY_MODEL=qwen3:4b-instruct-2507-q4_K_M ./run.sh`.
The live voice stack starts with one command, `voice/run_stack.sh` (`--dry-run` checks without starting anything).

## Licences of models and notable dependencies

| Component | Licence | Note |
|---|---|---|
| openWakeWord pretrained models ("hey jarvis") | CC BY-NC-SA 4.0 | **non-commercial**; private use accepted (decision D2) |
| Parakeet TDT 0.6B v2 (NVIDIA; MLX conversion by mlx-community) | CC-BY-4.0 | **attribution required** |
| Kokoro-82M (hexgrad; ONNX by thewh1teagle) | Apache-2.0 | its text-to-sound step uses `phonemizer` and eSpeak NG, **GPL-3.0**: installed by you, not distributed here |
| Silero VAD | MIT | |
| Whisper small.en (OpenAI; ggml by ggerganov) | MIT | fallback STT |
| qwen3:4b, llama3.2:3b | their own model licences | downloaded by you through Ollama, not distributed here |

Models are never committed; hashes and sources are in [`../voice/models.md`](../voice/models.md).

## Licence and non-commercial components

JARVIS's own code is under the [MIT licence](../LICENSE). The licence does not cover the models and packages it uses; they are
listed in [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) and are not in this repository. Three things to know:

- **The "Hey JARVIS" wake-word model is non-commercial** (openWakeWord `hey_jarvis_v0.1`, CC BY-NC-SA 4.0). You download it
  yourself. Push-to-talk does not load it. Commercial use needs another model.
- **The Kokoro voice uses GPL-3.0 software** (`phonemizer`, eSpeak NG) that you install yourself. An app that bundles it would
  fall under the GPL.
- Parakeet needs attribution (CC BY 4.0), and Llama 3.2 has its own community licence.

## What I learned and the decisions behind it

Each point names the evidence; nothing here is claimed beyond what was tested or measured.

- **Measure the model, not its documentation.** `think: false` did not stop `qwen3:4b` from writing reasoning
  (10 of 10 probe prompts, Ollama 0.34.2). The fix holds streamed text back until the closing tag, and was chosen
  over `think: true` because that variant was slower (median 12.2 s to first content) and once returned no content
  (1 of 10). Evidence: the probe file and `tests/test_reasoning_stream.py` (45 tests, plus 9 mutants all caught).
- **Pick the model by measuring the path users feel.** Run 7 timed 216 turns through the real backend (not Ollama
  alone) and found that a non-reasoning model cut the first answer word from 11.4 s to 1.2 s with equal accuracy on
  the factual prompts. It also showed that the Run 6 hold-back now limits streaming for such models; Run 8 added an
  explicit per-model pass-through list (empty by default), which moved the first complete sentence from 1.37 s to
  0.77 s (medians). Evidence: `tools/bench_voice_models.py` and its raw results.
- **Make "no" the default and test it.** The save flow, the voice "yes" allowlist and the shutdown path all decide No
  unless you clearly say yes; tests check that nothing reaches the database otherwise.
- **Inject the device.** The microphone and speaker take an injected opener, so the whole live loop (push-to-talk,
  streamed reply, playback, barge-in, three forms of Stop, SIGINT) runs in tests with fakes, while a static test proves
  the audio library is imported in only one place. Mutation checks: 13 of 13 safety mutants caught.
- **Keep the surface small.** No tool above Tier 2, no shell, no AppleScript; one approved folder; the web page cannot
  call tools. Fewer features, but each one has a test for its refusal path.
- **Break it on purpose.** Run 8 fed random input to the parsers, the router and the state machine, and simulated two-hour
  conversations with failing engines. That found five defects that ordinary tests had missed, for example a reply with
  a Unicode line separator that cut the event stream in half. Evidence: `soak/`, `voice/tests/soak_voice.py`,
  `voice/tests/test_backend_client.py`.
- **Use it, then fix what it says.** In the second live session "open Safari" worked, but "open Spotify" got "I can't open apps". The
  permission system was fine: no rule matched, so the language model answered, and it did not know that tools exist. Now the code
  itself refuses and names the allowed apps, and the model is told what the tools can do and just did. Evidence:
  `tests/test_app_refusals.py`, `tests/test_voice_capabilities.py`; not yet retried live.
- **Write down what was not done.** Every run report lists what is untested. The live sessions are described only as
  the owner reported them, without a number.
