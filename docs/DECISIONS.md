# JARVIS decision record

Decisions that govern P1 work after the approved design (`P1_APPROVED_DESIGN.md`). Newest last. Security controls SEC-01…SEC-22, the opt-in storage requirement and the approved P1 design text stay in force; nothing here weakens them.

## 2026-12-04 — Who approves

- ChatGPT no longer participates in the project.
- The Product Owner, together with the project coordinator, approves architecture decisions. The architect role is now held by the Product Owner.

## 2026-12-04 — Opt-in conversation storage (unchanged, restated)

- A chat session's transcript exists only in memory. Nothing is written to SQLite until the user explicitly answers **yes** to "Would you like to save this conversation?". The default is **no**.
- No decision, a crash, a restart, shutdown or idle expiry discards the transcript.
- Saving is one transaction and stores only redacted text. A failed save is never reported as a success.
- Memories are never created from conversations; they change only through the explicit memory API.
- The session API contract is `P1_SESSION_API.md`, approved 2026-12-04 with decisions D1–D7 as written.

## 2026-12-04 — Streaming deferred

- Version 1 returns the whole reply in one response. There is no streaming endpoint.
- Streaming may be added later only as a separate, separately approved change. The v1 contract is written so that no existing field has to change for it.

## 2026-12-04 — Frontend, version 1

- **Look:** dark theme, near-black background, cyan / arc-blue accent, amber for warnings, red only for dangerous actions. A practical "HUD" style: thin glowing borders, a subtle arc-reactor ring motif, restrained animation, `prefers-reduced-motion` respected. Readable contrast (WCAG AA), full keyboard use, visible focus.
- **Layout:** three panels. Left: saved conversations. Centre: chat. Right: collapsible status panel (backend and model status, session state, turns, time until idle expiry). Panels collapse on narrow windows.
- **Behaviour:** a "thinking" indicator while the reply is generated, then the whole reply at once.
- **Scope of the first version:** chat, the save-question dialog (No preselected), the saved-conversation list (open and continue), and delete with confirmation.
- Technology: React + Vite (JavaScript), served by the backend at `/app`, no CDN assets, no UI kits or CSS frameworks.

## Implementation decisions awaiting Product Owner confirmation (long run, 2026-12-06)

- **Session-less `POST /chat`** is a P0 one-shot turn (P0's three response fields, no session,
  nothing kept) instead of the contract's implicit session, because the protected P0 test
  `test_errors::test_missing_primary_falls_back` compares the whole response body. Sessions start
  with `POST /sessions`. Details: `docs/P1_API.md` §7.
- **README (S13)** is unchanged; P1 is documented in `docs/P1_API.md`, `docs/USER_GUIDE.md` and
  `docs/FRONTEND.md` until the README update is approved.
- The web interface has no memories screen in v1 (memories are managed through `/memories`).

## Decisions recorded 2026-12-06 (run 2, N0)

Each item says who decided it. "Architect" decisions can be changed later; Product Owner decisions stand until
the Product Owner changes them.

1. **Session-less `POST /chat` accepted** — decided by the Product Owner. A call without `session_id` is a one-shot,
   P0-compatible reply `{assistant, response, model}`: no session, nothing kept. The web UI always starts a session
   first. (`docs/P1_SESSION_API.md` §3.2 updated to match.)
2. **README edit approved (S13)** — decided by the Product Owner.
3. **GitHub push: not yet.** Everything stays local until after S14 — decided by the Product Owner.
4. **S14 approved now; S15 only after a separate approval** — decided by the Product Owner.
5. **Streaming deferred** until S14 is signed off; v1 stays "thinking" indicator + whole reply — decided by the
   architect, changeable.
6. **F_FULLFSYNC stays deferred.** Plain `fsync` is documented as "durable unless power fails at that moment";
   revisit before wider use — decided by the architect, changeable.
7. **Pre-restore folders** are never pruned automatically; `--check-db` reports their count; a manual cleanup note
   goes in the docs; a `--prune-pre-restore` command may come later — decided by the architect, changeable.
8. **Pre-migration backups** keep sharing `JARVIS_BACKUP_KEEP` until migration 0002 exists — decided by the
   architect, changeable.
9. **A5 and A7 stay unverified** and are listed as limitations in the README (A7: Ollama's server-log content could
   not be checked because the log file is not where expected) — decided by the architect, changeable.
10. **Acceptance criterion 3 amended:** the offline unit-suite budget is **60 s** instead of 30 s — decided by the
    architect, changeable. Measured on 2026-12-06 (run 1, M8): full offline suite 46.4 s (1204 tests); files that
    existed before run 1 (P0 + S1–S5): 35.1 s (789 tests); the 415 tests added in run 1: 9.9 s, of which 5.4 s is
    the design's own 5 s busy-timeout test (`test_failure_recovery::test_outside_write_lock_gives_503_after_busy_timeout`).

