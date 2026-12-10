// Demo mode: an in-memory stand-in for the backend with the same API and error shapes.
// Nothing leaves the page and nothing is stored (not even in the browser).
import { ApiError } from "./api.js";

const IDLE_SECONDS = 1800;
const hex = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
const iso = (ms) => new Date(ms).toISOString();
const fail = (status, code, detail) => {
  throw new ApiError(status, code, detail, null);
};
const notFound = () => fail(404, "session_not_found", "Session not found or expired.");
const titleFrom = (text) => {
  const t = text.replace(/\s+/g, " ").trim();
  return t.length > 60 ? `${t.slice(0, 60)}…` : t;
};

export const DEMO_VOICE_STATES = [
  "muted", "standby", "wake_detected", "listening", "endpointing", "transcribing", "thinking", "speaking",
  "follow_up", "awaiting_confirmation", "error",
];

function demoVoiceStatus(state) {
  return {
    state,
    mic_open: state !== "muted",
    speaking: state === "speaking",
    echo_mode: "headphones",
    wake_engine: "openwakeword",
    wake_threshold: 0.5,
    stt_engine: "parakeet",
    tts_engine: "kokoro",
    tts_voice: "af_heart",
    error: state === "error" ? "ollama_unavailable" : null,
    awaiting: state === "awaiting_confirmation" ? "save" : null,
    seq: 1,
  };
}

// Demo memories (Run 7): the same limits and error texts as the backend (backend/errors.py, backend/limits.py).
export const MEMORY_MAX_CHARS = 500;
const MEMORY_MAX_COUNT = 50;
const MEMORY_MAX_TOKENS = 768;
const DEMO_SECRET = /(ghp_|github_pat_|sk-ant-|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY|(password|passwd|secret|token|api[_-]?key)\s*[:=])/i;
const estimateTokens = (text) => {
  let ascii = 0;
  let other = 0;
  for (const ch of text) {
    const cp = ch.codePointAt(0);
    if (cp < 128) ascii += 1;
    else other += new TextEncoder().encode(ch).length;
  }
  return Math.floor((ascii + 2) / 3) + other;
};

