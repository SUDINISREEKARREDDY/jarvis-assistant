# JARVIS (MVP backend)

A local-first personal AI assistant for macOS. It runs entirely on this Mac:
FastAPI backend, Ollama for the language model, and no paid or cloud APIs.

**Status: P0 (hardened chat backend).** Memory, streaming, the dashboard, voice and
macOS automation are planned and not built yet (see [Roadmap](#roadmap)).

## Requirements

- macOS on Apple Silicon (built and tested on a MacBook Air M5 with 16 GB RAM)
- Python 3.11
- [Ollama](https://ollama.com) running locally, with the models:
  ```bash
  ollama pull qwen3:4b      # primary
  ollama pull llama3.2:3b   # fallback
  ```

## Setup

```bash
cd jarvis-mvp
python3.11 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt      # runtime + pytest
# or, for the exact tested environment:  .venv/bin/pip install -r requirements.lock
```

## Run

```bash
./run.sh
```

`run.sh` checks, in this order:
1. The virtualenv exists and uses Python 3.11.
2. The configuration is valid. A non-loopback host, port 8000 or a remote Ollama URL is refused.
3. The port is free.
4. Ollama is reachable. This is only a warning.

It then starts JARVIS at `http://127.0.0.1:8001`. It never installs or downloads anything.

> **Port 8000 belongs to the separate AI Job Automation project.** JARVIS refuses
> to use it.

The original command `uvicorn backend.main:app --host 127.0.0.1 --port 8001`
still works. However, `run.sh` adds the startup checks and turns off uvicorn's
`Server` header and its trust of proxy (`X-Forwarded-*`) headers.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Liveness: `{"assistant": "JARVIS", "status": "online"}` |
| GET | `/health` | Whether Ollama is reachable and which models are installed. Returns 200 for `ok`/`degraded` and 503 for `unavailable`. |
| POST | `/chat` | Body: `{"message": "..."}`. Returns `{"assistant": "JARVIS", "response": "...", "model": "qwen3:4b"}`. |

```bash
curl -s http://127.0.0.1:8001/chat -H 'Content-Type: application/json' -d '{"message":"Hello"}'
curl -s http://127.0.0.1:8001/health
```

Every response has an `X-Request-ID` header. Errors use one shape and never include
internal details:

```json
{"detail": "The local language model service is not reachable. Is Ollama running?",
 "code": "ollama_unavailable", "request_id": "3f9c0a1b2c4d5e6f"}
```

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

To find the full error for a request, search the server log for its `request_id`.

## Configuration

All settings are environment variables. Invalid values stop the server from
starting; they are not silently corrected.

| Variable | Default | Notes |
|---|---|---|
| `JARVIS_HOST` | `127.0.0.1` | Must be a loopback address. |
| `JARVIS_PORT` | `8001` | 8000 is refused. |
| `JARVIS_OLLAMA_URL` | `http://127.0.0.1:11434` | Must be a loopback host, so prompts never leave the Mac. |
| `JARVIS_PRIMARY_MODEL` | `qwen3:4b` | |
| `JARVIS_FALLBACK_MODEL` | `llama3.2:3b` | Set it to empty to disable the fallback. |
| `JARVIS_REQUEST_TIMEOUT` | `180` | Seconds to wait for a model reply. |
| `JARVIS_CONNECT_TIMEOUT` | `5` | Seconds to wait when connecting to Ollama. |
| `JARVIS_HEALTH_TIMEOUT` | `3` | Seconds for the `/health` check. |
| `JARVIS_MAX_MESSAGE_CHARS` | `8000` | Keeps the prompt inside the model's 4096-token context. |
| `JARVIS_MAX_BODY_BYTES` | `131072` | Must be at least 12 × `JARVIS_MAX_MESSAGE_CHARS` + 1024, because an escaped emoji takes 12 bytes of JSON. |
| `JARVIS_MAX_CONCURRENT_CHATS` | `2` | Ollama runs one generation at a time on this Mac, so a small cap stops requests piling up. |
| `JARVIS_ENABLE_DOCS` | `false` | `/docs` loads its JavaScript from a CDN, so it is off by default. |
| `JARVIS_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |

## Tests

```bash
.venv/bin/python -m pytest                      # everything (live tests skip if Ollama is down)
.venv/bin/python -m pytest -m "not integration" # fast unit tests; no Ollama, no network
.venv/bin/python -m pytest -m integration       # real chats with qwen3:4b and llama3.2:3b
```

Unit tests use a fake Ollama and run the app in-process, so they open no ports.

## Security model (P0)

- **Localhost only.** The server binds to loopback only.
- **Host-header allowlist.** Only `127.0.0.1`, `localhost` and `[::1]` are accepted. This blocks DNS-rebinding attacks from web pages.
- **Cross-site POSTs rejected.** Requests that aren't sent as JSON get a 422, so a web page can't quietly submit a chat.
- **Input limits.** Message size and body size are capped. Empty messages, control characters and invalid Unicode are rejected.
- **Concurrency cap.** At most `JARVIS_MAX_CONCURRENT_CHATS` chats run at once.
- **Safe errors.** No raw exception text, URLs or Ollama error bodies are returned. Validation errors do not echo your input back.
- **Logging.** Logs record request ID, status, timing and message *lengths*. Message and answer text are never logged. Query strings are dropped.
- **No proxies.** The Ollama client ignores `HTTP_PROXY`/`ALL_PROXY`, so prompts can't be routed elsewhere.
- **No shell or filesystem access.** P0 has no endpoints for either.

The approved security architecture is in `../rc3-work` (`core/permissions.py`,
`docs/SECURITY_POLICY.md`). It is read-only reference material and will be
wired in at P4, with JARVIS's port 8001 passed in from config.

## Project layout

```
backend/
  config.py          settings from environment variables, validated (fails closed)
  main.py            FastAPI app factory, routes, error handlers, logging
  middleware.py      request IDs + access log, request-body size limit
  ollama_service.py  shared Ollama client, fallback, health, reasoning stripping
  __main__.py        `python -m backend` entry point (used by run.sh)
tests/               pytest suite (unit + live integration)
data/                local data (git-ignored; used from P1)
run.sh               start script with safety checks
```

## Roadmap

| Phase | Scope |
|---|---|
| **P0** | Harden the chat backend: config, validation, errors, health, fallback, tests (**done**) |
| P1 | SQLite conversation history and explicit memory |
| P2 | Streaming responses over WebSocket |
| P3 | React + Vite dashboard |
| P4 | Wire in rc3 `permissions.py`: confirmation flow and audit log |
| P5 | macOS automation (AppleScript, app allowlist, confirmations) |
| P6 | Voice: macOS `say` output and whisper.cpp input |
| P7 | End-to-end tests and an install script |