## Run 4 (2026-12-09, branch `voice`) — voice and agent; assumptions awaiting Product Owner confirmation

The Product Owner authorised the voice plan's recommendations (`deliverables/JARVIS_VOICE_PLAN.md` §7). Each item
below was applied as an **assumption to be confirmed**.

### Authorised decisions, as applied
| # | Decision | How it was applied in Run 4 |
|---|---|---|
| D1 | Wake phrase "Hey JARVIS", pretrained openWakeWord | `hey_jarvis_v0.1` at threshold 0.5 (0.8 while speaking in half-duplex). A wake only opens a listening window and never acts by itself. |
| D2 | Non-commercial wake model accepted for private use | CC BY-NC-SA 4.0 noted in `voice/models.md`. Models live outside the repo and are never committed (checked in M6). |
| D3 | No Piper | Not installed and not used. Piper clips are excluded from the wake floor. |
| D4 | Repo stays private | Nothing was pushed. |
| D5 | Separate voice daemon | `voice/`, own venv outside the repo. It talks to the backend only over loopback HTTP and never imports it (static test). |
| D6 | Headphones plus automatic half-duplex | Echo mode in status. Raised wake threshold while speaking; barge-in by wake word or UI. |
| D7 | Live-mic approval | **Open.** Harness prepared, not run (`voice/LIVE_EVAL.md`). |
| D8 | Parakeet, whisper.cpp `small.en` fallback | `make_stt`: Parakeet on a dedicated worker thread, whisper.cpp if it cannot load. |
| D9 | Kokoro `af_heart` | Kokoro int8, `say` fallback (temp file in a 0700 dir, deleted in `finally`). |
| D10 | Approved folders | **Open.** Roots are EMPTY by default and the folder tools refuse. The plan recommends a dedicated folder outside the TCC-protected ones (e.g. `~/JARVIS-Files`); it was not created. |
| D11 | Which Tier 3 actions | **Open.** No Tier 3 tool was built. The plan recommends "create note" and "create reminder", with confirmation by UI only until speaker verification exists. |
| D12 | Spoken save confirmation: exact allowlisted phrases, default No, UI dialog stays | Saves only on "yes", "yes, save it", "save it" or "save the conversation" as the whole answer: within 10 s, confidence ≥ 0.5. Anything else is No. |
| D13 | Streaming replies | `POST /chat/stream` (E1). Sentence-by-sentence TTS while the model writes. |
| D14 | Ollama keep-alive defaults | No `keep_alive` is sent; the streaming path uses the same model, options and fallback as `POST /chat`. Client use only. Cold-start cost not measured live (Ollama was not running). |
| D15 | No audio stored | No audio writer in the daemon (static test). Frames in RAM only. The live-eval harness keeps only counts. |
| D16 | Backend exceptions E1–E5 | E1 `ollama_service.py` (additive streaming path). E2 one `include_router` line in `backend/main.py`. E3 cancel route in `chat_service.py` (not protected). E4 `backend/config.py` voice and agent settings. E5 README section. Full diffs: `deliverables/RUN4_exception_diffs.txt`. |

