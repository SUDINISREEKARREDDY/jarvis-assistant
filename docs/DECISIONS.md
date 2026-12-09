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