export function createMockApi({ delayMs = 400, now = () => Date.now(), voiceState = "standby" } = {}) {
  let voice = DEMO_VOICE_STATES.includes(voiceState) ? voiceState : voiceState === "offline" ? "offline" : "standby";
  const sessions = new Map();
  const conversations = new Map();
  const memories = []; // oldest first, like the backend (the order JARVIS reads them in)
  let nextMessageId = 1;
  const wait = () => new Promise((r) => setTimeout(r, delayMs));

  const view = (s) => ({
    session_id: s.id,
    state: s.state,
    conversation_id: s.conversationId,
    resumed: s.conversationId !== null,
    turns: s.baseTurns + s.turns.length,
    expires_in_seconds: IDLE_SECONDS,
  });
  const get = (id) => sessions.get(id) || notFound();

  async function decideNow(id, save) {
    const s = get(id);
    if (s.state !== "ended") fail(409, "session_not_ended", "End the session before answering the save question.");
    sessions.delete(id);
    if (!save) return { saved: false, discarded: true };
    const created = s.conversationId === null;
    const cid = s.conversationId || hex();
    const c = conversations.get(cid) || {
      id: cid,
      title: titleFrom(s.turns[0].user),
      created_at: now(),
      messages: [],
    };
    for (const t of s.turns) {
      c.messages.push({ id: nextMessageId++, role: "user", content: t.user, created_at: t.at, model: null, finish_reason: null, redacted: false });
      c.messages.push({ id: nextMessageId++, role: "assistant", content: t.assistant, created_at: t.at, model: "demo-model", finish_reason: "stop", redacted: false });
    }
    c.updated_at = now();
    conversations.set(cid, c);
    return { saved: true, conversation_id: cid, message_count: c.messages.length, created };
  }

  const api = {
    mode: "demo",
    async health() {
      return { status: "ok", ollama: "demo", models: { primary: { name: "demo-model", installed: true } } };
    },
    async createSession(conversationId = null) {
      let baseTurns = 0;
      if (conversationId) {
        const c = conversations.get(conversationId);
        if (!c) fail(404, "conversation_not_found", "Conversation not found.");
        if ([...sessions.values()].some((s) => s.conversationId === conversationId))
          fail(409, "conversation_busy", "This conversation is busy. Try again when the current reply finishes.");
        baseTurns = c.messages.length / 2;
      }
      const s = { id: hex(), state: "active", conversationId, baseTurns, turns: [] };
      sessions.set(s.id, s);
      return view(s);
    },
    async getSession(id) {
      const s = get(id);
      return {
        ...view(s),
        messages: s.turns.flatMap((t) => [
          { role: "user", content: t.user, redacted: false },
          { role: "assistant", content: t.assistant, redacted: false },
        ]),
      };
    },
    async chat(sessionId, message) {
      const s = get(sessionId);
      if (s.state !== "active") fail(409, "session_ended", "This session has ended. Start a new session.");
      await wait();
      const reply = `Demo reply (no model is running): you said “${message}”.`;
      s.turns.push({ user: message, assistant: reply, at: now() });
      return {
        assistant: "JARVIS",
        response: reply,
        model: "demo-model",
        session_id: s.id,
        turn: s.baseTurns + s.turns.length,
        finish_reason: "stop",
        redacted: false,
        context: { history_messages: 0, history_messages_omitted: 0, memories: 0, retried: false },
      };
    },
    // Simulated streaming (?mock=1): the same reply, word by word; Stop works through cancelTurn.
    async chatStream(sessionId, message, { onStart, onDelta } = {}) {
      const s = get(sessionId);
      if (s.state !== "active") fail(409, "session_ended", "This session has ended. Start a new session.");
      if (s.streaming) fail(409, "session_busy", "This session is busy with another reply.");
      s.streaming = { cancelled: false };
      try {
        const reply = `Demo reply (no model is running): you said “${message}”.`;
        onStart?.({ session_id: s.id, turn: s.baseTurns + s.turns.length + 1 });
        await wait();
        const parts = reply.match(/\S+\s*/g) || [reply];
        for (const part of parts) {
          if (s.streaming.cancelled) return { cancelled: true, turns: s.baseTurns + s.turns.length };
          onDelta?.(part);
          await new Promise((r) => setTimeout(r, Math.round(delayMs / 8)));
        }
        if (s.streaming.cancelled) return { cancelled: true, turns: s.baseTurns + s.turns.length };
        s.turns.push({ user: message, assistant: reply, at: now() });
        return {
          assistant: "JARVIS",
          response: reply,
          model: "demo-model",
          session_id: s.id,
          turn: s.baseTurns + s.turns.length,
          finish_reason: "stop",
          redacted: false,
          context: { history_messages: 0, history_messages_omitted: 0, memories: 0, retried: false },
        };
      } finally {
        s.streaming = null;
      }
    },
    async cancelTurn(id) {
      const s = get(id);
      const live = Boolean(s.streaming);
      if (live) s.streaming.cancelled = true;
      return { session_id: id, cancelled: live, turns: s.baseTurns + s.turns.length };
    },
    async endSession(id) {
      const s = get(id);
      if (s.turns.length === 0) {
        sessions.delete(id);
        return { session_id: id, state: "discarded", turns: s.baseTurns, question: null, default: "no" };
      }
      s.state = "ended";
      return {
        session_id: id,
        state: "ended",
        turns: s.baseTurns + s.turns.length,
        question: "Would you like to save this conversation?",
        default: "no",
      };
    },
    decide(id, save) {
      // Like the real client: a non-boolean is a programming error, thrown before any request.
      if (typeof save !== "boolean") throw new TypeError("save must be true or false");
      return decideNow(id, save);
    },
    async listConversations() {
      const items = [...conversations.values()]
        .sort((a, b) => b.updated_at - a.updated_at)
        .map((c) => ({
          id: c.id,
          title: c.title,
          created_at: iso(c.created_at),
          updated_at: iso(c.updated_at),
          message_count: c.messages.length,
        }));
      return { items, next_cursor: null };
    },
    async listMessages(id) {
      const c = conversations.get(id) || fail(404, "conversation_not_found", "Conversation not found.");
      return {
        conversation_id: id,
        items: c.messages.map((m) => ({ ...m, created_at: iso(m.created_at) })),
        next_before: null,
      };
    },
    async deleteConversation(id) {
      if (!conversations.has(id)) fail(404, "conversation_not_found", "Conversation not found.");
      if ([...sessions.values()].some((s) => s.conversationId === id))
        fail(409, "conversation_busy", "This conversation is busy. Try again when the current reply finishes.");
      conversations.delete(id);
      return null;
    },
  };
  const memoryJson = (m) => ({ id: m.id, content: m.content, created_at: iso(m.created_at), updated_at: iso(m.updated_at) });
  const memoryUsage = (list = memories) => ({
    count: list.length,
    max_count: MEMORY_MAX_COUNT,
    estimated_tokens: list.reduce((n, m) => n + estimateTokens(`- ${m.content}`) + 1, 0),
    max_tokens: MEMORY_MAX_TOKENS,
  });
  const checkMemory = (content, selfId = null) => {
    if (typeof content !== "string") fail(422, "invalid_request", "Invalid request.");
    const text = content.trim();
    const field = (msg) => {
      throw new ApiError(422, "invalid_request", "Invalid request.", null, [
        { loc: ["body", "content"], msg: `Value error, content ${msg}`, type: "value_error" },
      ]);
    };
    if (!text) field("must not be empty");
    if (/[\t\n\r]/.test(text)) field("must be a single line");
    if (text.length > MEMORY_MAX_CHARS) field(`must be at most ${MEMORY_MAX_CHARS} characters`);
    if (DEMO_SECRET.test(text))
      fail(422, "secret_detected", "This looks like a secret, so it can't be saved. Secret detection is heuristic and may not catch every secret.");
    if (memories.some((m) => m.id !== selfId && m.content === text))
      fail(409, "memory_duplicate", "An identical memory already exists.");
    return text;
  };
  const memoryLimit = () =>
    fail(409, "memory_limit_reached", "Memory is full (50 memories or 768 estimated tokens). Delete or shorten a memory first.");
  const findMemory = (id) => memories.find((m) => m.id === id) || fail(404, "memory_not_found", "Memory not found.");
  api.listMemories = async () => ({ items: memories.map(memoryJson), next_cursor: null, usage: memoryUsage() });
  api.createMemory = async (content) => {
    const text = checkMemory(content);
    const next = [...memories, { content: text }];
    if (next.length > MEMORY_MAX_COUNT || memoryUsage(next).estimated_tokens > MEMORY_MAX_TOKENS) memoryLimit();
    const m = { id: hex(), content: text, created_at: now(), updated_at: now() };
    memories.push(m);
    return memoryJson(m);
  };
  api.updateMemory = async (id, content) => {
    const m = findMemory(id);
    const text = checkMemory(content, id);
    if (text === m.content) return memoryJson(m);
    const next = memories.map((x) => (x.id === id ? { content: text } : x));
    if (memoryUsage(next).estimated_tokens > MEMORY_MAX_TOKENS) memoryLimit();
    m.content = text;
    m.updated_at = now();
    return memoryJson(m);
  };
  api.deleteMemory = async (id) => {
    const m = findMemory(id);
    memories.splice(memories.indexOf(m), 1);
    return null;
  };
  // Demo voice: a simulated daemon (?mock=1&voice=<state> picks the starting state; "offline" too).
  api.voiceStatus = async () =>
    voice === "offline"
      ? { enabled: true, daemon: "offline", heartbeat_age_s: 12.0, status: null }
      : { enabled: true, daemon: "online", heartbeat_age_s: 0.4, status: demoVoiceStatus(voice) };
  api.voiceControl = async (action) => {
    if (voice === "offline") fail(409, "voice_offline", "The voice daemon is not running.");
    if (action === "stop_listening") voice = "muted";
    else if (action === "resume") voice = voice === "muted" ? "standby" : voice;
    else if (action === "stop_speaking") voice = ["speaking", "thinking"].includes(voice) ? "standby" : voice;
    else if (action === "end_conversation") voice = voice === "muted" ? voice : "standby";
    else fail(422, "invalid_request", "Invalid request.");
    return { queued: true, action };
  };
  api.voiceEvents = null;
  return api;
}
