# JARVIS P1 — Opt-in session API

Status: APPROVED by the Product Owner on 2026-12-04 (decisions D1–D7 approved as written). Not yet implemented.

Origin: Written 4 Dec 2026 from `docs/P1_APPROVED_DESIGN.md` (opt-in requirement, "Opt-in session design, for review before S10", §7 error catalogue and resource shapes) and from `storage/repositories.py::save_session`. Nothing here changes S1–S5. Items marked **[DECISION]** are choices I made where the design is silent; each is listed at the end for approval or change.

## 1. Rules (from the approved requirement, unchanged)
1. A session transcript lives **only in memory**. Nothing reaches SQLite until the user answers **yes**.
2. At the end of every session JARVIS asks: "Would you like to save this conversation?" Default **NO**.
3. A crash, restart, shutdown, idle timeout (`JARVIS_SESSION_IDLE_SECONDS`, default 1800) or no answer **discards** the transcript.
4. The backend enforces consent. The frontend cannot bypass it.
5. A failed save is never reported as success. Saving is one transaction (`save_session`).
6. Only redacted text is ever written (scanner runs per turn before it enters the transcript, and again at save time).
7. Memories are never created from conversations.
8. Every new session returns a `session_id`; the client reuses it for every turn.
9. Streaming is **not** part of this contract (v1 returns the whole reply). Reserved for a later, separately approved change; no field in this contract needs to change for it.

## 2. Session lifecycle
`active` → (`/end`) → `ended` (question asked) → (`/decision`) → gone.
An `active` or `ended` session that is idle longer than the timeout, or still open at shutdown, is discarded without saving. A decided session no longer exists (any later call gets 404).

## 3. Endpoints
All state-changing routes are covered by `OriginGuard` (403 `forbidden_origin`) and P0's body-size, Host and JSON-only rules. Error body shape is the P0 shape `{"detail","code","request_id"}`. Session IDs are 32 hex characters from a CSPRNG and are never logged.

### 3.1 `POST /sessions`
Request: `{}` or `{"conversation_id": "<id>"}` (continue a saved conversation).
Response `201`: 
```json
{"session_id": "b1f0…", "state": "active", "conversation_id": null, "resumed": false,
 "turns": 0, "expires_in_seconds": 1800}
```
With `conversation_id`: `"resumed": true`, `"conversation_id": "<id>"`, `"turns"` = number of saved turns already in it. While that session is open the conversation cannot be renamed or deleted (409 `conversation_busy`).
Errors: 404 `conversation_not_found`; 409 `conversation_incomplete`; 409 `conversation_busy` (already open in another session); 429 `too_many_sessions` **[DECISION D2]**; 422 `invalid_request`; 503 `storage_unavailable`.

**Optional `mode` (Run 7, 2026-12-10).** `{"mode": "voice"}`, alone or with `conversation_id`. It asks for
speakable replies: every turn of that session (`POST /chat` and `POST /chat/stream`) gets one fixed sentence
appended to its system prompt, after the memories block (`VOICE_STYLE` in `backend/context.py`: answer in one to three
short, plain sentences; no markdown, headings, lists, bullet points, tables, code, emojis or links). The voice daemon
always sends it; the web UI never does.
- Absent or `null` = the default behaviour, byte for byte (the Ollama request is identical; tested).
- An enum: any other value (`"VOICE"`, `""`, `1`, `true`, a list …) is 422 `invalid_request`; unknown fields are still 422.
- It is not part of any response: the session view and every reply keep exactly their fields.
- It is never stored: the transcript, `GET /sessions/{id}` and a saved conversation contain only what was said and
  answered. History turns are sent unchanged; only the system prompt carries the style.
- It counts in the prompt budget like the rest of the system prompt (about 70 estimated tokens).

### 3.2 `POST /chat` (P0-compatible, replaces the design §7.4 persistence fields)
Request: `{"message": "...", "session_id": "<id>"?}`.

**Without `session_id`** (amended 2026-12-06, decision recorded in `docs/DECISIONS.md`, Product Owner): a one-shot,
P0-compatible turn. The reply is exactly `{"assistant": "JARVIS", "response": "…", "model": "qwen3:4b"}`, with no
`session_id` and no other field; no session is created and nothing is kept. Saved memories are still part of the
prompt. P0 clients keep working unchanged. The web UI always starts a session first (`POST /sessions`).

**With `session_id`**, response `200`:
```json
{"assistant": "JARVIS", "response": "…", "model": "qwen3:4b",
 "session_id": "b1f0…", "turn": 3, "finish_reason": "stop", "redacted": false,
 "context": {"history_messages": 4, "history_messages_omitted": 0, "memories": 0, "retried": false}}
```
`response` is the model's actual answer; the in-memory transcript keeps the redacted text. `conversation_id`, `user_message_id` and `assistant_message_id` no longer exist because nothing is saved yet.
Errors: 404 `session_not_found`; 409 `session_ended`; 409 `session_busy` (a reply is in progress; `Retry-After: 5`); 409 `session_full` **[DECISION D3]**; 422 `invalid_request` / `message_too_long` / `context_overflow`; 429 `busy`; 502/503/504 (P0 Ollama codes). A failed turn is not added to the transcript.

### 3.3 `GET /sessions/{id}` **[DECISION D4, new]**
Lets the UI restore an unsaved chat after a page reload without saving anything.
`200`: `{"session_id","state","conversation_id","resumed","turns","expires_in_seconds","messages":[{"role","content","redacted"}]}` (redacted text, as held in memory).
Errors: 404 `session_not_found`.

