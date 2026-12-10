# JARVIS — user guide (P1)

JARVIS is a local assistant: it runs on your Mac, talks to the Ollama models installed on your
Mac, and keeps your data on your Mac. This guide covers P1: optional saving of chats, saved
memories, and the web interface.

> The README summarises P1 (setup, configuration, backups, privacy); this guide covers daily use.

## 1. Start it

1. Make sure Ollama is running and has the models (default `qwen3:4b`, fallback `llama3.2:3b`).
2. In the project folder: `./run.sh`
3. Open **http://127.0.0.1:8001/app** in your browser.

The web interface needs a build once (see `docs/FRONTEND.md`, "Build"). Without a build,
`/app` answers "Not Found"; the API still works.

JARVIS listens only on `127.0.0.1` (this Mac). It never sends prompts anywhere else.

## 2. Chatting

- Type in the box at the bottom. **Enter** sends, **Shift+Enter** adds a new line.
- While JARVIS works you see "JARVIS is thinking…", then the reply appears as it is written
  (**Stream replies**, on by default; untick it to get each reply in one piece). **Stop** ends a reply
  early: that message and its partial reply are then not part of the chat and are never saved.
- The right-hand **status panel** shows whether the backend and Ollama are reachable, the model
  that answered, the session state, the number of turns, and the **idle timeout**. Hide it with
  the arrow button.
- Replies and messages are shown as plain text: links, HTML or Markdown are never interpreted.

## 3. Saving is your choice

**Nothing is saved unless you say so.** A chat lives only in JARVIS's memory until you click
**Finish chat**. JARVIS then asks *"Would you like to save this conversation?"*:

- **No** is selected by default. **Enter** or **Esc** answers No; the chat is discarded.
- Choose **Yes — save it on this computer** and **Confirm** to save it.
- If saving fails (for example the disk is full), the dialog says so: *nothing was saved*. You
  can try again or choose No. JARVIS never shows "saved" unless the save really happened.

The chat is also discarded, without asking, when:

- it is idle for 30 minutes (the countdown in the status panel; `JARVIS_SESSION_IDLE_SECONDS`),
- JARVIS stops, restarts or crashes,
- you finish a chat in which nothing new was said.