### Implementation decisions and deviations (Run 4)
1. **A cancelled streamed turn is not kept.** Plan §4.2 says it is kept as "interrupted"; the Run 4 prompt says it is not saved to the transcript. The prompt was followed (more conservative).
2. **E2 is one self-contained line** (`app.include_router(__import__("backend.api.voice", ...).router)`), so `main.py` changes by exactly one line.
3. **Voice is off by default** (`JARVIS_VOICE_ENABLED=false`). The per-boot token file sits next to the database (0600, no symlink) and is removed at shutdown.
4. **Interrupting the save question is a quiet No.**
5. **The session id is never given to the page.** The plan's "Show voice conversation" button is left for later.
6. **In speech, the name "JARVIS" becomes "your assistant"**, because plan §4.2's "I" produced ungrammatical sentences. This also keeps the wake name out of TTS output.
7. **Voice tests read the Phase 0 clips read-only** from `voice-scratch/audio`; no audio is copied into the repo. The wake floor uses the 108 clean, natural, non-Piper clips. Near-miss names are reported, not asserted (the plan documents that they fire).
8. **The file demo** (`voice/demo_file_conversation.py`) uses the existing `say`-generated Phase 0 clips ("Hey Jarvis" and "What is the capital of Australia?") plus a Kokoro "Goodbye Jarvis." in RAM. The prompt's suggested "what is two plus two" is not used; this means no new audio file had to be generated.
9. **The agent (`backend/agent/`) is a tested library, not reachable over HTTP.** Exposing it needs another include line in `main.py`, which E2 did not cover, and wiring it into `/chat` would change `/chat`. A static test checks that no other backend module imports it.
10. **LLM routing is behind `JARVIS_AGENT_LLM_ROUTING`, off by default.** Control words always win and use the daemon's exact phrase sets (a test keeps them identical).
11. **Document reads are capped at 200 KB and 100,000 characters.** 100,000 characters is the secret scanner's input limit; text is never redacted piecewise, because a secret could straddle a chunk boundary.
12. **No PDF reading.** A parser would be a new backend dependency. Search still finds PDFs by name.
13. **Approved roots are empty by default.** Roots inside `~/Desktop`, `~/Documents`, `~/Downloads`, `~/Library`, hidden folders, home, `/` and system folders are refused, so no tool can raise a macOS privacy (TCC) prompt. `~/JARVIS-Files` was not created.
14. **`open_application` launches by bundle id** with `["/usr/bin/open", "-b", <id>]` rather than `open -a <name>`, so a name can never become a path or a flag. The real launcher was never executed: tests inject a mock, and an autouse guard fails any real launch.
15. **No Tier 3/4 tools exist.** The confirmation rules (Tier 3: voice or UI; Tier 4: voice and UI; one-shot; 10 s; taint) are tested only with test-only tools.
16. **The live-eval harness keeps no transcript text**, only word-error counts. Live use needs a microphone library (`sounddevice`) that Run 4 did not install or download. It is a separate, small change after D7 is approved (`voice/LIVE_EVAL.md`).
17. **Live-model steps depend on Ollama**, which was not running at any check in Run 4. These are the M2 live TTFT test, the M3 real-LLM demo and the M6 live suite. JARVIS only ever acts as an Ollama client, so none of them could run; the report lists them as NOT RUN. The final idle gate polled once a minute from 09:02 to 10:02 (61 polls): unreachable every time.

## Run 5 (2026-12-09, branch `voice`) — Product Owner decisions and how they were applied

### Product Owner decisions (from the Run 5 brief, 2026-12-09)
| # | Decision | How it was applied in Run 5 |
|---|---|---|
| D7 | Live microphone: **approved in principle**; in this run no microphone is opened, no input library installed or imported, no macOS prompt | Mic-ready code with an injected opener (tested with fakes), the library pinned without installing (`voice/requirements-voice-live.txt`), `voice/live_setup.sh` and the guided `voice/LIVE_EVAL.md` for the Product Owner. Nothing was installed; no device was opened. |
| D10 | Approved folder **`~/JARVIS-Files`**, created only if absent, 0700, one harmless `hello.txt`; nothing else on the Mac becomes accessible | Created 2026-12-09 11:04 (it did not exist; exclusive create, never overwrite). The agent config outside the repo (`jarvis-config/agent.json`, 0600) lists only that root. |
| D11 | **No Tier 3/4 tools** | None registered. A `confirm` reply is refused by voice ("I can't do that by voice yet."). |
| Push | Push approved for branch `voice` only, to the private `origin` repo; no merge, PR, force push, tag or history rewrite | Pushed 2026-12-09 10:55 (1add533) and again at the end of Run 5 (plain fast-forward). `-u` set the branch's upstream in `.git/config` (a local tracking entry, not `git config` by hand). |
| Streaming UI | Streaming in the web page approved | `POST /chat/stream` with "Stream replies" (default on, in memory), Stop, fallback to `/chat` (`docs/FRONTEND.md`). |

### Implementation decisions (Run 5)
1. **`POST /voice/agent` lives inside the existing voice router** (`backend/api/voice.py`), so `backend/main.py` is unchanged (no new edit approved). Daemon token required; text only (1–1000 chars, ≤ 4 KB, no ids); logs kind and code only.
2. **Tests inject the launcher, home folder and agent config through `app.state.agent_overrides`.** Production never sets it; without it the agent is built from settings exactly as in `build_agent`.
3. **Any agent failure falls back to an ordinary chat turn** (unreachable, 503, bad reply, no token), so voice chat keeps working when tools are unavailable.
4. **`confirm` is refused by voice** until confirmations by voice/UI are wired end to end (none is reachable with Tier 0–2 tools today, except a tainted plan).
5. **Tool speech is spoken, never document text**: a read says "Reading hello.txt (N words)."; the untrusted document stays in the reply data only.
6. **Run 4's "agent not reachable over HTTP" static test was vacuous for routes** (FastAPI 0.165 exposes included routers as `original_router`); the new test walks both and first asserts that it sees `/chat`, `/chat/stream` and the `/voice/*` routes.
7. **`backend/agent/selfcheck.py`**: a read-only check of the real setup (no writes, in-memory audit, a launcher that refuses).
8. **The microphone library was pinned with `pip install --dry-run --report`** (binary wheels only, no cache, output in the session scratchpad, deleted). `numpy` uses the same pin and hash as `requirements-voice.txt`.
9. **The voice static test allows `sounddevice` only with the marker that `live_setup.sh` writes** and only at the pinned version; the default voice-env must have no input library.
10. **A broken stream is never resent** by the web page (the backend finishes and keeps the turn, P1 rule); only a stream that could not be set up falls back to `/chat`.
11. **`frontend/dist` was not rebuilt** (not needed by the brief); a manual check of streaming needs `npm run build` or `npm run dev`.
12. **The always-on daemon is still not connected to the microphone and speakers.** Only the live-evaluation harness can open the microphone, in the Product Owner's session.

