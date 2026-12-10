# JARVIS web interface (frontend/)

React 19 + Vite 8, plain JavaScript. Served by the backend at `/app` once built.

## Run, build, test

```bash
cd frontend
npm ci --ignore-scripts      # exact versions from package-lock.json; no install scripts
npm run dev                  # http://127.0.0.1:5173/app/  (proxies the API to 127.0.0.1:8001)
npm run build                # writes frontend/dist; the backend serves it at /app
npm test                     # vitest (jsdom + Testing Library)
npm audit --omit=dev         # runtime dependencies only
```

`node_modules/` and `dist/` are ignored by `frontend/.gitignore`; only sources, `package.json`
and `package-lock.json` are committed. Dependencies are limited to: react, react-dom, vite,
@vitejs/plugin-react, vitest, jsdom, @testing-library/react, @testing-library/user-event,
@testing-library/jest-dom (npm adds @testing-library/dom as their peer dependency).

### Dev proxy

`vite.config.js` proxies `/chat /sessions /conversations /memories /health` to
`http://127.0.0.1:8001`, rewriting `Host` (so the backend's Host allowlist accepts it) and
sending `Origin: http://127.0.0.1:8001` (so the OriginGuard sees a same-origin request). All API
URLs in the code are relative.

## Layout

```
frontend/
  index.html, vite.config.js
  src/main.jsx            chooses the live API or demo mode (?mock=1)
  src/App.jsx             state and flows (sessions, save question, saved list, restore)
  src/api.js              fetch client; ApiError {status, code, detail, retryAfter, errors}
  src/mockApi.js          demo mode: same API and error shapes, in memory only
  src/sessionStore.js     session ID in sessionStorage (the only thing stored in the browser)
  src/components/         SavedList, MessageList, AssistantReply, Composer, StatusPanel,
                          SaveDialog, ConfirmDialog, Modal, ArcReactor (decorative ring),
                          MemoriesPanel (Run 7)
  src/styles.css          HUD theme
  src/__tests__/          vitest suites (api, app flows, mockApi, layout)
  src/test/setup.js       per-test teardown: unmount, empty both storages, restore spies
```

## Behaviour that must not regress (tested)

- `/chat` shows "JARVIS is thinking…", then the whole reply; streaming shows thinking only until the first delta.
- **Finish chat** → `POST /sessions/{id}/end` → save dialog with **No preselected**; Enter and
  Escape answer No; the decision is sent as a JSON boolean.
- A failed save is shown as a failure ("nothing was saved") and the dialog stays open.
- Reload: the stored session ID is used with `GET /sessions/{id}`; an expired session is
  reported as discarded.
- Messages are rendered as text nodes only (no `dangerouslySetInnerHTML`, no Markdown).
- `localStorage` is never written; `sessionStorage` holds only `jarvis.session_id`.
- Delete asks for confirmation (Cancel focused) and shows the 409 text when busy.
- Demo mode when the backend is offline.
- The arc-reactor ring is decorative: `aria-hidden`, not focusable, no inline styles, and still
  under `prefers-reduced-motion`.
- The saved-conversations drawer (narrow windows) has `aria-controls`; Escape closes it and
  returns focus to its toggle; Escape inside a dialog answers the dialog only.
- An unmounted App never touches `sessionStorage` (work that finishes after unmount is ignored),
  so one test, or one closed view, can't clear another's session.

## Memories screen (Run 7)

The **Memories** button in the top bar (`aria-pressed`) swaps the centre panel for `MemoriesPanel`; **Back to chat**
swaps it back. The chat, its session and the draft stay as they were (nothing is ended or sent).

- Only the existing API: `GET /memories?limit=50` (all 50 fit in one page; a **Load more** button follows
  `next_cursor` if there ever is one), `POST /memories`, `PATCH /memories/{id}`, `DELETE /memories/{id}`.
  Nothing is created by opening the screen, by chatting or by the model; there are no suggestions.
- Order: as the API returns them, oldest first, which is the order they are put into the prompt. Usage line:
  "N of 50 memories · about T of 768 tokens" from the API's `usage`.
- Add and edit check the backend's rules first (not empty, one line, at most 500 characters; a live `n/500`
  counter). Server errors are shown in plain words: the API's `detail` (secret detected, duplicate, memory full,
  not found), or for a 422 `invalid_request` the field rule from `errors[].msg`. A refused text stays in the box.
