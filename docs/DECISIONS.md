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