## Run 6 (2026-12-10, branch `run6`) — Product Owner answers and how they were applied

### Product Owner answers (one question round at the start of Run 6, 2026-12-10)
| # | Question | Answer | How it was applied |
|---|---|---|---|
| E6 | Change the protected `backend/ollama_service.py`, streaming path only, to stop qwen3's reasoning from being streamed | Approved | The streaming filter and `_stream_once`/`chat_stream` only; `chat`/`_chat_once`, the payload, `strip_reasoning`, the final reply and the transcript are unchanged. |
| Ollama | Start `ollama serve` (default config) if it is down when live checks need it | Yes | Used only if needed, stopped by exact PID afterwards. |
| GitHub | Push `run6` and open a pull request into `main` | Push and open the PR | Never merged or approved by Claude Code. |
| Notes tool | Tier 3 `create_note` | Not now | S3 skipped. |

### Implementation decisions (Run 6)
1. **Option (a), make the model not reason, was measured and rejected** (qwen3:4b, Ollama 0.34.2, 10 prompts each): `"think": false` still put reasoning in the reply text 10/10 (9 closed by a stray `</think>`, 1 cut off by the 1024-token limit). `/no_think` in the message did the same 10/10. `"think": true` moved the reasoning into Ollama's separate `thinking` field 10/10, but the answer then started only after the reasoning (median 12.2 s), 1 of 10 gave no answer text, and it changes the request, which must stay the same as `/chat`'s (`test_payload_is_the_non_streaming_payload_with_stream_true`). Raw results: `deliverables/RUN6_think_probe.jsonl`.
2. **Option (b) was implemented: hold everything back until `</think>` or a normal end.** Nothing in the text identifies reasoning without an opening tag until the `</think>` arrives, so a reply that has no `</think>` (for example from llama3.2) is released in one burst just before `done`.
3. **Held text is dropped on an error or a cancel, never released.** This is the only way to guarantee that reasoning is never shown or spoken. Four existing tests asserted that plain text with no tags appears as a `delta` before an error or cancel. Only that assertion line changed in each, marked `Run 6 (E6)`: `test_ollama_stream::test_no_fallback_after_text_was_emitted`, `test_chat_stream::test_partial_failure_mid_stream`, `test_turn_cancel::test_cancel_mid_stream` and `test_turn_cancel::test_turn_cancelled_by_shutdown_ends_the_stream`. New tests cover the original intent ("text was shown, then an error or cancel") with a reply that contains `</think>`. This deviates from the brief's "every existing test unchanged": that rule could not be met together with the fix, because those fakes stream plain text exactly like qwen3's untagged reasoning.
4. **The retry and fallback rules are unchanged.** A stream still counts as started exactly when the Run 4 filter would have shown text (`_StartDetector`, the Run 4 filter kept verbatim), even though that text is now held back.
5. **Held reasoning counts towards the 100,000-character reply cap**, so held memory stays bounded.
6. **Known limit:** if the model writes a second stray `</think>` after answer text was already released, the live text can differ from the final reply. The final reply (`strip_reasoning`) is authoritative and is the only thing saved. This was not seen in the live runs.
7. **New finding, not fixed (outside E6):** when qwen3 reaches the 1024-token reply limit before writing `</think>` (1 of 10 live prompts), `strip_reasoning` keeps the reasoning as the answer, on `/chat` too, with `finish_reason: "length"`. The stream releases exactly that text, as the brief requires. A fix needs the non-streaming path or a larger limit: a Product Owner decision.
8. **The flaky "restores an unsaved chat" frontend test now freezes `Date.now`** (the countdown is computed from it); 20/20 runs green.
9. **S2 live loop (code only, never run):** `SpeakerSink` shares `MicSource`'s single lazy library loader (`_LazyAudioLibrary`), so `voice/` still contains exactly one `import_module` and the static test is unchanged. Speaker output uses the same permission flag as the microphone (`JARVIS_VOICE_ALLOW_MICROPHONE=1`), because both exist only for the live session.
10. **`voice/run_voice.sh --live` is the only way to start the live daemon.** `run_voice.sh` with no option now prints its help and exits 2 (it used to start the refusing daemon). The help-consistency test's expected set gained `--live`.
11. **Push-to-talk is a key press (Return) that opens one listening window**, exactly like a wake; the utterance then ends by voice-activity endpointing (not by releasing a key, which a line-based terminal cannot see). Muted stays muted: only `r` or the page resumes.
12. **Replies now wait for the speaker to play out** (`wait_drained`) before the follow-up window or the save-question window starts. Sinks without it (memory, null) behave exactly as before, so every existing daemon test is unchanged.
13. **Shutdown ends the open voice session and decides No.** Shutting down is never a yes. An unsaved voice conversation is discarded instead of waiting for the idle expiry.
14. **Half duplex (speakers) additionally drops input frames for `guard_after_sentence_s` after speaking**, measured from the state machine's own transition time.

