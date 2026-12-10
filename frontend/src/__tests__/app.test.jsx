import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App.jsx";
import { ApiError, NETWORK_ERROR } from "../api.js";
import { createMockApi } from "../mockApi.js";

const KEY = "jarvis.session_id";

function spyApi(overrides = {}, mode = "demo") {
  const api = createMockApi({ delayMs: 0 });
  // These tests cover the POST /chat path (an API without streaming: the same path the page uses when
  // "Stream replies" is off or the stream cannot be set up). Streaming: streaming.test.jsx.
  delete api.chatStream;
  delete api.cancelTurn;
  for (const k of Object.keys(api)) if (typeof api[k] === "function") api[k] = vi.fn(api[k]);
  Object.assign(api, overrides);
  api.mode = mode;
  return api;
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function renderApp(api) {
  const user = userEvent.setup();
  render(<App initialApi={api} makeDemoApi={() => spyApi()} />);
  await waitFor(() => expect(api.health).toHaveBeenCalled());
  return user;
}

async function sendMessage(user, text) {
  const box = screen.getByLabelText("Message JARVIS");
  await user.click(box);
  await user.keyboard(text.replace(/[{[]/g, (c) => c + c));
  await user.keyboard("{Enter}");
}

let setItem;
beforeEach(() => {
  setItem = vi.spyOn(Storage.prototype, "setItem");
});

describe("chatting", () => {
  it("shows a thinking indicator, then the whole reply", async () => {
    const reply = deferred();
    const api = spyApi();
    const realChat = api.chat;
    api.chat = vi.fn(async (...a) => {
      await reply.promise;
      return realChat(...a);
    });
    const user = await renderApp(api);
    await sendMessage(user, "Hello there");
    expect(await screen.findByText("JARVIS is thinking…")).toBeInTheDocument();
    expect(screen.getByText("Hello there")).toBeInTheDocument();
    await act(async () => reply.resolve());
    expect(await screen.findByText(/Demo reply .* “Hello there”/)).toBeInTheDocument();
    expect(screen.queryByText("JARVIS is thinking…")).not.toBeInTheDocument();
    expect(api.createSession).toHaveBeenCalledTimes(1);
    expect(api.createSession).toHaveBeenCalledWith();
    const sid = api.chat.mock.calls[0][0];
    expect(api.chat).toHaveBeenCalledWith(sid, "Hello there");
  });

  it("keeps only the session id in sessionStorage and nothing in localStorage", async () => {
    const api = spyApi({}, "live");
    const user = await renderApp(api);
    await sendMessage(user, "secret plans");
    await screen.findByText(/Demo reply/);
    const sid = api.chat.mock.calls[0][0];
    expect(window.sessionStorage.getItem(KEY)).toBe(sid);
    expect(window.localStorage.length).toBe(0);
    for (const [key, value] of setItem.mock.calls) {
      expect(key).toBe(KEY);
      expect(value).not.toContain("secret plans");
    }
  });

  it("renders messages as plain text only", async () => {
    const api = spyApi();
    const user = await renderApp(api);
    const evil = '<b>bold</b><img src=x onerror="alert(1)">';
    await sendMessage(user, evil);
    await screen.findByText(/Demo reply/);
    expect(screen.getByText(evil)).toBeInTheDocument();
    expect(document.querySelector("main b")).toBeNull();
    expect(document.querySelector("main img")).toBeNull();
  });

  it("shows a failed turn honestly and keeps the text", async () => {
    const api = spyApi();
    api.chat = vi.fn(async () => {
      throw new ApiError(502, "model_error", "The model failed to answer.");
    });
    const user = await renderApp(api);
    await sendMessage(user, "will fail");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The message was not answered: The model failed to answer.");
    expect(screen.getByLabelText("Message JARVIS")).toHaveValue("will fail");
    expect(within(screen.getByRole("log")).queryByText("will fail")).not.toBeInTheDocument();
  });

  it("Shift+Enter makes a new line instead of sending", async () => {
    const api = spyApi();
    const user = await renderApp(api);
    await user.click(screen.getByLabelText("Message JARVIS"));
    await user.keyboard("line one{Shift>}{Enter}{/Shift}line two");
    expect(screen.getByLabelText("Message JARVIS")).toHaveValue("line one\nline two");
    expect(api.chat).not.toHaveBeenCalled();
  });
});

describe("finishing a chat", () => {
  async function chatThenFinish(api) {
    const user = await renderApp(api);
    await sendMessage(user, "Plan a trip");
    await screen.findByText(/Demo reply/);
    await user.click(screen.getByRole("button", { name: "Finish chat" }));
    const dialog = await screen.findByRole("dialog");
    return { user, dialog };
  }

  it("asks with No preselected and Escape answering No", async () => {
    const api = spyApi();
    const { user, dialog } = await chatThenFinish(api);
    expect(within(dialog).getByText("Would you like to save this conversation?")).toBeInTheDocument();
    expect(within(dialog).getByLabelText(/No — discard it/)).toBeChecked();
    expect(within(dialog).getByRole("button", { name: "Confirm" })).toHaveFocus();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    const sid = api.chat.mock.calls[0][0];
    expect(api.decide).toHaveBeenCalledWith(sid, false);
    expect(await screen.findByText("Discarded. Nothing was saved.")).toBeInTheDocument();
    expect(api.listConversations).toHaveBeenCalledTimes(1);
  });

  it("Enter on the default answer is also No", async () => {
    const api = spyApi();
    const { user } = await chatThenFinish(api);
    await user.keyboard("{Enter}");
    await waitFor(() => expect(api.decide).toHaveBeenCalled());
    expect(api.decide.mock.calls[0][1]).toBe(false);
  });

  it("saves only on an explicit Yes, as a strict boolean", async () => {
    const api = spyApi();
    const { user, dialog } = await chatThenFinish(api);
    await user.click(within(dialog).getByLabelText(/Yes — save it/));
    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Conversation saved on this computer.")).toBeInTheDocument();
    expect(api.decide.mock.calls[0][1]).toBe(true);
    const nav = screen.getByRole("navigation", { name: "Saved conversations" });
    expect(await within(nav).findByText("Plan a trip")).toBeInTheDocument();
  });

  it("never reports a failed save as saved", async () => {
    const api = spyApi();
    const realDecide = api.decide;
    api.decide = vi.fn(async (id, save) => {
      if (save) throw new ApiError(503, "storage_unavailable", "Local storage is unavailable. Nothing was saved.");
      return realDecide(id, save);
    });
    const { user, dialog } = await chatThenFinish(api);
    await user.click(within(dialog).getByLabelText(/Yes — save it/));
    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Saving failed — nothing was saved. Local storage is unavailable.");
    expect(screen.queryByText("Conversation saved on this computer.")).not.toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await user.click(within(dialog).getByLabelText(/No — discard it/));
    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Discarded. Nothing was saved.")).toBeInTheDocument();
  });
});

describe("reload restore", () => {
  it("restores an unsaved chat from GET /sessions/{id}", async () => {
    // Run 6: the countdown is computed from Date.now(); a frozen clock keeps "25:00" from turning into
    // "24:59" when a second boundary passes during the test (it was flaky with the real clock).
    const clock = vi.spyOn(Date, "now").mockReturnValue(1_765_000_000_000);
    const sid = "a".repeat(32);
    window.sessionStorage.setItem(KEY, sid);
    const api = spyApi(
      {
        getSession: vi.fn(async () => ({
          session_id: sid,
          state: "active",
          conversation_id: null,
          resumed: false,
          turns: 1,
          expires_in_seconds: 1500,
          messages: [
            { role: "user", content: "remember the heron", redacted: false },
            { role: "assistant", content: "Noted.", redacted: false },
          ],
        })),
      },
      "live",
    );
    await renderApp(api);
    expect(await screen.findByText("remember the heron")).toBeInTheDocument();
    expect(screen.getByText("Noted.")).toBeInTheDocument();
    expect(screen.getByText("Your unsaved chat was restored.")).toBeInTheDocument();
    expect(api.getSession).toHaveBeenCalledWith(sid);
    expect(screen.getByText("25:00")).toBeInTheDocument();
    clock.mockRestore();
  });

  it("reopens the save question for an ended session", async () => {
    const sid = "b".repeat(32);
    window.sessionStorage.setItem(KEY, sid);
    const api = spyApi(
      {
        getSession: vi.fn(async () => ({
          session_id: sid, state: "ended", conversation_id: null, resumed: false, turns: 1,
          expires_in_seconds: 900, messages: [{ role: "user", content: "q", redacted: false }, { role: "assistant", content: "a", redacted: false }],
        })),
      },
      "live",
    );
    await renderApp(api);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("says honestly that an expired chat was discarded", async () => {
    window.sessionStorage.setItem(KEY, "c".repeat(32));
    const api = spyApi({}, "live");
    await renderApp(api);
    expect(await screen.findByText(/was not saved: it expired or JARVIS restarted/)).toBeInTheDocument();
    expect(window.sessionStorage.getItem(KEY)).toBeNull();
  });
});

describe("saved conversations", () => {
  async function withSaved(api, user) {
    await sendMessage(user, "Japan trip");
    await screen.findByText(/Demo reply/);
    await user.click(screen.getByRole("button", { name: "Finish chat" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByLabelText(/Yes — save it/));
    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await screen.findByText("Conversation saved on this computer.");
  }

  it("deletes after confirmation, with Cancel focused first", async () => {
    const api = spyApi();
    const user = await renderApp(api);
    await withSaved(api, user);
    await user.click(screen.getByRole("button", { name: "Delete “Japan trip”" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.click(within(dialog).getByRole("button", { name: "Delete permanently" }));
    expect(await screen.findByText("Deleted “Japan trip”.")).toBeInTheDocument();
    expect(api.deleteConversation).toHaveBeenCalledTimes(1);
    const nav = screen.getByRole("navigation", { name: "Saved conversations" });
    expect(within(nav).queryByText("Japan trip")).not.toBeInTheDocument();
  });

  it("shows the 409 message when the conversation is busy", async () => {
    const api = spyApi();
    api.deleteConversation = vi.fn(async () => {
      throw new ApiError(409, "conversation_busy", "This conversation is busy. Try again when the current reply finishes.", "5");
    });
    const user = await renderApp(api);
    await withSaved(api, user);
    await user.click(screen.getByRole("button", { name: "Delete “Japan trip”" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete permanently" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("This conversation is busy.");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("opens and continues a saved conversation; nothing new means nothing to save", async () => {
    const api = spyApi();
    const user = await renderApp(api);
    await withSaved(api, user);
    await user.click(screen.getByRole("button", { name: "Continue this chat" }));
    const cid = api.decide.mock.results[0] && (await api.decide.mock.results[0].value).conversation_id;
    expect(api.createSession).toHaveBeenLastCalledWith(cid);
    await user.click(await screen.findByRole("button", { name: "Finish chat" }));
    expect(await screen.findByText("Nothing new was said, so there was nothing to save.")).toBeInTheDocument();
    expect(screen.getByText("Japan trip", { selector: ".msg-text" })).toBeInTheDocument();
  });
});

describe("offline backend", () => {
  it("offers demo mode when the backend is not reachable", async () => {
    const api = spyApi(
      {
        health: vi.fn(async () => {
          throw new ApiError(0, NETWORK_ERROR, "JARVIS is not reachable. Is the backend running?");
        }),
      },
      "live",
    );
    const user = await renderApp(api);
    const banner = await screen.findByRole("alert");
    expect(banner).toHaveTextContent("not reachable");
    await user.click(within(banner).getByRole("button", { name: "Use demo mode" }));
    expect(await screen.findByText("Demo mode", { selector: ".badge" })).toBeInTheDocument();
    await sendMessage(user, "hi");
    expect(await screen.findByText(/Demo reply/)).toBeInTheDocument();
  });
});
