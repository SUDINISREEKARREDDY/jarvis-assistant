# Proposal: a read-only "Activity" screen (NOT built)

*Run 8, W5 (2026-12-12). A proposal only: no route, screen or protected file was added or changed.*

## Why it was not built
The screen was to be built only if the web interface could already read tool activity. It cannot:

| What exists today | Can the page read it? | Does it show tool activity? |
|---|---|---|
| `data/audit/audit.jsonl` (one line per tool call) | No. It is an owner-only file (0600 in a 0700 folder) and no route serves it | Yes |
| `AuditLog.memory` (the last 1,000 lines since the server started) | No. It stays inside the backend process | Yes |
| `GET /voice/status`, `GET /voice/events` | Yes | No. The fields `tool_name` and `tool_tier` exist, but the daemon does not send them, and there is no history |
| `POST /voice/agent` | No. It needs the daemon's token | Only the reply to one request |

All routes in `backend/` were listed to check this (2026-12-12).

## What you would see
A table, newest first: time, tool name, tier, result ("ok", "refused: not on the list", …), how long it took, and who
confirmed it. Nothing about what was said, which file was read or which app was opened.

## The endpoint
`GET /voice/activity?limit=50`, next to the other page routes in `backend/api/voice.py`. That file is not protected and
is already included, so `backend/main.py` does not change.

```json
{
  "enabled": true,
  "since": "2026-12-12T01:10:00.000+00:00",
  "items": [
    {"t": "2026-12-12T01:22:31.120+00:00", "tool": "get_datetime", "tier": 0,
     "result_code": "ok", "duration_ms": 1, "confirmed_by": "none"}
  ]
}
```

- `limit`: 1–200, default 50; anything else is a 422, as on `/memories`.
- Source: `AuditLog.memory` only, so it covers the time since the server started. `since` says from when. The
  file is not read: that keeps a web request away from the disk and from old history.
- Voice off: `{"enabled": false, "since": null, "items": []}`. Agent not available: 503 `agent_unavailable`.
- `Cache-Control: no-store`. No POST, PATCH or DELETE: the page can never change or clear the log.

## Authentication
The same protection as `GET /voice/status` and `GET /memories`, no more and no less:

- loopback listener only; the Host allowlist stops DNS rebinding;
- no CORS headers, so another website cannot read the answer;
- **no login:** any program running as the same macOS user can call it. Such a program can already read the audit file.
- The daemon's token is not used. The page must never get that token.

Extra step for this route: refuse a request whose `Sec-Fetch-Site` header is `cross-site` or `same-site` (403
`forbidden_origin`). Today's guard checks writes only. Doing this inside the route needs no protected change.

## Privacy limits
1. **Allowlist of fields.** The response model names the six fields above and forbids others. A new audit field
   never appears on the page by accident.
2. **No `args_digest`.** A SHA-256 of a short argument can be guessed: hash the few app names and compare. It is safe
   in an owner-only file but has no use on a screen.
3. **No `request_id` and no `summary`.** A summary may name a person or a file once Tier 3 tools exist.
4. `tool` is shown only if it is a registered tool name, otherwise as `unknown`. A name the model made up is not repeated.
5. Nothing is stored in the browser, and nothing new is logged.

## Tests it would need
Backend (`tests/test_voice_activity.py`):
- exactly the six fields; a planted canary in arguments, summary and an invented tool name never appears;
- newest first; `limit` bounds and the 422; at most 200 items; empty list on a fresh start;
- voice off, agent unavailable;
- foreign Host 400, `Sec-Fetch-Site: cross-site` 403, no CORS header, `no-store` present;
- POST, PATCH and DELETE give 405; calling it writes no audit line and does not open the audit file.

Frontend (`activity.test.jsx`): table, empty, voice-off and error states; a tool name is shown as plain text (HTML stays
text); demo mode `?mock=1` with fixed sample rows; no write call is made; keyboard and layout checks as on the Memories
screen.

Mutation checks: add `args_digest` to the response, drop the `limit` bound, drop the cross-site check, reverse the order.

## Decision needed from the Product Owner
1. Build it? About half a day with tests. It adds one read-only route and no protected change.
2. Only since the last start (recommended), or the whole audit file? The whole file needs paging, a bounded reader and
   a rule for how long lines are kept.