### 3.4 `POST /sessions/{id}/end`
Stops further chat and asks the question.
`200`: `{"session_id","state":"ended","turns":3,"question":"Would you like to save this conversation?","default":"no"}`.
If the session has **zero turns** it is discarded immediately and the reply is `{"session_id","state":"discarded","turns":0,"question":null,"default":"no"}` **[DECISION D5]**.
Calling it again on an `ended` session returns the same question (idempotent). Errors: 404 `session_not_found`; 409 `session_busy` (reply in progress).

### 3.5 `POST /sessions/{id}/decision`
Request: `{"save": true}` or `{"save": false}`. `save` must be a strict JSON boolean; missing, `"yes"`, `1`, `null` etc. ⇒ 422 `invalid_request` and **nothing is saved and the session stays ended**.
- `save:false` ⇒ `200 {"saved": false, "discarded": true}`; the transcript is erased.
- `save:true` ⇒ one `save_session` transaction. New conversation: title = first 60 characters of the redacted first user message. Resumed: turns appended after the conversation's last message. `200 {"saved": true, "conversation_id","message_count","created": true|false}`.
- Failure ⇒ nothing is written and the session stays `ended` so the user can retry or choose no: 503 `storage_unavailable` (`Local storage is unavailable. Nothing was saved.`); 409 `conversation_changed` **[DECISION D6]** (the resumed conversation was modified or deleted since the session started; nothing is saved and the session stays `ended` until the user chooses no or it times out; there is no "save as a new conversation" option in v1).
- A decided session is erased; any further call gets 404 `session_not_found`.
Errors: 404 `session_not_found`; 409 `session_not_ended` (decision before `/end`) **[DECISION D7]**; 422; 503.

### 3.5a `POST /chat/stream` and `POST /sessions/{id}/cancel` (Run 4, exceptions E1 + E3)
Streaming is an additional, sessions-only path; `POST /chat` is unchanged. `POST /chat/stream`
(`{"message","session_id"}`, session required) runs the same checks with the same errors before
streaming Server-Sent Events `start` → `delta`… → exactly one of `done` (the `/chat` session body),
`error` (error shape + `status`) or `cancelled`. The transcript is updated, with the same redaction,
only when the turn completes (`done`); a failure after partial text keeps nothing. A client
disconnect does not stop the turn (it completes and is kept). `POST /sessions/{id}/cancel` (no body
or `{}`) stops a streaming turn in flight: the turn is not kept, the locks are released before the
response, `{"session_id","cancelled":true,"turns"}`; with nothing in flight `"cancelled": false`
(idempotent); a `/chat` turn or a save in progress → 409 `session_busy`. Full reference: P1_API.md §3.

### 3.6 Conversation endpoints (S11, from the approved design §7.6–7.10)
`GET /conversations`, `GET /conversations/{id}`, `PATCH /conversations/{id}`, `DELETE /conversations/{id}`, `GET /conversations/{id}/messages` keep the approved shapes. **`POST /conversations` is removed.** `DELETE` and `PATCH` return 409 `conversation_busy` while a session is open on that conversation. Deleted data remains in backups and pre-restore folders (privacy note, S13).

## 4. New error codes (added to the §7.2 catalogue)
| Status | code | detail |
|---|---|---|
| 404 | `session_not_found` | `Session not found or expired.` |
| 409 | `session_ended` | `This session has ended. Start a new session.` |
| 409 | `session_not_ended` | `End the session before answering the save question.` |
| 409 | `session_busy` | `A reply is still being generated in this session.` (`Retry-After: 5`) |
| 409 | `session_full` | `This session is full. End it and start a new one.` |
| 409 | `conversation_changed` | `This conversation changed since the session started. Nothing was saved.` |
| 429 | `too_many_sessions` | `Too many open sessions. End one first.` |

## 5. Limits and configuration (in `limits.py` / `config.py`)
`JARVIS_SESSION_IDLE_SECONDS` exists (60–86400, default 1800). New **[DECISION D2/D3]**: `JARVIS_MAX_SESSIONS` default 20; `MAX_TURNS_PER_SESSION` default 200 (bounds memory; stored message limit stays 100,000 characters).

## 6. Frontend flow this contract supports
New chat → `POST /chat` (or `POST /sessions` first) → keep `session_id` → "Finish" button or closing the chat calls `/end` → modal "Would you like to save this conversation?" with **No** preselected → `/decision`. Saved conversations appear in the left list (`GET /conversations`), open with `GET /conversations/{id}/messages`, continue with `POST /sessions {"conversation_id"}`, delete with `DELETE /conversations/{id}` after a confirmation. Reload mid-chat → `GET /sessions/{id}`.

## 7. Tests to add (S10–S12)
Strict-boolean decision table; crash/restart/idle/shutdown discard (database digest unchanged); no write before yes; failed save reports failure and leaves the session intact; repeat decision ⇒ 404; chat after end ⇒ 409; concurrent turns ⇒ 409; conversation lock vs rename/delete; resume + `conversation_changed`; origin guard on every new POST; logs never contain the session ID, message text or transcript; session cap and turn cap; P0 client compatibility (`POST /chat {"message"}` still works).

## 8. Decisions needing your approval (defaults shown)
- **D1** Streaming excluded from v1 (you decided).
- **D2** Max 20 open sessions (429 `too_many_sessions`).
- **D3** Max 200 turns per session (409 `session_full`).
- **D4** Add `GET /sessions/{id}` so a page reload does not lose an unsaved chat.
- **D5** A session with zero turns is discarded on `/end` without asking the question.
- **D6** If a resumed conversation changed or was deleted, the save is refused (409) and nothing is written; no "save as new" in v1.
- **D7** A decision before `/end` is refused (409), so the question is always asked first.
