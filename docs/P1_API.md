# JARVIS P1 — HTTP API reference (as implemented)

Status: implemented on branch `p1-memory` (M3–M6). Source of truth for the contract:
`docs/P1_SESSION_API.md` (approved, D1–D7) and `docs/P1_APPROVED_DESIGN.md` §7. This page
describes what the code does, including the session-less `/chat` behaviour (§7).

> The README has a summary; this file is the full reference.

## 1. Conventions

- Base URL: `http://127.0.0.1:8001` (only loopback; `JARVIS_HOST`/`JARVIS_PORT`).
- Every response carries `X-Request-ID`. JSON responses use `Content-Type: application/json`.
  `204` responses have no body.
- Request bodies must be JSON objects; unknown fields are rejected (`422 invalid_request`).
  P0's body-size limit (`JARVIS_MAX_BODY_BYTES`, default 128 KiB) applies everywhere.
- IDs in URLs match `^[0-9a-f]{32}$`; anything else is `422 invalid_request` before storage is touched.
- Timestamps: `YYYY-MM-DDTHH:MM:SS.mmmZ` (UTC).
- Text fields are stripped and must not be blank, contain control characters or invalid Unicode.
  Titles (≤ 200 chars) and memories (≤ 500 chars) must be a single line.
- **Cross-site protection (OriginGuard):** every method except GET/HEAD/OPTIONS needs either no
  `Origin` header or exactly `http://127.0.0.1:<port>`, `http://localhost:<port>` or
  `http://[::1]:<port>`. Without `Origin`, `Sec-Fetch-Site` (if sent) must be `same-origin` or
  `none`. `Origin: null`, duplicates and anything else get `403 forbidden_origin`. No CORS headers
  are ever sent.

### Error shape

```json
{"detail": "<fixed text>", "code": "<code>", "request_id": "<16 hex>"}
```

plus `errors: [{loc, msg, type}]` for `invalid_request` and `secret_detected` only. Input values,
SQLite messages, paths and Ollama error bodies are never returned.

| Status | `code` | `detail` | Notes |
|---|---|---|---|
| 422 | `invalid_request` | `Invalid request.` | `errors` list |
| 422 | `message_too_long` | `Message is too long (maximum 8000 characters).` | |
| 422 | `invalid_cursor` | `Invalid pagination cursor.` | |
| 422 | `secret_detected` | `This looks like a secret, so it can't be saved. Secret detection is heuristic and may not catch every secret.` | `errors[0].msg = "matched rule: <rule>"` |
| 422 | `context_overflow` | `This message plus your saved memories is too long for the model's context. Shorten the message or remove some memories.` | |
| 403 | `forbidden_origin` | `Cross-site requests are not allowed.` | |
| 404 | `conversation_not_found` | `Conversation not found.` | |
| 404 | `memory_not_found` | `Memory not found.` | |
| 404 | `session_not_found` | `Session not found or expired.` | also for a repeated decision |
| 409 | `conversation_busy` | `This conversation is busy. Try again when the current reply finishes.` | `Retry-After: 5` |
| 409 | `conversation_incomplete` | `This conversation has an unanswered message from an earlier failure and can't be continued. Delete it, or run: python -m backend --repair-incomplete` | |
| 409 | `conversation_changed` | `This conversation changed since the session started. Nothing was saved.` | |
| 409 | `memory_duplicate` | `An identical memory already exists.` | |
| 409 | `memory_limit_reached` | `Memory is full (50 memories or 768 estimated tokens). Delete or shorten a memory first.` | |
| 409 | `session_ended` | `This session has ended. Start a new session.` | |
| 409 | `session_not_ended` | `End the session before answering the save question.` | |
| 409 | `session_busy` | `A reply is still being generated in this session.` | `Retry-After: 5` |
| 409 | `session_full` | `This session is full. End it and start a new one.` | 200 turns |
| 429 | `busy` | `JARVIS is busy with other requests. Try again shortly.` | `Retry-After: 5` |
| 429 | `too_many_sessions` | `Too many open sessions. End one first.` | `JARVIS_MAX_SESSIONS` |
| 500 | `internal_error` | `Internal server error.` | |
| 503 | `storage_unavailable` | `Local storage is unavailable. Nothing was saved.` | |
| 502/503/504 | P0 Ollama codes | unchanged from P0 | |

## 2. Opt-in storage in one paragraph

A chat lives only in memory, inside a **session**. Nothing is written to disk until the user
finishes the session and explicitly answers **yes** (`{"save": true}`). No, a timeout, an idle
expiry, a crash, a restart or shutdown all discard the transcript. Every turn is redacted
(secret scanner) as it completes; the save re-scans everything and refuses unredacted text.
Memories are only written through `/memories`, never from chat.

## 3. Sessions

### `POST /sessions` → 201

Body `{}` (new chat) or `{"conversation_id": "<32 hex>"}` (continue a saved conversation). Optional
(Run 7): `"mode": "voice"` for short, speakable replies; absent or `null` = default; any other value is 422.
Details: `docs/P1_SESSION_API.md` §3.1.

