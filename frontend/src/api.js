// Client for the JARVIS backend. Relative URLs only: the page is served by the backend
// (/app) or by the Vite dev server, which proxies these paths to the backend.

export class ApiError extends Error {
  constructor(status, code, detail, retryAfter = null, errors = null) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.retryAfter = retryAfter;
    // Run 7: the field messages of a 422 (for example "content must be at most 500 characters"), when given.
    this.errors = Array.isArray(errors) ? errors.filter((e) => e && typeof e.msg === "string") : [];
  }
}

export const NETWORK_ERROR = "network_error";
export const STREAM_INTERRUPTED = "stream_interrupted";

// The stream could not be set up (no response, an error status, not an event stream, no body). Nothing was
// received, so the page may send the same message through POST /chat instead.
export class StreamSetupError extends Error {
  constructor(reason) {
    super(`stream setup failed: ${reason}`);
    this.name = "StreamSetupError";
    this.reason = reason;
  }
}

// Parses Server-Sent Events from a fetch body: calls onEvent(event, data) for each complete event.
async function readSse(body, onEvent) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true }).replace(/\r\n?/g, "\n");
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      let event = "message";
      const data = [];
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
      }
      if (data.length === 0) continue;
      let parsed;
      try {
        parsed = JSON.parse(data.join("\n"));
      } catch {
        continue; // a malformed event is ignored
      }
      if (onEvent(event, parsed) === false) {
        reader.cancel().catch(() => {});
        return;
      }
    }
  }
}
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
    throw new ApiError(res.status, code, detail, res.headers.get("Retry-After"), data && data.errors);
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
    // Run 5: one session turn streamed. Resolves with the `done` body (same as /chat) or {cancelled: true};
    // rejects with ApiError for an `error` event or a broken stream, or StreamSetupError before any event.
    async chatStream(sessionId, message, { onStart, onDelta } = {}) {
      let res;
      try {
        res = await fetchImpl("/chat/stream", {
          method: "POST",
          headers: { Accept: "text/event-stream", "Content-Type": "application/json" },
          body: JSON.stringify({ message, session_id: sessionId }),
        });
      } catch {
        throw new StreamSetupError("network");
      }
      const type = res.headers.get("Content-Type") || "";
      if (!res.ok) throw new StreamSetupError(`http_${res.status}`);
      if (!type.startsWith("text/event-stream") || !res.body) throw new StreamSetupError("not_a_stream");
      let outcome = null;
      try {
        await readSse(res.body, (event, data) => {
          if (event === "start") onStart?.(data);
          else if (event === "delta" && typeof data.text === "string") onDelta?.(data.text);
          else if (event === "done") outcome = { done: data };
          else if (event === "cancelled") outcome = { cancelled: data };
          else if (event === "error") outcome = { error: data };
          return outcome === null;
        });
      } catch {
        /* the connection broke: reported below */
      }
      if (outcome?.done) return outcome.done;
      if (outcome?.cancelled) return { cancelled: true, turns: outcome.cancelled.turn };
      if (outcome?.error) {
        const e = outcome.error;
        throw new ApiError(e.status || 0, e.code || "stream_error", e.detail || "The reply failed.", null);
      }
      throw new ApiError(0, STREAM_INTERRUPTED, "The connection to JARVIS was interrupted while it was replying.");
    },
    cancelTurn: (id) => call("POST", `/sessions/${encodeURIComponent(id)}/cancel`),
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
    // Memories (Run 7): only ever written by an explicit action of the user on the Memories screen.
    listMemories(cursor = null) {
      const q = new URLSearchParams({ limit: "50" });
      if (cursor) q.set("cursor", cursor);
      return call("GET", `/memories?${q}`);
    },
    createMemory: (content) => call("POST", "/memories", { content }),
    updateMemory: (id, content) => call("PATCH", `/memories/${encodeURIComponent(id)}`, { content }),
    deleteMemory: (id) => call("DELETE", `/memories/${encodeURIComponent(id)}`),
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
