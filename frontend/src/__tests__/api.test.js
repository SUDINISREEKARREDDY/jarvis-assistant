import { describe, expect, it, vi } from "vitest";
import { ApiError, NETWORK_ERROR, createApi } from "../api.js";

function fakeFetch(responses) {
  const calls = [];
  const fn = vi.fn(async (url, init) => {
    calls.push({ url, init });
    const r = responses.shift() ?? { status: 200, body: {} };
    if (r.throw) throw r.throw;
    return new Response(r.raw ?? (r.status === 204 ? null : JSON.stringify(r.body)), {
      status: r.status,
      headers: { "Content-Type": "application/json", ...(r.headers || {}) },
    });
  });
  fn.calls = calls;
  return fn;
}

describe("api client", () => {
  it("uses relative URLs and JSON bodies", async () => {
    const f = fakeFetch([]);
    const api = createApi(f);
    await api.createSession();
    await api.createSession("a".repeat(32));
    await api.chat("b".repeat(32), "hi");
    await api.endSession("b".repeat(32));
    await api.listConversations("CUR");
    await api.listMessages("c".repeat(32), 41);
    const urls = f.calls.map((c) => `${c.init.method} ${c.url}`);
    expect(urls).toEqual([
      "POST /sessions",
      "POST /sessions",
      "POST /chat",
      `POST /sessions/${"b".repeat(32)}/end`,
      "GET /conversations?limit=20&cursor=CUR",
      `GET /conversations/${"c".repeat(32)}/messages?limit=50&before=41`,
    ]);
    expect(JSON.parse(f.calls[0].init.body)).toEqual({});
    expect(JSON.parse(f.calls[1].init.body)).toEqual({ conversation_id: "a".repeat(32) });
    expect(JSON.parse(f.calls[2].init.body)).toEqual({ message: "hi", session_id: "b".repeat(32) });
    expect(f.calls[3].init.body).toBeUndefined();
    for (const c of f.calls) expect(c.url.startsWith("/")).toBe(true);
  });

  it("sends the save decision as a strict boolean", async () => {
    const f = fakeFetch([{ status: 200, body: { saved: false, discarded: true } }]);
    const api = createApi(f);
    await api.decide("d".repeat(32), false);
    expect(f.calls[0].init.body).toBe('{"save":false}');
    expect(() => api.decide("d".repeat(32), "yes")).toThrow(TypeError);
    expect(() => api.decide("d".repeat(32), 1)).toThrow(TypeError);
    expect(f).toHaveBeenCalledTimes(1);
  });

  it("turns error bodies into ApiError with code, detail and Retry-After", async () => {
    const f = fakeFetch([
      {
        status: 409,
        body: { detail: "This conversation is busy.", code: "conversation_busy", request_id: "x" },
        headers: { "Retry-After": "5" },
      },
    ]);
    const err = await createApi(f).deleteConversation("e".repeat(32)).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect([err.status, err.code, err.detail, err.retryAfter]).toEqual([409, "conversation_busy", "This conversation is busy.", "5"]);
  });

  it("handles network failures, 204 and non-JSON errors", async () => {
    const f = fakeFetch([
      { throw: new TypeError("Failed to fetch") },
      { status: 204 },
      { status: 502, raw: "<html>bad gateway</html>" },
    ]);
    const api = createApi(f);
    const net = await api.listConversations().catch((e) => e);
    expect(net.code).toBe(NETWORK_ERROR);
    expect(await api.deleteConversation("f".repeat(32))).toBeNull();
    const bad = await api.listConversations().catch((e) => e);
    expect([bad.status, bad.code, bad.detail]).toEqual([502, "http_502", "Request failed (HTTP 502)."]);
    expect(bad.detail).not.toContain("html");
  });

  it("reports an unavailable Ollama from a 503 health answer", async () => {
    const f = fakeFetch([{ status: 503, body: { status: "unavailable" } }]);
    expect(await createApi(f).health()).toEqual({ status: "unavailable" });
  });
});
