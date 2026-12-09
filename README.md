# JARVIS

A local-first personal AI assistant for macOS. It runs entirely on this Mac: a FastAPI backend,
Ollama for the language model, a small web interface, and no paid or cloud APIs.

**The local-only promise:** JARVIS listens only on `127.0.0.1`, talks only to an Ollama server on
this Mac, and keeps everything it stores in one SQLite file on this Mac. Prompts never leave the
machine.

**Status: P1 (opt-in conversation history, memories, web interface).** The branch `voice` (Runs 4–5, not
merged) adds streaming replies (also in the web chat), a voice daemon that works on audio files, and voice tools in one
approved folder; the live microphone is prepared but has never been opened (see
[Voice and agent](#voice-and-agent-branch-voice-runs-45) and [Roadmap](#roadmap)).

- User guide: [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md)
- HTTP API reference: [`docs/P1_API.md`](docs/P1_API.md)
- Backup, restore and recovery: [`docs/S5_RESTORE_AND_RECOVERY.md`](docs/S5_RESTORE_AND_RECOVERY.md)
- Web interface (development): [`docs/FRONTEND.md`](docs/FRONTEND.md)
- Decisions: [`docs/DECISIONS.md`](docs/DECISIONS.md) · Approved design: [`docs/P1_APPROVED_DESIGN.md`](docs/P1_APPROVED_DESIGN.md)

## Requirements

- macOS on Apple Silicon (built and tested on a MacBook Air M5 with 16 GB RAM)
- Python 3.11
- [Ollama](https://ollama.com) running locally, with the models:
  ```bash
  ollama pull qwen3:4b      # primary
  ollama pull llama3.2:3b   # fallback
  ```
- Node.js and npm, only to build the web interface (tested with Node 26)

## Setup

```bash
cd jarvis-mvp
python3.11 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt      # runtime + pytest
# or, for the exact tested environment:  .venv/bin/pip install -r requirements.lock

# web interface (once, and after every frontend change)
cd frontend && npm ci --ignore-scripts && npm run build && cd ..
```

`npm ci --ignore-scripts` installs the exact versions in `frontend/package-lock.json` without
running any package install scripts. Without a build, `/app` answers 404; the API still works.

## Run

```bash
./run.sh
```

Then open **http://127.0.0.1:8001/app/** in your browser. Add `?mock=1`
(`http://127.0.0.1:8001/app/?mock=1`) for **demo mode**: canned replies, no model, nothing stored.

`run.sh` checks, in this order:
1. The virtualenv exists and uses Python 3.11.
2. The configuration is valid. A non-loopback host, port 8000 or a remote Ollama URL is refused.
3. The port is free.
4. Ollama is reachable. This is only a warning.

It then starts JARVIS at `http://127.0.0.1:8001`. It never installs or downloads anything.
On the first start JARVIS creates `data/jarvis.db` (see [Data and backups](#data-and-backups)).

> **Port 8000 belongs to the separate AI Job Automation project.** JARVIS refuses
> to use it.

The original command `uvicorn backend.main:app --host 127.0.0.1 --port 8001`
still works. However, `run.sh` adds the startup checks and turns off uvicorn's
`Server` header and its trust of proxy (`X-Forwarded-*`) headers.

For frontend development (backend running): `cd frontend && npm run dev`, then open
`http://127.0.0.1:5173/app/`. Vite proxies the API to `127.0.0.1:8001`.

## Saving is opt-in

**Nothing you say is saved unless you explicitly say yes.**

- A chat lives in JARVIS's memory only, inside a *session*.
- When you click **Finish chat**, JARVIS asks *"Would you like to save this conversation?"*.
  **No** is preselected; Enter or Esc answers No. Only **Yes** writes the chat to disk.
- No, an idle timeout (30 minutes by default), a crash, a restart or a shutdown all **discard**
  the chat. This is by design.
- A failed save says *nothing was saved* and lets you try again or choose No. JARVIS never shows
  "saved" unless the save really happened.
- **Continue** on a saved conversation starts a new session on top of it; the same question
  decides whether the new messages are added.
- **Memories** (short facts added to every prompt, e.g. "I prefer metric units.") are created only
  through the `/memories` API, never from chat. The web interface has no memories screen yet.
- Before anything is kept, in memory or on disk, likely secrets are replaced, e.g.
  `[REDACTED:github_token]` (see [Secret detection](#secret-detection-and-its-limits)).

The backend enforces this, not just the web interface: the only code path that writes a
conversation runs for `{"save": true}` and nothing else.

## API

Full reference with every field and error: [`docs/P1_API.md`](docs/P1_API.md).

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Liveness: `{"assistant": "JARVIS", "status": "online"}` |
| GET | `/health` | Whether Ollama is reachable and which models are installed. 200 for `ok`/`degraded`, 503 for `unavailable`. |
| POST | `/sessions` | Start a session (optionally `{"conversation_id": "…"}` to continue a saved one) → 201 |
| GET | `/sessions/{id}` | Session state (turns, idle deadline) |
| POST | `/chat` | `{"message": "…", "session_id": "…"}` → one turn in that session |
| POST | `/sessions/{id}/end` | End the session; then the save question |
| POST | `/sessions/{id}/decision` | `{"save": true}` or `{"save": false}` |
| GET | `/conversations` | Saved conversations, newest first (cursor pagination) |
| GET / PATCH / DELETE | `/conversations/{id}` | One conversation; rename; delete permanently |
| GET | `/conversations/{id}/messages` | Messages, paged with `before` |
| GET / POST | `/memories` | List / create memories |
| GET / PATCH / DELETE | `/memories/{id}` | One memory; change; delete |
| GET | `/app/` | The built web interface (GET only) |

**P0 clients keep working unchanged:** `POST /chat` with only `{"message": "..."}` is a one-shot
reply `{"assistant": "JARVIS", "response": "...", "model": "qwen3:4b"}`. It creates no session
and keeps nothing (saved memories are still part of its prompt).

```bash
curl -s http://127.0.0.1:8001/chat -H 'Content-Type: application/json' -d '{"message":"Hello"}'
curl -s http://127.0.0.1:8001/health
```

Every response has an `X-Request-ID` header. Errors use one shape and never include internal
details (input values, SQLite messages, paths or Ollama error bodies):

```json
{"detail": "The local language model service is not reachable. Is Ollama running?",
 "code": "ollama_unavailable", "request_id": "3f9c0a1b2c4d5e6f"}
```

The P0 error codes are unchanged:

| Status | `code` | Meaning |
|---|---|---|
| 400 | `bad_request` / `invalid_content_length` | Bad `Host` header (not localhost) or a malformed request |
| 413 | `payload_too_large` | Request body larger than `JARVIS_MAX_BODY_BYTES` |
| 422 | `invalid_request` | Missing, empty or blank message, control characters, unknown fields, or non-JSON body |
| 422 | `message_too_long` | More than `JARVIS_MAX_MESSAGE_CHARS` characters |
| 429 | `busy` | Too many chats already running (see `Retry-After`) |
| 502 | `model_not_found` / `ollama_error` / `ollama_bad_response` | The model failed, and the fallback (if any) also failed |
| 503 | `ollama_unavailable` | Ollama isn't running |
| 504 | `ollama_timeout` | The model took longer than `JARVIS_REQUEST_TIMEOUT` |

P1 adds codes for sessions, conversations, memories, secrets, cross-site requests and storage
(`forbidden_origin`, `session_not_found`, `secret_detected`, `context_overflow`,
`storage_unavailable`, …); they are listed in [`docs/P1_API.md`](docs/P1_API.md#error-shape).
To find the full error for a request, search the server log for its `request_id`.

## Configuration

All settings are environment variables. Invalid values stop the server from starting; they are
not silently corrected. Values are taken from `backend/config.py` and `backend/limits.py`.

| Variable | Default | Allowed / notes |
|---|---|---|
| `JARVIS_HOST` | `127.0.0.1` | Must be a loopback address (`127.0.0.1`, `::1` or `localhost`). |
| `JARVIS_PORT` | `8001` | 1024–65535; 8000 is refused. |
| `JARVIS_OLLAMA_URL` | `http://127.0.0.1:11434` | `http(s)` on a loopback host only, no credentials, query or fragment, so prompts never leave the Mac. |
| `JARVIS_PRIMARY_MODEL` | `qwen3:4b` | A valid Ollama model name. |
| `JARVIS_FALLBACK_MODEL` | `llama3.2:3b` | Empty disables the fallback; must differ from the primary. |
| `JARVIS_REQUEST_TIMEOUT` | `180` | 1–600 seconds to wait for a model reply. |
| `JARVIS_CONNECT_TIMEOUT` | `5` | 0.5–60 seconds to connect to Ollama. |
| `JARVIS_HEALTH_TIMEOUT` | `3` | 0.5–30 seconds for the `/health` check. |
| `JARVIS_MAX_MESSAGE_CHARS` | `8000` | 1–32000. Keeps the prompt inside the model's 4096-token context. |
| `JARVIS_MAX_BODY_BYTES` | `131072` | 1024–1048576, and at least 12 × `JARVIS_MAX_MESSAGE_CHARS` + 1024 (an escaped emoji takes 12 bytes of JSON). |
| `JARVIS_MAX_CONCURRENT_CHATS` | `2` | 1–16 replies generated at once. Ollama runs one generation at a time on this Mac, so a small cap stops requests piling up. |
| `JARVIS_ENABLE_DOCS` | `false` | `true`/`false`. `/docs` loads its JavaScript from a CDN, so it is off by default. |
| `JARVIS_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `JARVIS_DB_PATH` | `<repo>/data/jarvis.db` | An absolute, normalised path ending in a simple `*.db` file name. |
| `JARVIS_BACKUP_KEEP` | `5` | 1–50 backups kept in `data/backups/`. |
| `JARVIS_MAX_BACKUP_BYTES` | `268435456` (256 MiB) | 16 MiB–2 GiB; larger databases can't be backed up or restored. |
| `JARVIS_SESSION_IDLE_SECONDS` | `1800` | 60–86400. An unsaved chat idle this long is discarded. |
| `JARVIS_MAX_SESSIONS` | `20` | 1–200 open sessions at once. |

Fixed limits (`backend/limits.py`): 200 turns per session; 50 memories, about 768 estimated tokens
in total, 500 characters each; titles up to 200 characters.

Check a configuration without starting: `.venv/bin/python -m backend --check-config` (prints
`HOST PORT`, exit 0; invalid settings exit 2).

## Data and backups

- Saved conversations and memories live in **`data/jarvis.db`** (SQLite, WAL mode,
  `secure_delete` on). The data folder and `data/backups/` are mode `0700`, files `0600`.
- JARVIS refuses to start with an empty database if backups or pre-restore folders of an old one
  exist (so a lost file is never silently replaced).
- Every maintenance command runs as `.venv/bin/python -m backend <flag>` from the repository
  folder. The flags can't be combined. **Stop JARVIS first** for everything except `--check-db`.

| Command | What it does | Typed confirmation |
|---|---|---|
| `--check-db` | Read-only report: integrity, version, number of backups and pre-restore folders, ACLs. Changes nothing. | – |
| `--backup-db` | Writes one verified backup to `data/backups/`. | – |
| `--restore-backup PATH` | Replaces the database with a backup. The current files are moved to `data/backups/pre-restore-<time>-<hex>/`, never deleted. | `restore` |
| `--recover-restore` | Finishes or undoes a restore that was interrupted (crash, power loss). | `recover` |
| `--init-new-db` | Creates a new, empty database although backups of an old one exist. Backups are untouched. | `new database` |
| `--repair-incomplete` | Removes only unanswered final user messages (left by an earlier failure), after a verified backup. | `repair` |

`--yes` replaces the typed confirmation. Without `--yes` and without a terminal, the command
refuses.

**Exit codes**

| Command | 0 | 1 | 2 | 3 | 4 / 5 |
|---|---|---|---|---|---|
| `--check-db` | ok | a problem was reported | – | – | ACL present / ACL unknown |
| `--backup-db`, `--repair-incomplete`, `--init-new-db` | done | refused or failed | – | – | – |
| `--restore-backup` | restored | refused or failed; the originals are in place | rollback incomplete: run `--recover-restore` | restored, but the post-restore check or cleanup reported something | – |
| `--recover-restore` | done, or nothing to do | refused or failed safely; run it again | needs manual attention | – | – |

Exit code 2 is also used for invalid settings and invalid flags. The server itself exits with 1
if the database could not be closed cleanly at shutdown.

**Retention.** The newest `JARVIS_BACKUP_KEEP` backups are kept; manual, repair and pre-migration
backups share that limit. **Pre-restore folders are never pruned automatically**: each one is a
full copy of the database. `--check-db` reports how many there are; delete the ones you no longer
need yourself (`rm -r data/backups/pre-restore-<time>-<hex>` with JARVIS stopped). Details,
including a damaged restore marker: [`docs/S5_RESTORE_AND_RECOVERY.md`](docs/S5_RESTORE_AND_RECOVERY.md).

## Upgrading from P0

- P0 stored nothing, so there is nothing to migrate. The first P1 start creates
  `data/jarvis.db` (schema version 1). Later versions that change the schema write a verified
  pre-migration backup first and refuse to migrate without it.
- P0 API clients keep working: `POST /chat` with only `message` still returns exactly
  `{assistant, response, model}` and keeps nothing. To keep chats, use sessions
  (`POST /sessions`) or the web interface.
- New settings (`JARVIS_DB_PATH`, `JARVIS_BACKUP_KEEP`, `JARVIS_MAX_BACKUP_BYTES`,
  `JARVIS_SESSION_IDLE_SECONDS`, `JARVIS_MAX_SESSIONS`) all have safe defaults.
- Writes from other web pages are now refused (`403 forbidden_origin`); see
  [Security](#security-controls).

## Privacy

**What is stored** (only after you answer yes, or through `/memories`): the redacted text of saved
conversations, their titles (built from redacted text), timestamps, the model name, and your
memories. Unsaved chats exist only in memory.

**Logs** (stderr) contain only request IDs, status codes, timings, counts, model names and secret
*rule names*. Never messages, replies, titles, memories, secrets, `Origin` values, session IDs or
SQLite error text.

**Deleting** a conversation or memory removes it from the live database and clears it from the
file (`secure_delete`, then a WAL checkpoint). It still exists in:
- every JARVIS backup in `data/backups/` made before the deletion, and every pre-restore folder;
- any leftover `.jarvis-restore-*.tmp` file (`--check-db` reports them);
- **Time Machine**, if `data/` is included in it (it is, by default). Copies stay until Time
  Machine thins them out.

To remove it everywhere, delete those copies as well.

**Excluding JARVIS data from Time Machine** (your commands; JARVIS never runs them):

```bash
tmutil addexclusion "$HOME/Desktop/JARVIS-Development/jarvis-mvp/data"
tmutil isexcluded   "$HOME/Desktop/JARVIS-Development/jarvis-mvp/data"   # expect [Excluded]
# or: System Settings → General → Time Machine → Options… → "+" → choose the data folder
tmutil removeexclusion "$HOME/Desktop/JARVIS-Development/jarvis-mvp/data"   # undo
```

Excluding stops **future** copies only; existing ones remain until they age out (deleting whole
backups or snapshots with `tmutil` is destructive and your decision). The cost: no off-machine
copy of your history. If you move the database with `JARVIS_DB_PATH`, check the new location.

**Checking ACLs.** An ACL can give other users access that the `0700`/`0600` modes would deny.
JARVIS never changes ACLs; `--check-db` reports them (exit 4 if any is present, 5 if unknown):

```bash
cd "$HOME/Desktop/JARVIS-Development/jarvis-mvp"
ls -led data data/backups                # mode must not end in "+"; no " 0: …" lines may follow
ls -le  data data/backups                # same for every file inside
ls -led .                                # parent: look for file_inherit / directory_inherit
.venv/bin/python -m backend --check-db   # expect every target: acl: none, exit 0
# If an ACL is present: review it. Removing it is your decision, e.g.  chmod -N <path>
```

**Other limits:**
1. Encryption at rest relies on FileVault. JARVIS doesn't encrypt the database itself.
2. File permissions don't protect against processes running as you, or against admin/root.
3. During a turn the original message (including any secret) is in JARVIS's and Ollama's memory;
   Ollama's cache may keep it until the model unloads.
4. SSD wear-levelling may leave physical copies of deleted data; FileVault covers them.
5. Spotlight is assumed not to index SQLite file contents (not verified).

## Secret detection and its limits

Every message and reply is scanned for things that look like secrets: private keys; API keys and
tokens (AWS, GitHub, Anthropic, OpenAI, Slack, Google, Stripe), bearer tokens and JWTs; passwords
in URLs; assignments such as `password: …` or `api_key=…` whose value contains a digit or symbol;
and card numbers that pass the Luhn check. The model sees your message once, for its answer, and you see the real reply once.
Everything JARVIS **keeps** has the secret replaced by `[REDACTED:<rule>]`, and a note tells you
when this happened. Titles and memories that look like secrets are refused (`422 secret_detected`).

**Detection is heuristic.** Formats it doesn't recognise are stored as typed, and it can
occasionally flag harmless text. Don't paste secrets you can't afford to have on this Mac.

## Tests

```bash
.venv/bin/python -m pytest                      # everything (live tests skip if Ollama is down)
.venv/bin/python -m pytest -m "not integration" # fast unit tests; no Ollama, no network
.venv/bin/python -m pytest -m integration       # real chats with qwen3:4b and llama3.2:3b

cd frontend && npm test                         # web interface (vitest, jsdom)
```

Unit tests use a fake Ollama, run the app in-process (no ports) and use temporary folders or an
in-memory database only; they never touch `data/`. Live tests do the same, with the real Ollama.

## Voice and agent (branch `voice`, Runs 4–5)

Everything here is **off or inert by default** and changes nothing for `POST /chat` or the web chat.

- **Streaming:** `POST /chat/stream` (Server-Sent Events, sessions only) and `POST /sessions/{id}/cancel`. The
  transcript changes only when a turn completes, with the same redaction and limits as `POST /chat`.
  Reference: [`docs/P1_API.md`](docs/P1_API.md) §3. Run 5: the web chat streams too ("Stream replies", on by default,
  with Stop and an automatic fallback to `POST /chat`; [`docs/FRONTEND.md`](docs/FRONTEND.md)). Rebuild with
  `cd frontend && npm run build` to get it at `/app`.
- **Voice daemon** (`voice/`): wake word "Hey JARVIS" → speech detection → speech-to-text (Parakeet) → streamed
  reply → speech (Kokoro). It is a separate process with its own environment and models **outside** the repo
  (`~/Desktop/JARVIS-Development/voice-env/` and `voice-models/`), and it talks to the backend only over loopback.
  Saving a voice conversation still needs an explicit Yes (spoken, from a short allowlist, or in the web
  interface); the default is No. **No audio is ever stored.**
- **Microphone:** never opened so far. D7 is approved in principle; the Product Owner runs the guided session
  ([`voice/LIVE_EVAL.md`](voice/LIVE_EVAL.md): `voice/live_setup.sh` installs the pinned library, then the live
  evaluation with `JARVIS_VOICE_ALLOW_MICROPHONE=1`). The always-on daemon is not connected to the microphone yet.
- **Voice status in the web interface:** set `JARVIS_VOICE_ENABLED=true` to turn on the `/voice/*` routes. The
  status panel then shows a Voice section and the top bar a microphone indicator with Stop listening. Demo without a
  daemon: `/app/?mock=1&voice=listening`.
- **Agent** (`backend/agent/`): rules-first intent routing, a tool registry with risk tiers, confirmations and an
  append-only audit log (argument digests only). The tools are time and date, status, capabilities, opening an
  allowlisted app, and searching and reading text files in **approved folders, of which there are none by default**
  (this Mac: `~/JARVIS-Files` only, via `JARVIS_AGENT_CONFIG_FILE`). There is no shell, no AppleScript and no tool
  above Tier 2. Run 5: the voice daemon asks it first through the token-protected `POST /voice/agent`; the web page
  cannot call tools. LLM routing is off (`JARVIS_AGENT_LLM_ROUTING`).
- Docs: [`docs/VOICE.md`](docs/VOICE.md), [`docs/TOOLS.md`](docs/TOOLS.md), decisions in
  [`docs/DECISIONS.md`](docs/DECISIONS.md) ("Run 4", "Run 5").
- Voice tests run in the voice environment:
  `~/Desktop/JARVIS-Development/voice-env/bin/python -m pytest -p no:cacheprovider voice/tests`
  (add `-m "not models"` to skip the real-model tests).

## Known limitations

- **Unsaved chats are lost** on a crash, restart, shutdown or idle timeout. This is by design.
- **Power loss:** JARVIS uses `fsync`, which on macOS doesn't flush the drive's own write cache
  (`F_FULLFSYNC` would). A save is durable unless the power fails at that moment.
- **Not verified with Ollama:** whether `shift: false` is honoured exactly at the context limit
  (A5), and what Ollama's own server log contains (A7: the log file was not where expected).
  JARVIS never sends prompts to Ollama's log on purpose, but Ollama's logging is outside its control.
- **On `main` the web chat does not stream** (streaming is on the `voice` branch, Run 5).
- **Voice is untested with a real microphone and room:** all voice numbers come from synthetic audio files.
- **No memories screen** in the web interface yet (API only).
- The web interface is tested in jsdom (and over HTTP), not yet in a real browser or with a
  screen reader.
- Only one JARVIS instance can use a database at a time (an instance lock enforces it).

## Security controls

- **Localhost only.** The server binds to loopback only; Ollama must be on loopback too.
- **Host-header allowlist.** Only `127.0.0.1`, `localhost` and `[::1]` are accepted. This blocks
  DNS-rebinding attacks from web pages.
- **Cross-site writes refused.** Every non-GET request needs no `Origin` or a same-origin one
  (`403 forbidden_origin`); `Sec-Fetch-Site` is checked; no CORS headers are sent. Requests that
  aren't JSON get a 422.
- **Input limits.** Message, body, title and memory sizes are capped. Empty text, control
  characters and invalid Unicode are rejected; unknown fields are rejected.
- **Concurrency caps.** At most `JARVIS_MAX_CONCURRENT_CHATS` replies and `JARVIS_MAX_SESSIONS`
  sessions; one reply at a time per session and per conversation.
- **Safe errors.** No raw exception text, URLs, SQLite messages or Ollama bodies are returned.
  Validation errors don't echo your input back.
- **Private logs.** See [Privacy](#privacy). Query strings are dropped; IDs in paths are logged as `:id`.
- **Web interface.** Served with a strict `Content-Security-Policy` (`'self'` only, no inline
  code), `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. Replies are shown
  as plain text; only the session ID is kept in the browser tab.
- **Storage.** Owner-only file modes, no symlinks, parameterised SQL, integrity checks at start,
  verified backups, crash-safe restore.
- **No proxies.** The Ollama client ignores `HTTP_PROXY`/`ALL_PROXY`.
- **No shell access.** No endpoint runs commands or reads arbitrary files.

The approved security architecture is in `../rc3-work` (`core/permissions.py`,
`docs/SECURITY_POLICY.md`). It is read-only reference material and will be
wired in at P4, with JARVIS's port 8001 passed in from config.

## Project layout

```
backend/
  config.py          settings from environment variables, validated (fails closed)
  main.py            FastAPI app factory, lifespan, error handlers, logging
  middleware.py      request IDs + access log, request-body size limit
  origin_guard.py    refuses cross-site writes
  ollama_service.py  shared Ollama client, fallback, overflow detection, health
  chat_service.py    /chat and /sessions (opt-in sessions, save decision)
  sessions.py        in-memory sessions and idle expiry
  context.py         prompt building (memories, history, budget)
  secret_scanner.py  secret detection and redaction
  api/               /conversations and /memories
  storage/           SQLite, migrations, backup, restore, ACL check
  frontend_app.py    serves frontend/dist at /app
  __main__.py        `python -m backend` entry point and maintenance commands (used by run.sh)
frontend/            React + Vite web interface (build output in frontend/dist, git-ignored)
tests/               pytest suite (unit + live integration)
docs/                user guide, API reference, design and decisions
data/                local data (git-ignored): jarvis.db, backups/
run.sh               start script with safety checks
```

## Roadmap

| Phase | Scope |
|---|---|
| **P0** | Harden the chat backend: config, validation, errors, health, fallback, tests (**done**) |
| **P1** | Opt-in conversation history, explicit memory, web interface (**implemented; live sign-off S14, manual smoke test S15 pending**) |
| P2 | Streaming responses (**branch `voice`: endpoint in Run 4, web chat in Run 5**) |
| P3 | Dashboard (a basic web interface was delivered early, in P1; still to come: e.g. a memories screen) |
| P4 | Wire in rc3 `permissions.py`: confirmation flow and audit log |
| P5 | macOS automation (app allowlist, confirmations). Run 4: Tier 0–2 tools as a library, no AppleScript; Tier 3+ awaits decisions |
| P6 | Voice. Branch `voice`: daemon on files (openWakeWord, Silero VAD, Parakeet/whisper.cpp, Kokoro/`say`), voice tools via `/voice/agent` (Run 5); live microphone session prepared for the Product Owner |
| P7 | End-to-end tests and an install script |
