// Run 5 R5: streamed replies in the web page (POST /chat/stream), Stop, fallback to /chat, error and
// interrupted states, announce-on-completion, and the save dialog still defaulting to No.
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import App from "../App.jsx";
import { ApiError, STREAM_INTERRUPTED, StreamSetupError, createApi } from "../api.js";
import { createMockApi } from "../mockApi.js";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function spyApi(overrides = {}) {
  const api = createMockApi({ delayMs: 0 });
  for (const k of Object.keys(api)) if (typeof api[k] === "function") api[k] = vi.fn(api[k]);
  Object.assign(api, overrides);
  return api;
}

// A chatStream the test drives by hand: deltas through ctl.delta(), the outcome through ctl.end/ctl.fail.
function manualStream(api) {
  const ctl = { started: deferred(), outcome: deferred() };
  api.chatStream = vi.fn(async (sid, message, { onDelta }) => {
    ctl.sid = sid;
    ctl.onDelta = onDelta;
    ctl.started.resolve();
    return ctl.outcome.promise;
  });
  ctl.delta = (t) => act(async () => ctl.onDelta(t));
  ctl.end = (v) => act(async () => ctl.outcome.resolve(v));
  ctl.fail = (e) => act(async () => ctl.outcome.reject(e));
  return ctl;
}

const DONE = (text) => ({ assistant: "JARVIS", response: text, model: "demo-model", turn: 1, redacted: false });

async function renderApp(api) {
  const user = userEvent.setup();
  render(<App initialApi={api} makeDemoApi={() => spyApi()} />);
  await waitFor(() => expect(api.health).toHaveBeenCalled());
  return user;
}

async function sendMessage(user, text) {
  await user.click(screen.getByLabelText("Message JARVIS"));
  await user.keyboard(text);
  await user.keyboard("{Enter}");
}

const log = () => screen.getByRole("log", { name: "Messages" });