Reloading the page does **not** lose an unfinished chat: the page asks JARVIS for it again.
(Only the chat's random ID is kept in the browser tab, never the text.)

## 4. Secrets

JARVIS scans every message and reply for things that look like secrets (API keys, tokens,
passwords, private keys, card numbers). The model still sees your message once, for its answer,
and you see the real reply once. Everything JARVIS **keeps**, in memory or on disk, has the
secret replaced, for example `[REDACTED:github_token]`. A note under the message tells you when
this happened. Titles and memories that look like secrets are refused.

Secret detection is heuristic: it can miss a secret. Don't paste secrets you can't afford to
have on this Mac.

## 5. Saved conversations

The left panel lists saved conversations, newest first.

- **Open** one by clicking it. Older messages load with "Load earlier messages".
- **Continue this chat** starts a new session on top of it. JARVIS remembers the saved messages.
  When you finish, the same save question decides whether the *new* messages are added.
- **Delete** asks for confirmation (Cancel is selected first). Deletion is permanent and removes
  the text from the database file. A conversation that is open in a chat can't be deleted until
  that chat is finished ("This conversation is busy").
- **New chat** finishes the current chat first (with the save question) if there is one.

If a saved conversation says it has "an unanswered message from an earlier failure", delete it
or run `.venv/bin/python -m backend --repair-incomplete` (see `docs/S5_RESTORE_AND_RECOVERY.md`).

## 6. Memories

Memories are short facts JARVIS adds to every prompt ("I prefer metric units."). They are only
created, changed or deleted by you: on the **Memories** screen (Run 7) or through the API (`/memories`, see
`docs/P1_API.md`). Chatting never creates one, even if you ask JARVIS to "remember" something, and JARVIS never
suggests one. Limits: 50 memories, about 768 tokens in total, 500 characters each, one line.

On the Memories screen (button **Memories** in the top bar):
- **Add**: type the fact in **New memory** and press **Add memory** (or Enter). The counter shows `n/500`.
- **Edit**: **Edit** on a memory, change it, **Save** (Escape cancels).
- **Delete**: **Delete** on a memory, then confirm **Delete memory** in the dialog. This cannot be undone.
- They are listed oldest first, the order JARVIS reads them in, with how much of the limit is used.
- Text that looks like a secret is refused with "This looks like a secret, so it can't be saved." Nothing is
  saved then; the text stays in the box so you can change it.
- **Back to chat** returns to your chat exactly as you left it.

## 7. Demo mode

Open **http://127.0.0.1:8001/app?mock=1**, or click **Use demo mode** when the page says the
backend is not reachable. Demo mode answers with canned replies, uses no model and stores
nothing anywhere. A "Demo mode" badge is shown.

## 8. Where your data is

- Saved conversations and memories: `data/jarvis.db` in the project folder (`JARVIS_DB_PATH`).
- Backups and restore: `docs/S5_RESTORE_AND_RECOVERY.md` (`--backup-db`, `--check-db`,
  `--restore-backup`, …). Stop JARVIS first.
- Logs never contain your messages, replies, titles, memories, secrets or session IDs: only
  counts, model names, rule names and request IDs.

## 9. Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `JARVIS_HOST` / `JARVIS_PORT` | `127.0.0.1` / `8001` | where JARVIS listens (loopback only) |
| `JARVIS_OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama (must be loopback) |
| `JARVIS_PRIMARY_MODEL` / `JARVIS_FALLBACK_MODEL` | `qwen3:4b` / `llama3.2:3b` | models (for fast voice replies: `qwen3:4b-instruct-2507-q4_K_M`, see `docs/VOICE.md` §10) |
| `JARVIS_DB_PATH` | `data/jarvis.db` | database file |
| `JARVIS_SESSION_IDLE_SECONDS` | `1800` (60–86400) | idle timeout of an unsaved chat |
| `JARVIS_MAX_SESSIONS` | `20` (1–200) | open chats at once |
| `JARVIS_MAX_CONCURRENT_CHATS` | `2` (1–16) | replies generated at once |
| `JARVIS_MAX_MESSAGE_CHARS` | `8000` | longest message |
| `JARVIS_REQUEST_TIMEOUT` | `180` s | longest wait for a reply |
| `JARVIS_BACKUP_KEEP` / `JARVIS_MAX_BACKUP_BYTES` | `5` / 256 MiB | backups |
| `JARVIS_ENABLE_DOCS` | `false` | interactive API docs at `/docs` |
| `JARVIS_LOG_LEVEL` | `INFO` | log detail |

Voice (optional, developer preview): `JARVIS_VOICE_ENABLED=true` turns on the voice routes and the Voice panel;
`JARVIS_AGENT_CONFIG_FILE=<absolute path>` sets the folders and apps voice tools may use (see `docs/TOOLS.md`;
on this Mac: `~/JARVIS-Files` only). The voice daemon cannot use the microphone yet; see `docs/VOICE.md`.

## 10. Troubleshooting

| You see | Meaning / what to do |
|---|---|
| "JARVIS's backend is not reachable" | Start it with `./run.sh`; then Retry. |
| Backend: "Ollama unavailable" | Start Ollama; check the models are installed. |
| "JARVIS is busy with other requests" | Two replies are already running; wait a moment. |
| "This chat expired…" | It was idle too long or JARVIS restarted; it was discarded. |
| "Local storage is unavailable. Nothing was saved." | Disk full or the database is locked by another program; free space / close it, then try again. |
| "This message plus your saved memories is too long…" | Shorten the message or delete memories. |
| "Too many open sessions" | Finish other open chats (other tabs) first. |
| "The connection to JARVIS was interrupted while it was replying" | Reload the page: the chat is restored as JARVIS kept it. |
