// Only the session ID is kept in the browser (sessionStorage: this tab only), so a reload
// can ask the backend for the unsaved transcript. Conversation text is never stored here.
const KEY = "jarvis.session_id";
const ID_RE = /^[0-9a-f]{32}$/;

export function loadSessionId() {
  try {
    const id = window.sessionStorage.getItem(KEY);
    return id && ID_RE.test(id) ? id : null;
  } catch {
    return null;
  }
}

export function saveSessionId(id) {
  try {
    window.sessionStorage.setItem(KEY, id);
  } catch {
    /* storage disabled: reload restore is simply unavailable */
  }
}

export function clearSessionId() {
  try {
    window.sessionStorage.removeItem(KEY);
  } catch {
    /* ignore */
  }
}