describe("streamed replies in the page", () => {
  it("shows thinking before the first delta, live text in order, then the final reply replaces it", async () => {
    const api = spyApi();
    const ctl = manualStream(api);
    const user = await renderApp(api);
    await sendMessage(user, "Hello");
    await ctl.started.promise;
    expect(screen.getByText("JARVIS is thinking…")).toBeInTheDocument();
    expect(screen.getByLabelText("Stream replies")).toBeChecked();
    await ctl.delta("Hel");
    expect(screen.queryByText("JARVIS is thinking…")).not.toBeInTheDocument();
    await ctl.delta("lo ");
    await ctl.delta("there");
    const live = screen.getByText("Hello there").closest("article");
    expect(live).toHaveClass("msg-streaming");
    expect(live).toHaveAttribute("aria-hidden", "true"); // not announced while it grows
    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
    await ctl.end(DONE("Hello there, final."));
    const final = await screen.findByText("Hello there, final.");
    expect(final.closest("article")).not.toHaveAttribute("aria-hidden");
    expect(final.closest("article")).not.toHaveClass("msg-streaming");
    expect(screen.queryByText("Hello there")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop" })).not.toBeInTheDocument();
    expect(api.chat).not.toHaveBeenCalled();
    expect(api.chatStream).toHaveBeenCalledWith(ctl.sid, "Hello", expect.any(Object));
    const order = within(log()).getAllByRole("article", { hidden: true }).map((a) => a.textContent);
    expect(order).toEqual(["YouHello", "JARVISHello there, final."]);
  });

  it("Stop cancels the turn: the message and partial reply are marked as not kept", async () => {
    const api = spyApi();
    const ctl = manualStream(api);
    api.cancelTurn = vi.fn(async () => ({ cancelled: true }));
    const user = await renderApp(api);
    await sendMessage(user, "Tell me a long story");
    await ctl.started.promise;
    await ctl.delta("Once upon");
    await user.click(screen.getByRole("button", { name: "Stop" }));
    expect(api.cancelTurn).toHaveBeenCalledWith(ctl.sid);
    expect(screen.getByRole("button", { name: "Stopping…" })).toBeDisabled();
    await ctl.end({ cancelled: true, turns: 0 });
    expect(await screen.findByText(/Reply stopped/)).toBeInTheDocument();
    expect(screen.getByText("Stopped: this partial reply is not kept.")).toBeInTheDocument();
    expect(screen.getByText("Stopped: not part of this chat.")).toBeInTheDocument();
    expect(screen.getByText("Once upon").closest("article")).toHaveClass("msg-discarded");
    expect(screen.queryByRole("button", { name: "Stop" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stopping…" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("Message JARVIS")).not.toBeDisabled();
  });

  it("falls back to POST /chat when the stream cannot be set up", async () => {
    const api = spyApi();
    api.chatStream = vi.fn(async () => {
      throw new StreamSetupError("http_404");
    });
    const user = await renderApp(api);
    await sendMessage(user, "Fallback please");
    expect(await screen.findByText(/Demo reply .* “Fallback please”/)).toBeInTheDocument();
    expect(api.chatStream).toHaveBeenCalledTimes(1);
    expect(api.chat).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("an error event removes the turn, keeps the text and says what failed (no fallback)", async () => {
    const api = spyApi();
    const ctl = manualStream(api);
    const user = await renderApp(api);
    await sendMessage(user, "Will fail");
    await ctl.started.promise;
    await ctl.delta("Partial");
    await ctl.fail(new ApiError(503, "ollama_unavailable", "The model is not available."));
    expect(await screen.findByRole("alert")).toHaveTextContent("The message was not answered: The model is not available.");
    expect(screen.queryByText("Partial")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Message JARVIS")).toHaveValue("Will fail");
    expect(api.chat).not.toHaveBeenCalled();
  });

  it("a broken stream says the reply may be kept and does not resend", async () => {
    const api = spyApi();
    const ctl = manualStream(api);
    const user = await renderApp(api);
    await sendMessage(user, "Unstable");
    await ctl.started.promise;
    await ctl.delta("Half a");
    await ctl.fail(new ApiError(0, STREAM_INTERRUPTED, "interrupted"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/interrupted.*Reload the page/);
    expect(screen.getByText(/Interrupted: the full reply may be in this chat/)).toBeInTheDocument();
    expect(screen.getByText("Unstable")).toBeInTheDocument();
    expect(api.chat).not.toHaveBeenCalled();
  });

  it("with Stream replies off, the page uses POST /chat", async () => {
    const api = spyApi();
    const user = await renderApp(api);
    await user.click(screen.getByLabelText("Stream replies"));
    expect(screen.getByLabelText("Stream replies")).not.toBeChecked();
    await sendMessage(user, "No streaming");
    expect(await screen.findByText(/Demo reply .* “No streaming”/)).toBeInTheDocument();
    expect(api.chatStream).not.toHaveBeenCalled();
    expect(api.chat).toHaveBeenCalledTimes(1);
  });

  it("the setting is in memory only: nothing about it is stored", async () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    const api = spyApi();
    const user = await renderApp(api);
    await user.click(screen.getByLabelText("Stream replies"));
    for (const [key] of setItem.mock.calls) expect(key).toBe("jarvis.session_id");
    setItem.mockRestore();
  });

  it("after a streamed turn, Finish still asks with No preselected", async () => {
    const api = spyApi();
    const user = await renderApp(api);
    await sendMessage(user, "Stream then finish");
    await waitFor(() => expect(screen.getByRole("button", { name: "Finish chat" })).toBeEnabled());
    expect(screen.getByText(/Demo reply .* “Stream then finish”/).closest("article")).not.toHaveClass("msg-streaming");
    expect(api.chatStream).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Finish chat" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText(/No — discard it/)).toBeChecked();
    expect(within(dialog).getByRole("button", { name: "Confirm" })).toHaveFocus();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(api.decide).toHaveBeenCalledWith(expect.any(String), false));
  });
});

describe("demo streaming (?mock=1)", () => {
  it("streams word by word and Stop cancels without keeping the turn", async () => {
    const api = createMockApi({ delayMs: 8 });
    const s = await api.createSession();
    const parts = [];
    const r = await api.chatStream(s.session_id, "hi there", { onDelta: (t) => parts.push(t) });
    expect(parts.length).toBeGreaterThan(3);
    expect(parts.join("")).toBe(r.response);
    const parts2 = [];
    const p = api.chatStream(s.session_id, "again", {
      onDelta: (t) => {
        parts2.push(t);
        if (parts2.length === 2) api.cancelTurn(s.session_id);
      },
    });
    expect(await p).toMatchObject({ cancelled: true, turns: 1 });
    expect((await api.getSession(s.session_id)).messages).toHaveLength(2);
    expect(await api.cancelTurn(s.session_id)).toMatchObject({ cancelled: false });
  });
});

describe("api.chatStream (SSE client)", () => {
  const enc = new TextEncoder();
  function sseResponse(chunks, { status = 200, type = "text/event-stream", breakAfter = false } = {}) {
    const body = new ReadableStream({
      start(c) {
        for (const ch of chunks) c.enqueue(enc.encode(ch));
        if (breakAfter) c.error(new TypeError("network"));
        else c.close();
      },
    });
    return new Response(body, { status, headers: { "Content-Type": type } });
  }
  const ev = (e, d) => `event: ${e}\ndata: ${JSON.stringify(d)}\n\n`;

  it("posts to /chat/stream and delivers deltas in order, split across chunks", async () => {
    const all = ev("start", { turn: 1 }) + ev("delta", { text: "Hel" }) + ev("delta", { text: "lo" }) +
      ev("done", { response: "Hello", turn: 1 });
    const f = vi.fn(async () => sseResponse([all.slice(0, 7), all.slice(7, 40), all.slice(40)]));
    const deltas = [];
    const r = await createApi(f).chatStream("a".repeat(32), "hi", { onDelta: (t) => deltas.push(t) });
    expect(deltas).toEqual(["Hel", "lo"]);
    expect(r).toEqual({ response: "Hello", turn: 1 });
    const [url, init] = f.mock.calls[0];
    expect(url).toBe("/chat/stream");
    expect(JSON.parse(init.body)).toEqual({ message: "hi", session_id: "a".repeat(32) });
  });

  it("reports cancelled, error events and a broken stream distinctly", async () => {
    const sid = "b".repeat(32);
    const one = (r) => createApi(vi.fn(async () => r)).chatStream(sid, "x");
    expect(await one(sseResponse([ev("cancelled", { turn: 3 })]))).toEqual({ cancelled: true, turns: 3 });
    await expect(one(sseResponse([ev("error", { status: 503, code: "ollama_unavailable", detail: "down" })])))
      .rejects.toMatchObject({ status: 503, code: "ollama_unavailable", detail: "down" });
    await expect(one(sseResponse([ev("delta", { text: "a" })], { breakAfter: true })))
      .rejects.toMatchObject({ code: STREAM_INTERRUPTED });
    await expect(one(sseResponse([ev("delta", { text: "a" })])))           // ended without a final event
      .rejects.toMatchObject({ code: STREAM_INTERRUPTED });
  });

  it("setup failures are StreamSetupError (the page then uses /chat)", async () => {
    const sid = "c".repeat(32);
    const cases = [
      vi.fn(async () => {
        throw new TypeError("offline");
      }),
      vi.fn(async () => new Response(JSON.stringify({ code: "busy" }), { status: 503, headers: { "Content-Type": "application/json" } })),
      vi.fn(async () => new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } })),
      vi.fn(async () => sseResponse([ev("done", { response: "x" })], { status: 500 })), // error status wins
    ];
    for (const f of cases) await expect(createApi(f).chatStream(sid, "x")).rejects.toBeInstanceOf(StreamSetupError);
  });

  it("cancelTurn posts to /sessions/{id}/cancel", async () => {
    const f = vi.fn(async () => new Response(JSON.stringify({ cancelled: true }), { status: 200, headers: { "Content-Type": "application/json" } }));
    await createApi(f).cancelTurn("d".repeat(32));
    expect(f.mock.calls[0][0]).toBe(`/sessions/${"d".repeat(32)}/cancel`);
    expect(f.mock.calls[0][1].method).toBe("POST");
  });
});
