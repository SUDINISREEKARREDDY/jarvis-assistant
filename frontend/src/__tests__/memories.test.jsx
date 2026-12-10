// Run 7 (T3): the Memories screen. List (oldest first), add, edit, delete with confirmation, the API's limits and
// errors in plain words, the secret-scanner refusal, the empty state, keyboard use, and that nothing is ever
// created automatically (not by opening the screen, not by chatting).
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import App from "../App.jsx";
import { ApiError, createApi } from "../api.js";
import { explain, localProblem } from "../components/MemoriesPanel.jsx";
import { createMockApi } from "../mockApi.js";

function spyApi(overrides = {}) {
  const api = createMockApi({ delayMs: 0 });
  delete api.chatStream;
  delete api.cancelTurn;
  for (const k of Object.keys(api)) if (typeof api[k] === "function") api[k] = vi.fn(api[k]);
  Object.assign(api, overrides);
  return api;
}

async function renderApp(api = spyApi()) {
  const user = userEvent.setup();
  render(<App initialApi={api} makeDemoApi={() => spyApi()} />);
  await waitFor(() => expect(api.health).toHaveBeenCalled());
  return { user, api };
}

async function openMemories(user) {
  await user.click(screen.getByRole("button", { name: "Memories" }));
  await screen.findByRole("heading", { name: "Memories" });
  await waitFor(() => expect(screen.queryByText("Loading memories…")).not.toBeInTheDocument());
}

async function addMemory(user, text) {
  const box = screen.getByLabelText("New memory");
  await user.clear(box);
  if (text) await user.type(box, text);
  await user.click(screen.getByRole("button", { name: "Add memory" }));
}

const items = () => within(screen.getByRole("list", { name: "Saved memories" })).getAllByRole("listitem");