```json
{"session_id": "…32 hex…", "state": "active", "conversation_id": null, "resumed": false,
 "turns": 0, "expires_in_seconds": 1800}
```

- `turns` counts saved turns of a resumed conversation plus this session's new turns.
- The session ID is a secret capability: it is never logged (also masked in the access log).
- Continuing holds the conversation: while the session is open, PATCH/DELETE of that
  conversation and a second `POST /sessions` for it get `409 conversation_busy`.
- Errors: 404 `conversation_not_found`, 409 `conversation_busy`, 409 `conversation_incomplete`,
  429 `too_many_sessions`, 422, 503.

### `GET /sessions/{id}` → 200

Same fields plus `messages: [{role, content, redacted}]`: this session's **unsaved** turns
(already redacted). Used by the web interface after a reload. A GET does not count as activity
(it does not extend the idle timeout). 404 when expired/unknown.

### `POST /chat` → 200

```json
{"message": "What did I say my code word was?", "session_id": "…"}
```

```json
{"assistant": "JARVIS", "response": "<the model's actual answer>", "model": "qwen3:4b",
 "session_id": "…", "turn": 3, "finish_reason": "stop", "redacted": false,
 "context": {"history_messages": 4, "history_messages_omitted": 0, "memories": 1, "retried": false}}
```

- `response` is the original reply, returned once. The copy kept in the session is redacted;
  `redacted` is true if either the user message or the reply was changed.
- `finish_reason` is `stop` or `length` (the reply hit the 1024-token limit).
- One turn per session at a time (`409 session_busy`); `JARVIS_MAX_CONCURRENT_CHATS` turns in total
  (`429 busy`). A failed turn is not added to the session. If the client disconnects, the turn
  still finishes and is added.
- Errors: 404 `session_not_found`, 409 `session_ended` / `session_busy` / `session_full`,
  422 `invalid_request` / `message_too_long` / `context_overflow`, 429 `busy`,
  502/503/504 (Ollama), 503 `storage_unavailable` (memories could not be read), 500.

**Without `session_id`** (a P0 client): a one-shot turn. The response is exactly P0's
`{"assistant", "response", "model"}`; no session is created and nothing is kept. Saved memories
are still included in the prompt.

### `POST /chat/stream` → 200 `text/event-stream` (Run 4, exception E1)

The same session turn as `POST /chat` with a `session_id`, streamed as Server-Sent Events. Body
`{"message": "…", "session_id": "…"}`; **`session_id` is required** (there is no session-less
streaming). Every check runs before the stream starts and fails as an ordinary JSON error with the
same status, code and body as `/chat`: 422 (validation, `message_too_long`), 413, 403
`forbidden_origin`, 404 `session_not_found`, 409 `session_ended` / `session_full` / `session_busy`
(+`Retry-After: 5`), 429 `busy` (+`Retry-After: 5`). It shares the session's turn lock and the two
chat slots with `/chat`.

Events, in order: `start` `{"session_id", "turn"}`, zero or more `delta` `{"text"}`, then exactly one of:

- `done`: the same body as `/chat` with a session (`assistant`, `response`, `model`, `session_id`,
  `turn`, `finish_reason`, `redacted`, `context`). `response` is the whole reply and is authoritative;
  the deltas are a live view of it (reasoning is never streamed, see below).
- `error`: the usual error shape plus `status`, e.g.
  `{"detail": "The language model returned an error.", "code": "ollama_error", "request_id": "…", "status": 502}`.
- `cancelled`: `{"session_id", "turn"}` after `POST /sessions/{id}/cancel`.

The turn is added to the transcript, with the same redaction, **only on `done`**. Fallback and the
single context-overflow retry happen only before the model has begun its reply; after that an Ollama
error ends the turn with `error` and nothing is kept. A client that disconnects does not stop the
turn: it completes and is added to the transcript (the P1 rule). Logs record lengths and models only.

**Reasoning is held back (Run 6, exception E6).** qwen3 writes its reasoning even with
`"think": false`, usually with no opening `<think>` and a stray `</think>` before the answer. So every
streamed reply is held back until the first `</think>` (everything before it is reasoning and is never
sent) or until the reply ends with `done`. After `</think>` the answer streams as it is generated. A
reply with no `</think>` at all (for example from `llama3.2:3b`) arrives in one burst of deltas just
before `done`. Held text is **dropped** on an `error` or a `cancel`, so a reply that fails or is
cancelled while the model is still reasoning shows no deltas at all. The joined deltas equal `response`
for every reply of the form "[reasoning]`</think>`answer". If the model writes a second stray `</think>`
after answer text was already sent, the deltas can differ, and `response` is authoritative. Cost: for
qwen3 the first delta arrives only after the reasoning (measured in `RUN6_REPORT.md`). "The model has
begun its reply" (the retry and fallback rule above) is decided exactly as before E6: at the first text
that the Run 4 filter would have shown, even though that text is now held back.

### `POST /sessions/{id}/cancel` → 200 (Run 4, exception E3)

