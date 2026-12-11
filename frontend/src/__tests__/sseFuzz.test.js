// Seeded fuzzing of the browser's event-stream reader (Run 8, W3): random text (including U+2028, U+0085, emoji and
// "\n\n" inside the JSON), random byte chunks, comments and unknown events; then damaged streams.
// The long run: SSE_FUZZ_CASES=20000 npx vitest run src/__tests__/sseFuzz.test.js
import { expect, test } from "vitest";
import { createApi } from "../api.js";

const CASES = Number(globalThis.process?.env?.SSE_FUZZ_CASES) || 600;

function rng(seed) {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const PIECES = ["hello ", "\n\n", "data: x", "event: done", " ", " ", "\u0085", "İ", "😀", "é", "\r\n", '"', "\\", "{}", "<think>"];
const pick = (r, list) => list[Math.floor(r() * list.length)];
const some = (r, max, f) => Array.from({ length: Math.floor(r() * (max + 1)) }, f);

function response(bytes, r) {
  let at = 0;
  return {
    ok: true,
    status: 200,
    headers: new Headers({ "Content-Type": "text/event-stream" }),
    body: new ReadableStream({
      pull(c) {
        if (at >= bytes.length) return c.close();
        const n = 1 + Math.floor(r() * 40);
        c.enqueue(bytes.slice(at, at + n));
        at += n;
      },
    }),
  };
}

test(`the event-stream reader survives ${CASES} random streams`, async () => {
  const seen = { done: 0, cancelled: 0, error: 0, damaged: 0 };
  for (let seed = 1; seed <= CASES; seed++) {
    const r = rng(seed * 7919);
    const deltas = some(r, 8, () => some(r, 4, () => pick(r, PIECES)).join(""));
    const end = pick(r, ["done", "done", "cancelled", "error"]);
    const final = { done: { response: deltas.join(""), turn: 1 }, cancelled: { turn: 3 }, error: { status: 502, code: "ollama_error", detail: "x" } }[end];
    let text = `event: start\ndata: {"turn":1}\n\n`;
    for (const d of deltas) {
      if (r() < 0.1) text += pick(r, [": ping\n\n", "event: later\ndata: 1\n\n", "event: delta\ndata: {oops\n\n"]);
      text += `event: delta\ndata: ${JSON.stringify({ text: d })}\n\n`;
    }
    text += `event: ${end}\ndata: ${JSON.stringify(final)}\n\n`;
    let bytes = new TextEncoder().encode(text);
    const damaged = r() < 0.25;
    if (damaged) bytes = bytes.slice(0, Math.floor(r() * bytes.length)); // the connection broke
    const got = [];
    const api = createApi(async () => response(bytes, r));
    const p = api.chatStream("s1", "hi", { onDelta: (t) => got.push(t) });
    const out = await p.then((v) => ({ v }), (e) => ({ e }));
    if (damaged) {
      seen.damaged++;
      expect(out.e?.code, `seed ${seed}`).toBe("stream_interrupted");
      expect(deltas.slice(0, got.length), `seed ${seed}`).toEqual(got); // whole pieces, in order, nothing invented
      continue;
    }
    seen[end]++;
    expect(got, `seed ${seed}`).toEqual(deltas);
    if (end === "done") expect(out.v).toEqual(final);
    else if (end === "cancelled") expect(out.v).toEqual({ cancelled: true, turns: 3 });
    else expect(out.e).toMatchObject({ status: 502, code: "ollama_error" });
  }
  for (const k of Object.keys(seen)) expect(seen[k], k).toBeGreaterThan(CASES / 20);
}, 120_000);