- Delete always asks first (`ConfirmDialog`, Cancel focused, Escape = Cancel). A memory deleted elsewhere is
  reported and the list reloaded.
- Edit is inline: the field gets the focus, Escape cancels, focus returns to the item's Edit button.
- Announcements ("Memory added.", "Memory changed.", "Memory deleted.") go to a polite live region. No animation.
- Demo mode (`?mock=1`): `mockApi.js` keeps memories in page memory only, with the same limits, error codes and texts
  (a simple pattern stands in for the secret scanner).
- Tests: `src/__tests__/memories.test.jsx` (15).

## Streaming (Run 5)

- "Stream replies" (checkbox in the chat header) is **on by default**, kept in React state only (per tab; never
  stored). On: `api.chatStream` → `POST /chat/stream` (SSE `start`, `delta`…, then `done` | `error` | `cancelled`).
  Off, or when the stream cannot be set up (network error, non-2xx, not `text/event-stream`, no body): the same
  message goes through `POST /chat`; nothing was received, so nothing is shown twice.
- "JARVIS is thinking…" until the first delta; then the text grows in place (a caret, static under reduced motion).
  The growing message is `aria-hidden`; the `done` body replaces it with a new message, so screen readers announce
  the reply once, on completion.
- **Stop** (shown while streaming) → `POST /sessions/{id}/cancel`; on `cancelled` both messages stay visible, marked
  "not kept", with a notice. The backend did not add the turn.
- `error` event: like a failed `/chat` turn (messages removed, text back in the box, alert); no resend.
- Stream broken mid-reply (`stream_interrupted`): not resent (the backend finishes and keeps the turn); the partial
  text stays, marked, and the alert says to reload to see the chat as JARVIS has it.
- Demo mode streams word by word and supports Stop. Save dialog unchanged (No preselected).
- `frontend/dist` (what `/app` serves) is built by `npm run build`; Run 5 did not rebuild it, so build before a
  manual check of streaming.
- Tests: `src/__tests__/streaming.test.jsx`. `app.test.jsx` / `layout.test.jsx` use an API without `chatStream`, so
  they keep covering the `/chat` path.

## Security constraints for changes

- The backend sends `script-src 'self'; style-src 'self'`: **no inline scripts, no inline
  styles, no `style={…}` props**. Use classes in `styles.css`. The build sets
  `assetsInlineLimit: 0` so nothing is inlined. `tests/test_frontend_static.py` checks the built
  `index.html` when it exists.
- Never render HTML from messages, titles or memories.
- Never store conversation text in the browser.

## Accessibility and theme

Dark HUD theme (cyan accent, amber for warnings, red only for destructive actions), WCAG AA
contrast (values in `styles.css`), visible focus outlines, landmarks (navigation, main, status
aside), `role="log"` for messages, `role="alert"` for errors, modal dialogs with focus trap and
focus return, full keyboard use, and `prefers-reduced-motion` disables animation.

The approved **arc-reactor ring** motif is an inline SVG (`components/ArcReactor.jsx`): a small
one in the header and a larger one in the empty chat. Its segment ring turns slowly (24 s) and
its core glows; both stop under `prefers-reduced-motion`. It is hidden from assistive technology.

**Narrow windows.** Under 1100 px the layout has two columns and the status panel moves below
(collapsed, it shrinks to its toggle). Under 760 px it is one column: the page scrolls, the top
bar stays visible, the chat keeps at least 70 % of the window height, and the saved-conversations
drawer opens from the ☰ toggle (at most half the window high, scrolling inside). Under 420 px the
subtitle is hidden and the chat buttons share the row. Layout rules are checked structurally in
`layout.test.jsx` (jsdom has no layout engine); they have not been checked in a real browser.