No body (or exactly `{}`). Cancels the streaming turn in flight: the Ollama request is closed, the
turn is **not** added to the transcript, and the lock and chat slot are released before this
response is sent; the stream ends with `cancelled` and a later turn works normally.
`{"session_id": "…", "cancelled": true, "turns": 2}`. With nothing in flight it is a no-op,
`"cancelled": false` (idempotent; also after `/end`). A non-streaming `/chat` turn or a save in
progress cannot be cancelled: `409 session_busy`. Errors: 404 `session_not_found`, 422, 403.

### `POST /sessions/{id}/end` → 200

No body (or exactly `{}` as JSON; anything else is 422).

```json
{"session_id": "…", "state": "ended", "turns": 3,
 "question": "Would you like to save this conversation?", "default": "no"}
```

With zero new turns the session is discarded at once: `"state": "discarded", "question": null`.
Repeating `/end` returns the same answer. `409 session_busy` while a reply is running.

### `POST /sessions/{id}/decision` → 200

Body `{"save": true}` or `{"save": false}`: a JSON boolean only (`"yes"`, `1`, `null`, a missing
field or extra fields are `422` and change nothing).

- `false` → `{"saved": false, "discarded": true}`.
- `true` → one transaction writes the conversation (new, or appended to the resumed one) and all
  turns: `{"saved": true, "conversation_id": "…", "message_count": 6, "created": true}`.
- After either answer the session is gone: a repeated decision is `404 session_not_found`.
- `409 session_not_ended` before `/end`; `409 session_busy` while another decision is saving.
- **A failed save is never reported as a success**: `503 storage_unavailable` (or `500` for an
  internal refusal); the session stays `ended`, so the user can try again or answer no.
- `409 conversation_changed` if a resumed conversation was changed or deleted meanwhile.

### Idle expiry

A session that sees no activity (a turn, `/end`, a decision) for `JARVIS_SESSION_IDLE_SECONDS`
(default 1800) is discarded with its transcript and releases its conversation. A session whose
reply is still running is never expired. Shutdown waits for running turns and saves, then
discards every open session.

## 4. Saved conversations

There is **no** `POST /conversations` (conversations are created only by a "yes").

Conversation: `{"id", "title", "created_at", "updated_at", "message_count"}`.
Message: `{"id", "role", "content", "created_at", "model", "finish_reason", "redacted"}`
(user messages have `model` and `finish_reason` null). Stored text is the redacted text.

| Endpoint | Result | Notes |
|---|---|---|
| `GET /conversations?limit=20&cursor=…` | `{"items": [...], "next_cursor": "…" \| null}` | newest `updated_at` first, then `id`; `limit` 1–100 |
| `GET /conversations/{id}` | conversation | works while busy |
| `PATCH /conversations/{id}` `{"title": "…"}` | conversation | same title = no change; secret → 422 `secret_detected`; 409 busy |
| `DELETE /conversations/{id}` | 204 | one transaction; 409 busy; second delete 404 |
| `GET /conversations/{id}/messages?limit=50&before=<id>` | `{"conversation_id", "items", "next_before"}` | newest page first, items ascending |

- Cursors are opaque base64url strings; anything malformed is `422 invalid_cursor`.
- After a delete, a WAL checkpoint runs as a separate job so deleted text leaves the database
  file; its result is only logged and never changes the `204`.

## 5. Memories

Memory: `{"id", "content", "created_at", "updated_at"}`. Limits: 50 memories, 768 estimated
tokens in total, 500 characters each, single line, exact duplicates refused.

| Endpoint | Result | Notes |
|---|---|---|
| `POST /memories` `{"content": "…"}` | 201 + `Location` | 422 / `secret_detected`, 409 `memory_duplicate` / `memory_limit_reached` |
| `GET /memories?limit=50&cursor=…` | `{"items", "next_cursor", "usage": {"count", "max_count", "estimated_tokens", "max_tokens"}}` | oldest first (the prompt order) |
| `GET /memories/{id}` | memory | |
| `PATCH /memories/{id}` `{"content": "…"}` | memory | same checks as POST; same content = no change |
| `DELETE /memories/{id}` | 204 | checkpoint afterwards, like conversations |

Memories never wait for a conversation. A reply already being generated keeps the memories it
started with.

## 6. Unchanged and other endpoints

- `GET /` → `{"assistant": "JARVIS", "status": "online"}` (unchanged).
- `GET /health` → unchanged from P0.
- `GET /app`, `GET /app/<file>` → the built web interface (`frontend/dist`), only if it has been
  built (404 otherwise). GET only. Sent with
  `Content-Security-Policy: default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.
- `/docs` stays off unless `JARVIS_ENABLE_DOCS=true`.

## 7. Session-less `POST /chat` (accepted by the Product Owner, 2026-12-06)

The original contract described `POST /chat` without `session_id` as creating an implicit
session and returning the full session response. The protected P0 test
`tests/test_errors.py::test_missing_primary_falls_back` compares the **whole** response body
with P0's three fields, so that behaviour would break a P0 test that must stay unchanged.
Implemented and accepted instead: a session-less `/chat` is a P0 one-shot turn (P0 fields only,
nothing kept, no session). Sessions start with `POST /sessions`. See `docs/DECISIONS.md`
(decision 1 of 2026-12-06) and `docs/P1_SESSION_API.md` §3.2.