describe("Memories screen", () => {
  it("shows the empty state and creates nothing by itself", async () => {
    const { user, api } = await renderApp();
    await openMemories(user);
    expect(screen.getByText(/No memories yet/)).toBeInTheDocument();
    expect(screen.getByText(/never adds, changes or suggests a memory by itself/)).toBeInTheDocument();
    expect(screen.getByLabelText("Memory usage")).toHaveTextContent("0 of 50 memories · about 0 of 768 tokens");
    expect(api.listMemories).toHaveBeenCalledTimes(1);
    expect(api.createMemory).not.toHaveBeenCalled();
    expect(api.updateMemory).not.toHaveBeenCalled();
    expect(api.deleteMemory).not.toHaveBeenCalled();
  });

  it("chatting never creates a memory, even when asked to remember something", async () => {
    const { user, api } = await renderApp();
    const box = screen.getByLabelText("Message JARVIS");
    await user.type(box, "Remember that I like green tea{Enter}");
    await screen.findByText(/Demo reply/);
    expect(api.createMemory).not.toHaveBeenCalled();
    await openMemories(user);
    expect(screen.getByText(/No memories yet/)).toBeInTheDocument();
  });

  it("adds memories and lists them oldest first, with usage", async () => {
    const { user, api } = await renderApp();
    await openMemories(user);
    await addMemory(user, "I like green tea.");
    await screen.findByText("I like green tea.");
    await addMemory(user, "My cat is called Pixel.");
    await screen.findByText("My cat is called Pixel.");
    await addMemory(user, "I work in Hyderabad.");
    await screen.findByText("I work in Hyderabad.");
    expect(items().map((li) => li.querySelector(".memory-text").textContent)).toEqual([
      "I like green tea.",
      "My cat is called Pixel.",
      "I work in Hyderabad.",
    ]);
    expect(api.createMemory).toHaveBeenCalledTimes(3);
    expect(api.createMemory).toHaveBeenNthCalledWith(1, "I like green tea.");
    expect(screen.getByLabelText("Memory usage")).toHaveTextContent(/^3 of 50 memories · about \d+ of 768 tokens$/);
    expect(screen.getByLabelText("New memory")).toHaveValue("");
    expect(screen.getByText("Memory added.")).toHaveAttribute("role", "status");
  });

  it("checks empty and over-long text before sending", async () => {
    const { user, api } = await renderApp();
    await openMemories(user);
    await addMemory(user, "");
    expect(screen.getByRole("alert")).toHaveTextContent("Write the memory first.");
    const box = screen.getByLabelText("New memory");
    await user.click(box);
    await user.paste("x".repeat(501));
    expect(screen.getByText("501/500")).toHaveClass("warn-text");
    await user.click(screen.getByRole("button", { name: "Add memory" }));
    expect(screen.getByRole("alert")).toHaveTextContent("A memory can be at most 500 characters (this one has 501).");
    expect(box).toHaveAttribute("aria-invalid", "true");
    expect(api.createMemory).not.toHaveBeenCalled();
  });

  it("shows the secret-scanner refusal plainly and keeps the text for editing", async () => {
    const { user, api } = await renderApp();
    await openMemories(user);
    await addMemory(user, "my password: hunter2hunter2");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "This looks like a secret, so it can't be saved. Secret detection is heuristic and may not catch every secret.",
    );
    expect(screen.getByLabelText("New memory")).toHaveValue("my password: hunter2hunter2");
    expect(api.createMemory).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/No memories yet/)).toBeInTheDocument();
  });

  it("shows duplicate and limit errors from the API", async () => {
    const limit = new ApiError(409, "memory_limit_reached",
      "Memory is full (50 memories or 768 estimated tokens). Delete or shorten a memory first.");
    const { user, api } = await renderApp();
    await openMemories(user);
    await addMemory(user, "I like green tea.");
    await screen.findByText("I like green tea.");
    await addMemory(user, "I like green tea.");
    expect(await screen.findByRole("alert")).toHaveTextContent("An identical memory already exists.");
    api.createMemory.mockRejectedValueOnce(limit);
    await addMemory(user, "Something new.");
    expect(await screen.findByRole("alert")).toHaveTextContent("Memory is full (50 memories or 768 estimated tokens).");
  });

  it("edits a memory; Escape cancels; errors stay in the item", async () => {
    const { user, api } = await renderApp();
    await openMemories(user);
    await addMemory(user, "I like green tea.");
    await addMemory(user, "My cat is called Pixel.");
    await screen.findByText("My cat is called Pixel.");
    await user.click(screen.getByRole("button", { name: "Edit memory: I like green tea." }));
    const input = screen.getByLabelText("Edit memory");
    expect(input).toHaveFocus();
    expect(input).toHaveValue("I like green tea.");
    await user.keyboard("{Escape}");
    expect(screen.queryByLabelText("Edit memory")).not.toBeInTheDocument();
    expect(api.updateMemory).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Edit memory: I like green tea." }));
    await user.clear(screen.getByLabelText("Edit memory"));
    await user.type(screen.getByLabelText("Edit memory"), "My cat is called Pixel.");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("An identical memory already exists.");
    expect(screen.getByLabelText("Edit memory")).toBeInTheDocument();

    await user.clear(screen.getByLabelText("Edit memory"));
    await user.type(screen.getByLabelText("Edit memory"), "I like jasmine tea.");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText("I like jasmine tea.");
    expect(items()[0]).toHaveTextContent("I like jasmine tea.");
    expect(items()[0]).toHaveTextContent(/Edited/);
    expect(api.updateMemory).toHaveBeenLastCalledWith(expect.any(String), "I like jasmine tea.");
  });

  it("deletes only after confirmation; Cancel and Escape keep it", async () => {
    const { user, api } = await renderApp();
    await openMemories(user);
    await addMemory(user, "I like green tea.");
    await screen.findByText("I like green tea.");
    const del = () => screen.getByRole("button", { name: "Delete memory: I like green tea." });

    await user.click(del());
    let dialog = screen.getByRole("dialog", { name: "Delete this memory?" });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    await user.click(del());
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(api.deleteMemory).not.toHaveBeenCalled();
    expect(screen.getByText("I like green tea.")).toBeInTheDocument();

    await user.click(del());
    dialog = screen.getByRole("dialog", { name: "Delete this memory?" });
    expect(dialog).toHaveTextContent("“I like green tea.” will be permanently deleted.");
    await user.click(within(dialog).getByRole("button", { name: "Delete memory" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(api.deleteMemory).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/No memories yet/)).toBeInTheDocument();
    expect(screen.getByText("Memory deleted.")).toHaveAttribute("aria-live", "polite");
  });

  it("a memory deleted elsewhere is reported and the list refreshed", async () => {
    const { user, api } = await renderApp();
    await openMemories(user);
    await addMemory(user, "I like green tea.");
    await screen.findByText("I like green tea.");
    api.deleteMemory.mockRejectedValueOnce(new ApiError(404, "memory_not_found", "Memory not found."));
    await user.click(screen.getByRole("button", { name: "Delete memory: I like green tea." }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete memory" }));
    expect(await screen.findByText("That memory was already deleted.")).toHaveAttribute("role", "status");
  });

  it("shows a load error with Retry", async () => {
    const api = spyApi();
    api.listMemories
      .mockRejectedValueOnce(new ApiError(503, "storage_unavailable", "Storage is unavailable."))
      .mockResolvedValueOnce({ items: [], next_cursor: null, usage: { count: 0, max_count: 50, estimated_tokens: 0, max_tokens: 768 } });
    const { user } = await renderApp(api);
    await user.click(screen.getByRole("button", { name: "Memories" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Storage is unavailable.");
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText(/No memories yet/);
  });

  it("works with the keyboard alone and keeps the chat when going back", async () => {
    const { user, api } = await renderApp();
    const box = screen.getByLabelText("Message JARVIS");
    await user.type(box, "Hello{Enter}");
    await screen.findByText(/Demo reply/);
    screen.getByRole("button", { name: "Memories" }).focus();
    await user.keyboard("{Enter}");
    expect(await screen.findByRole("heading", { name: "Memories" })).toHaveFocus();
    expect(screen.getByRole("button", { name: "Memories" })).toHaveAttribute("aria-pressed", "true");
    await waitFor(() => expect(screen.queryByText("Loading memories…")).not.toBeInTheDocument());
    await user.tab(); // Back to chat
    await user.tab(); // New memory
    expect(screen.getByLabelText("New memory")).toHaveFocus();
    await user.keyboard("I prefer short answers.{Enter}");
    await screen.findByText("I prefer short answers.");
    expect(api.createMemory).toHaveBeenCalledWith("I prefer short answers.");
    await user.click(screen.getByRole("button", { name: "Back to chat" }));
    expect(screen.getByText(/Demo reply/)).toBeInTheDocument(); // the chat and its session are unchanged
    expect(api.endSession).not.toHaveBeenCalled();
  });
});

describe("memory rules and the live client", () => {
  it("checks text like the backend", () => {
    expect(localProblem("   ")).toBe("Write the memory first.");
    expect(localProblem("a\nb")).toBe("A memory must be a single line.");
    expect(localProblem("x".repeat(500))).toBeNull();
    expect(localProblem(` ${"x".repeat(500)} `)).toBeNull();
    expect(localProblem("x".repeat(501))).toMatch(/at most 500/);
  });

  it("explains API errors in plain words", () => {
    const field = (msg) => new ApiError(422, "invalid_request", "Invalid request.", null, [{ msg, loc: ["body", "content"] }]);
    expect(explain(field("Value error, content must be at most 500 characters"))).toBe("A memory can be at most 500 characters.");
    expect(explain(field("Value error, content must be a single line"))).toBe("A memory must be a single line.");
    expect(explain(new ApiError(409, "memory_duplicate", "An identical memory already exists."))).toBe(
      "An identical memory already exists.",
    );
    expect(explain(new Error("boom"))).toBe("Something went wrong. Nothing was changed.");
  });

  it("uses only the /memories API with the right methods and bodies", async () => {
    const calls = [];
    const fetchImpl = vi.fn(async (path, init) => {
      calls.push([init.method, path, init.body ? JSON.parse(init.body) : undefined]);
      if (init.method === "DELETE") return new Response(null, { status: 204 });
      if (path.startsWith("/memories?"))
        return Response.json({ items: [], next_cursor: null, usage: { count: 0, max_count: 50, estimated_tokens: 0, max_tokens: 768 } });
      if (init.method === "POST" && init.body.includes("secret"))
        return Response.json(
          { detail: "This looks like a secret, so it can't be saved.", code: "secret_detected", request_id: "r",
            errors: [{ loc: ["body", "content"], msg: "matched rule: x", type: "secret_detected" }] },
          { status: 422 },
        );
      return Response.json({ id: "a".repeat(32), content: "x", created_at: "t", updated_at: "t" }, { status: 201 });
    });
    const api = createApi(fetchImpl);
    await api.listMemories();
    await api.listMemories("CUR");
    await api.createMemory("I like tea.");
    await api.updateMemory("a/b", "I like coffee.");
    await api.deleteMemory("abc");
    const err = await api.createMemory("my secret").catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err.code).toBe("secret_detected");
    expect(err.errors).toEqual([{ loc: ["body", "content"], msg: "matched rule: x", type: "secret_detected" }]);
    expect(calls).toEqual([
      ["GET", "/memories?limit=50", undefined],
      ["GET", "/memories?limit=50&cursor=CUR", undefined],
      ["POST", "/memories", { content: "I like tea." }],
      ["PATCH", "/memories/a%2Fb", { content: "I like coffee." }],
      ["DELETE", "/memories/abc", undefined],
      ["POST", "/memories", { content: "my secret" }],
    ]);
  });

  it("demo mode enforces the same limits", async () => {
    const api = createMockApi({ delayMs: 0 });
    for (let i = 0; i < 50; i++) await api.createMemory(`fact ${i}`);
    await expect(api.createMemory("one more")).rejects.toMatchObject({ code: "memory_limit_reached", status: 409 });
    await expect(api.createMemory("fact 1")).rejects.toMatchObject({ code: "memory_duplicate" });
    await expect(api.createMemory("api_key = abcdef")).rejects.toMatchObject({ code: "secret_detected", status: 422 });
    await expect(api.createMemory("x".repeat(501))).rejects.toMatchObject({ code: "invalid_request" });
    await expect(api.updateMemory("nope", "x")).rejects.toMatchObject({ code: "memory_not_found", status: 404 });
    const { items, usage } = await api.listMemories();
    expect(items).toHaveLength(50);
    expect(items[0].content).toBe("fact 0");
    expect(usage.count).toBe(50);
    await api.deleteMemory(items[0].id);
    expect((await api.listMemories()).usage.count).toBe(49);
  });
});