## Run 7 (2026-12-10, branch `run7`) — Product Owner answers and how they were applied

### Product Owner answers (one question round at the start of Run 7, 2026-12-10 21:31 IST)
| # | Question | Answer | How it was applied |
|---|---|---|---|
| 1 | Pull the fast instruct model `qwen3:4b-instruct-2507` | Yes | The exact tag does not exist in the Ollama registry ("file does not exist"). `qwen3:4b-instruct-2507-q4_K_M` (2.5 GB, the same weights as `qwen3:4b-instruct`) was pulled instead: the closest faithful reading. |
| 2 | Start `ollama serve` (default config) if it is down | Yes | Started once; stopped by exact PID at the end of the run. |
| 3 | Memories screen in the web interface | Yes | T3. |
| 4 | Tier 3 notes tool | Not now | T4 skipped. |
| 5 | Public-candidate mirror (separate clone, rewritten author, never pushed) | Yes | T5, `~/Desktop/JARVIS-Development/jarvis-public-candidate`. |
| 6 | GitHub | Push and open the PR | `run7` pushed, PR into `run6` (stacked on PR #1). Never merged by Claude Code. |

### Implementation decisions (Run 7)
1. **The benchmark times the path the user feels.** `tools/bench_voice_models.py` drives the real backend's ASGI app
   directly, so each SSE event is timed when it is sent. httpx's in-process transport buffers the whole response, so
   it would have hidden the difference. Raw Ollama timings are recorded beside it.
2. **Recommended voice model: `qwen3:4b-instruct-2507-q4_K_M`.**
   - Measured in voice mode, 36 turns each: first answer word 1.19 s median vs 11.37 s for `qwen3:4b`.
   - No reasoning in any reply, all factual prompts right, refusals 3/3.
   - `llama3.2:3b` was faster (0.60 s) but invented a weather forecast once and is terser.
   - The choice is an environment variable (`JARVIS_PRIMARY_MODEL`). The `backend/config.py` defaults are unchanged,
     as the brief required.
3. **`"mode": "voice"` on `POST /sessions`** (optional, `Literal["voice"]`, unknown fields still refused).
   - It changes only the system prompt of that session: one style line at the end asks for one to three plain,
     speakable sentences.
   - It is stored on the in-memory session only, never in the database, the transcript or the session view.
   - Requests without it are byte-identical to before (tested).
   - The voice daemon always sends it.
4. **Finding: E6 limits streaming for non-reasoning models.** The Run 6 hold-back waits for `</think>` or the end. A
   model that never reasons never writes `</think>`, so its whole reply is released at the end. Ollama's
   capabilities cannot tell the models apart (`/api/show` lists `thinking` for the instruct model too).
   - A fix needs a change to the protected `backend/ollama_service.py`: proposal **E7** in the Run 7 report (an
     explicit owner-set list of pass-through models, empty by default).
   - It was not implemented: it is not approved.
   - The DERIVED gain with short voice replies is small (median ≈ 0.3 s); it matters for long answers.
5. **`voice/run_stack.sh` refuses if port 8000 is in use as well as 8001.** This follows the brief literally: 8000 is
   never used by JARVIS, and a busy 8000 hints at another local server the owner should know about.
6. **`run_stack.sh` identifies its backend by PID plus process start time** (`ps -o lstart=`). It stops it only if
   both still match, with `kill -INT`, then TERM after 15 s. The command line cannot be used: `run.sh` execs Python, so
   the command changes. The backend runs in its own process group (`set -m`), so a Ctrl-C in the terminal reaches the
   daemon only, and the script then stops the backend itself.
7. **`run_stack.sh` test hooks** (`JARVIS_STACK_PORT` above 18000, fake backend/daemon commands, a shorter health wait)
   exist only so the tests can run with fakes. The default is always port 8001 and the real `run.sh` and
   `run_voice.sh --live`.
8. **The Memories screen never creates, changes or suggests a memory by itself.** Every change is a button press, and
   a delete needs a confirmation. The backend's own error codes (secret detected, duplicate, limit, not found) are
   shown in plain words. The demo mode (`?mock=1`) applies the same rules.
9. **The public candidate uses `git filter-branch --env-filter`.** `git filter-repo` is not installed. The rewrite
   ran in a fresh clone with `--no-hardlinks` and no remote; its backup refs were removed and garbage-collected
   there. The real repository is unchanged.

## Run 8 (2026-12-11, branch `run8`) — Product Owner answers and how they were applied

### Product Owner answers (given in the launch message of the headless run, 2026-12-11 20:38 IST)
| # | Question | Answer (verbatim) | Applied |
|---|---|---|---|
| 1 | Ollama | "Yes, you may start ollama serve and stop it by exact PID at the end" | Started once for the live checks; stopped by its PID at the end of the run. |
| 2 | Time Machine | "Yes, exclude exactly ~/Desktop/JARVIS-Development/jarvis-mvp/data and nothing else" | See U2 below. |
| 3 | GitHub | "Push and open the pull request (run8 into base run7, never merge)" | `run8` pushed, pull request into `run7`; never merged by Claude Code. |

**E7 approved.** The Run 8 brief records the Product Owner's word for Proposal E7 (Run 7 report) as "approve": an
exception to the protected `backend/ollama_service.py` streaming path (`_stream_once` and the `_ThinkFilter` start
state) and one new setting in the protected-exception `backend/config.py`. Nothing else protected changed; the E1–E6
exceptions are as they were.

### Implementation decisions (Run 8)
1. **E7 as written: an explicit list, empty by default.** `JARVIS_STREAM_PASSTHROUGH_MODELS` (comma-separated). Every
   name must match the existing model-name rule; an empty entry (`a,,b`, a trailing comma), a duplicate or more than
   16 names stop the server with a clear message (fail closed, like every other setting). The same rules are checked
   again when `Settings` is built in code.
2. **Matching is exact**, except that `name` and `name:latest` are the same model (Ollama's own rule, already used
   for the health check). No prefix matching: listing `qwen3` or `qwen3:4b` never makes
   `qwen3:4b-instruct-2507-q4_K_M` pass through, and the other way round.
3. **Only the boolean `True` switches the filter to pass-through** (`passthrough is True`), so a stray truthy value can
   never do it.
4. **`voice/run_stack.sh` lists the chosen model only if it is one of two models measured not to reason**
   (`qwen3:4b-instruct-2507-q4_K_M`, `llama3.2:3b`; never `qwen3:4b`). If the owner set the variable, even to empty,
   that value is used as it is (validated). The fallback model is never added automatically.
5. **The voice daemon needs one more token after a full stop.** Its sentence splitter must not cut "Dr." or "3.5", and
   the filter holds trailing spaces back, so the first sentence is complete for the daemon when the first token of
   the next sentence arrives (one token, about 45 ms at the measured 22 tokens/s). A one-sentence reply is spoken at
   `done`. Tested in `voice/tests/test_daemon_passthrough.py`.
6. **The file demo now uses a streaming in-process transport.** httpx's `ASGITransport` hands the daemon a response
   only at its end, so earlier demos could not show sentence streaming (the real socket used by `run_stack.sh` does).
   `voice.demo_file_conversation.StreamingASGITransport` delivers each chunk as the backend sends it.
7. **Finding (pre-existing E6 limit, unchanged):** for a model that is NOT listed, a reply of the form
   `text <think>…</think> text` is shown live without the text before the block, because the hold-back treats all
   text before the first `</think>` as reasoning. The `done` reply and the saved transcript (`strip_reasoning`) keep
   it. Pinned in `tests/test_stream_passthrough.py`.
8. **U2 Time Machine: exactly one folder excluded.** `tmutil isexcluded ~/Desktop/JARVIS-Development/jarvis-mvp/data`
   was `[Included]`; `tmutil addexclusion` on that folder (sticky, no `-p`, no sudo) made it `[Excluded]` at
   2026-12-11 21:09 IST. Why: saved conversations and memories are opt-in and must be deletable for real; JARVIS has
   its own verified, crash-safe backups in `data/backups/`. `~/Desktop/JARVIS-Development/backups` (the owner's manual
   backups) stays included on purpose. Time Machine snapshots taken before that moment may still hold older copies;
   only the owner can remove them, in Time Machine. No setting or backup was changed
   (`PUBLIC_RELEASE_CHECKLIST.md` §6).
9. **W2: no audit log, no action.** The registry checks that the audit file can be opened for appending before it runs
   any tool. If it cannot, nothing runs and `/voice/agent` answers `503 agent_unavailable`; the daemon then treats the words
   as an ordinary question to the model. Before, the line was written only after the action.
10. **W2: the live daemon logs through the `jarvis.voice` logger only**, never the root logger, because `httpx` prints
    request URLs (which hold session ids) at INFO.
11. **W2: SEC-01…SEC-22 stay unverified by number.** Their text is only in `rc3-work`, which must not be read.
    `docs/SECURITY_EVIDENCE.md` says so first and maps the rules whose text is available.
12. **W3: long soak and fuzz runs are opt-in.** `soak/` (backend) and `voice/tests/` (voice) mark them `slow`; without
    `-m slow` they are deselected. The backend ones sit outside `tests/` because `pytest.ini` and `tests/conftest.py` are
    protected. Short versions with the same code run in every normal suite.
13. **W3: an unexpected failure ends a voice turn, never the daemon.** A speech-recognition error counts as "I didn't
    catch that". A speech-output error cancels the backend turn (a reply nobody heard is not kept) and returns to
    standby through the error state. A failure while the save question is being asked counts as **No**.
14. **W3: diagnostic lists are bounded** (state history and latencies 200 entries, audit lines in memory 1,000). The
    audit file still keeps every line.
15. **W3: the E7 filter finds tags on the original text.** An index found in `text.lower()` is wrong after `İ`
    (U+0130), whose lower case is two characters; the live view then lost letters. The saved reply was always right and no
    reasoning was shown. The E7 file is in scope for this fix; nothing else in it changed.
16. **Proposal E8 (protected file, not applied in Run 8; approved and applied in Run 9): split Ollama's stream at `\n` only.** `_stream_once` in
    `backend/ollama_service.py` uses httpx's `aiter_lines()`, which also splits at a raw U+0085, U+2028 or U+2029. A
    reply holding one of them unescaped would end as `ollama_bad_response`. Reproduced with httpx's line decoder; not seen
    from a real Ollama. Fix: the same small line reader as `voice/backend_client.py::_sse_lines`, plus its test.
17. **Proposal (NOT applied): ask the save question when a voice session is full.** At 200 turns the backend answers
    `session_full` and the daemon starts a new session without asking about the old one, which is then never saved. That
    is the private default, but the owner is not told. Asking needs a decision on the wording and the moment.
18. **W4: Kokoro retries a short sentence at a slower speed.** For some voices (`af_alloy`, `bf_emma`) the int8 model
    returns only NaN for one-word sentences, which raised an error and lost the reply. The default voice `af_heart`
    never did (372 of 372 calls fine). `voice/tts.py` now tries 1.0, 0.85, 0.75 and 0.65 times the speed. The text
    is never changed: adding "..." also helped, but the voice then said extra words.
19. **W5: no Activity screen.** No API that the page can read holds tool activity, so nothing was built.
    `docs/ACTIVITY_VIEW_PROPOSAL.md` describes a read-only `GET /voice/activity`. It leaves out the argument digest, because
    a hash of a short argument can be guessed.
20. **Finding: the Kokoro path depends on GPL-3.0 software** (`phonemizer` and the eSpeak NG library, installed with
    `kokoro-onnx`). Piper was rejected partly for its GPL licence (D3), so the owner should know this. It does not affect
    private use or the licence of JARVIS's own code; it matters only if an app is shipped with these inside.
21. **W4 → W1: numbers written as words reach the calculator.** In the synthetic audio test Parakeet mostly wrote
    "seventeen times twenty-three", and the W1 rules accept digits only, so 77 of 342 transcripts of three spoken sums and
    conversions reached a tool. With the second look at number words it is 269 of 342; the rest were misheard. Three voice tests used "what
    is two plus two" as a question for the model. Their question is now "tell me about two plus two"; their checks are
    unchanged.

## Run 9 (2026-12-12, branch `run9`) — Product Owner answers and how they were applied

Answers to the permission questions (one call, 2026-12-12 about 17:37 IST): start and stop Ollama for the live checks:
Yes; exception E8: "Yes, approve E8 (Recommended)"; GitHub: push and open the pull request; live delay: 0, not measured.

1. **E8 applied.** `backend/ollama_service.py` splits Ollama's stream at `\n` only, with the same small reader as the voice
   client. Nothing else in the file changed. Tests in `tests/test_stream_line_splitting.py`: a reply holding a raw U+0085,
   U+2028 or U+2029 arrives whole, and ordinary streams give exactly the lines httpx gave. The characters were only ever
   produced with a fake stream; a real Ollama has not been seen sending them.
2. **The live environment passes its own safety test.** The check forbade `_sounddevice*` even after the approved setup,
   but those files belong to `sounddevice` itself, so the test failed on the Mac where the live session was run. With the
   setup marker, exactly the four entries of the pinned version are now allowed; without it, nothing is, as before.
3. **The live session is recorded exactly as the owner reported it.** Owner-run live session (2026-12-12, about 16:10–17:00
   IST), push-to-talk, headphones, spoken replies worked, owner judged it good; no per-item results or timing recorded.
   No checklist item is marked as passed and no delay is given. Documents keep four labels apart: MEASURED, DERIVED,
   SYNTHETIC and OWNER-REPORTED. Still untested live: speakers mode, the wake word, false wakes, the app launcher, barge-in,
   the save question and the Stop forms.
4. **"Stop listening" is heard during the error hold too.** For 3 s after an error nothing spoken was heard, although the
   directive asks for an explicit way to stop listening at all times. Now speech is captured there, and only the three
   fixed control commands count: "stop listening" mutes, "stop" silences the notice, "goodbye" ends the conversation and asks
   the save question. Anything else, unclear speech included, is ignored without a reply and never reaches the model or a
   tool. The hold waits for speech that has begun, at most 3 s more. A wake word still does nothing there. Tested with fakes
   and the fake-device live loop only, not with a real microphone.
5. **The calculator says the question back** ("12 times 15 is 180."), so a misheard number is noticed. The sentence is
   rebuilt from the parsed numbers and fixed operator words, never copied from what was said; above 120 characters only
   the answer is said. Brackets are spoken ("open bracket 2 plus 3 close bracket times 4"), because "2 plus 3 times 4 is
   20" would sound wrong. `convert_units` already repeated the question; tests now pin that for every unit.
6. **Order.** The two fixes (V5) were done before the README (V4), so that its test counts are final.
7. **README rewritten as a front page (exception E5).** It is now written for someone who has never seen the project. Set-up
   details, settings, the API summary, backups, privacy and security controls moved to `docs/REFERENCE.md`, with outdated lines
   corrected. `docs/VOICE.md` §12 gathers the voice set-up steps for another Mac; they have not been tried there.
   `tests/test_docs_links.py` checks every relative link and heading anchor.

## Run 10 (2026-12-12, branch `run10`) — Product Owner answers and how they were applied

Answers (one call, 2026-12-12 about 20:08 IST): Ollama: Yes; extra apps: Spotify, Google Chrome, Claude, YouTube; public repository:
push after the checks; private pull request: Yes. The branch starts at `run9`, whose files are identical to `main`.

**The finding (OWNER-REPORTED).** "Open Safari" worked. "Open Spotify" was answered with "I can't open apps", and "you just opened
Safari" with "I have no permission to open apps". Both sentences were written by the language model, not by the permission system.
Reproduced offline: "open Spotify" matched no rule, and the model's prompt said nothing about tools or about what they had done.

1. **An app that is not allowed is refused by the code, with the live list.** See `TOOLS.md` §6.1. In a check with computer-made
   speech the recogniser wrote app names with a capital letter, except "terminal" and "calculator", and also "Switch to Hindi". So
   the rule uses capitals, a list of known app words, and a list of languages, days and months that are never apps.
2. **The model is told what the tools can do, and what they just did, in voice mode only.** The notes ("opened Safari") are held by
   the running app and added to the next voice turn's prompt. The alternative, a system note posted into the session, would have
   needed a session id on `/voice/agent` or a transcript entry. The notes are shared by all voice sessions of this one-user app.
3. **MEASURED with the real `qwen3:4b`, one run, typed text, mock launcher, no audio.** Before: "can you open apps?" was answered "I
   don't have the ability to open apps directly". After: "I can open Safari, Notes, Calendar, and Visual Studio Code", and "you just
   opened Safari" got "Safari is open". One run shows the direction, it is not a score: a prompt guides a model and cannot force it.
   The refusal of an app that is not allowed does not depend on the model at all.
4. **Three apps were added to the known list, but not to the default** (YouTube was a fourth; see 7). Spotify, Google Chrome, Claude and
   YouTube are installed on the owner's Mac and were added to the owner's own agent config. The default stays at four, so nobody else's setup changes. "Claude" and
   "YouTube" were typed by the owner in addition to the listed choices. Only the fixed `open -b <id>` command is used.
5. **"Open cloud", "open clawed" and "open Clod" open Claude.** The recogniser wrote a bare "open Claude" that way for all three test
   voices, never correctly. An app opened by mistake is easy to close. "Open the cloud" is not affected.
6. **The second live session is recorded as reported.** On the evening of 2026-12-12 the owner went through seven steps and said "all 7
   worked" (listed in `VOICE.md` §8). The documents that called these items untested were corrected. Still untested live: the wake word,
   false wakes, speakers mode, interrupting by voice, the page's Stop button and the Run 10 fix. `README.md` is not changed in this
   run; its table still says "not yet tried live" for some of them, and the Run 10 report has the corrected lines. (Corrected
   afterwards on the owner's request, exception E5.)
7. **Apps the code does not know come from the owner's config (`custom_apps`).** The id of the owner's YouTube web app existed on one Mac
   only, so it did not belong in the code. The config may now name any app by bundle id. The safety rule moved with it: every Apple id
   is refused except a Safari web app's, so Terminal and the system apps stay impossible, and so are the common terminal programs. Ids
   are compared without case, as macOS does. The command stays `open -b <id>`, without arguments. The old id remains in the Git history.
