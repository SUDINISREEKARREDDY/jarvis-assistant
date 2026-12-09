// Client for the JARVIS backend. Relative URLs only: the page is served by the backend
// (/app) or by the Vite dev server, which proxies these paths to the backend.

export class ApiError extends Error {
  constructor(status, code, detail, retryAfter = null) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.retryAfter = retryAfter;
  }
}

export const NETWORK_ERROR = "network_error";
export const VOICE_ACTIONS = ["stop_listening", "resume", "stop_speaking", "end_conversation"];

async function readJson(res) {
  try {
    return await res.json();
  } catch {
    return null;
  }
}

async function request(fetchImpl, method, path, body) {
  const init = { method, headers: { Accept: "application/json" } };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetchImpl(path, init);
  } catch {
    throw new ApiError(0, NETWORK_ERROR, "JARVIS is not reachable. Is the backend running?");
  }
  if (res.status === 204) return null;
  const data = await readJson(res);
  if (!res.ok) {
    const detail =
      data && typeof data.detail === "string" ? data.detail : `Request failed (HTTP ${res.status}).`;
    const code = data && typeof data.code === "string" ? data.code : `http_${res.status}`;
    throw new ApiError(res.status, code, detail, res.headers.get("Retry-After"));
  }
  return data;
}

export function createApi(fetchImpl = (...args) => fetch(...args)) {
  const call = (method, path, body) => request(fetchImpl, method, path, body);
  return {
    mode: "live",
    async health() {
      // /health answers 503 with a normal report when Ollama is unavailable.
      try {
        return await call("GET", "/health");
      } catch (e) {
        if (e instanceof ApiError && e.status === 503) return { status: "unavailable" };
        throw e;
      }
    },
    createSession: (conversationId = null) =>
      call("POST", "/sessions", conversationId ? { conversation_id: conversationId } : {}),
    getSession: (id) => call("GET", `/sessions/${encodeURIComponent(id)}`),
    chat: (sessionId, message) => call("POST", "/chat", { message, session_id: sessionId }),
    endSession: (id) => call("POST", `/sessions/${encodeURIComponent(id)}/end`),
    decide(id, save) {
      if (typeof save !== "boolean") throw new TypeError("save must be true or false");
      return call("POST", `/sessions/${encodeURIComponent(id)}/decision`, { save });
    },
    listConversations(cursor = null) {
      const q = new URLSearchParams({ limit: "20" });
      if (cursor) q.set("cursor", cursor);
      return call("GET", `/conversations?${q}`);
    },
    listMessages(id, before = null) {
      const q = new URLSearchParams({ limit: "50" });
      if (before) q.set("before", String(before));
      return call("GET", `/conversations/${encodeURIComponent(id)}/messages?${q}`);
    },
    deleteConversation: (id) => call("DELETE", `/conversations/${encodeURIComponent(id)}`),
    // Voice (Run 4): status and four control actions; the page never handles audio or transcripts.
    voiceStatus: () => call("GET", "/voice/status"),
    voiceControl(action) {
      if (!VOICE_ACTIONS.includes(action)) throw new TypeError("unknown voice action");
      return call("POST", "/voice/control", { action });
    },
    voiceEvents(onStatus) {
      if (typeof EventSource === "undefined") return null; // the caller falls back to polling
      const es = new EventSource("/voice/events");
      es.addEventListener("status", (e) => {
        try {
          onStatus(JSON.parse(e.data));
        } catch {
          /* ignore a malformed event */
        }
      });
      return () => es.close();
    },
  };
}
