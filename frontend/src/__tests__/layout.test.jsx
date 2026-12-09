import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import App from "../App.jsx";
import { createMockApi } from "../mockApi.js";

const KEY = "jarvis.session_id";
// Read from disk: vitest does not process stylesheets, and the rules themselves are what we check.
const css = readFileSync(join(process.cwd(), "src", "styles.css"), "utf8"); // npm test runs in frontend/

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
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

async function renderApp(api) {
  const user = userEvent.setup();
  const view = render(<App initialApi={api} makeDemoApi={() => spyApi()} />);
  await waitFor(() => expect(api.health).toHaveBeenCalled());
  return { user, view };
}

/** The body of one top-level @media block in styles.css. */
function mediaBlock(query) {
  const start = css.indexOf(`@media (${query})`);
  expect(start).toBeGreaterThanOrEqual(0);
  let depth = 0;
  for (let i = css.indexOf("{", start); i < css.length; i++) {
    if (css[i] === "{") depth++;
    if (css[i] === "}" && --depth === 0) return css.slice(start, i + 1);
  }
  throw new Error(`unterminated @media (${query})`);
}

describe("arc-reactor ring", () => {
  it("is drawn in the header and the empty chat, decorative and hidden from assistive tech", async () => {
    await renderApp(spyApi());
    const rings = screen.getAllByTestId("arc-reactor");
    expect(rings).toHaveLength(2);
    expect(within(screen.getByRole("banner")).getByTestId("arc-reactor")).toHaveClass("arc-reactor-small");
    expect(within(screen.getByRole("log", { name: "Messages" })).getByTestId("arc-reactor")).toHaveClass(
      "arc-reactor-large",
    );
    for (const ring of rings) {
      expect(ring).toHaveAttribute("aria-hidden", "true");
      expect(ring).toHaveAttribute("focusable", "false");
      expect(ring.querySelector("title, desc, text")).toBeNull();
    }
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("uses no inline style attributes (the CSP forbids them)", async () => {
    await renderApp(spyApi());
    expect(document.querySelectorAll("[style]")).toHaveLength(0);
  });

  it("leaves the empty chat once a message is sent; the header ring stays", async () => {
    const { user } = await renderApp(spyApi());
    await user.click(screen.getByLabelText("Message JARVIS"));
    await user.keyboard("Hello{Enter}");
    await screen.findByText(/Demo reply/);
    expect(screen.getAllByTestId("arc-reactor")).toHaveLength(1);
  });

  it("stops animating under prefers-reduced-motion", () => {
    expect(css).toMatch(/\.arc-segments\s*\{[^}]*animation:\s*arc-spin/);
    const reduced = mediaBlock("prefers-reduced-motion: reduce");
    expect(reduced).toMatch(/\.arc-segments,\s*\.arc-core\s*\{\s*animation:\s*none !important;/);
    expect(reduced).toMatch(/\*,\s*\*::before,\s*\*::after\s*\{\s*animation:\s*none !important;/);
  });
});

describe("narrow windows and collapsible panels", () => {
  it("has a one-column layout with a usable chat height and a scrollable drawer", () => {
    const narrow = mediaBlock("max-width: 760px");
    expect(narrow).toMatch(/\.layout, \.layout\.status-collapsed \{ grid-template-columns: minmax\(0, 1fr\);/);
    expect(narrow).toMatch(/\.sidebar \{ display: none; max-height: 50vh; \}/);
    expect(narrow).toMatch(/\.sidebar\.is-open \{ display: flex; \}/);
    expect(narrow).toMatch(/\.chat \{ min-height: 70vh; \}/);
    expect(narrow).toMatch(/\.app \{ height: auto; min-height: 100%; \}/);
    expect(narrow).toMatch(/\.sidebar-toggle \{ display: inline-block; \}/);
  });

  it("toggles the saved-conversations drawer; Escape closes it and returns focus", async () => {
    const { user } = await renderApp(spyApi());
    const toggle = screen.getByRole("button", { name: "Show saved conversations" });
    const nav = screen.getByRole("navigation", { name: "Saved conversations" });
    expect(toggle).toHaveAttribute("aria-controls", nav.id);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(nav).not.toHaveClass("is-open");

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveAccessibleName("Hide saved conversations");
    expect(nav).toHaveClass("is-open");

    await user.click(within(nav).getByRole("button", { name: "New chat" }));
    expect(nav).not.toHaveClass("is-open");                 // choosing an action closes it

    await user.click(toggle);
    act(() => within(nav).getByRole("button", { name: "New chat" }).focus());   // focus inside the drawer
    expect(toggle).not.toHaveFocus();
    await user.keyboard("{Escape}");
    expect(nav).not.toHaveClass("is-open");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveFocus();
  });

  it("Escape in a dialog answers the dialog and leaves the drawer alone", async () => {
    const { user } = await renderApp(spyApi());
    await user.click(screen.getByLabelText("Message JARVIS"));
    await user.keyboard("Plan a trip{Enter}");
    await screen.findByText(/Demo reply/);
    await user.click(screen.getByRole("button", { name: "Show saved conversations" }));
    await user.click(screen.getByRole("button", { name: "Finish chat" }));
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");
    expect(await screen.findByText("Discarded. Nothing was saved.")).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Saved conversations" })).toHaveClass("is-open");
  });

  it("collapses and reopens the status panel, hiding its content while collapsed", async () => {
    const { user } = await renderApp(spyApi());
    const status = screen.getByRole("complementary", { name: "Status" });
    const hide = within(status).getByRole("button", { name: "Hide status panel" });
    const body = document.getElementById(hide.getAttribute("aria-controls"));
    expect(body).toBeVisible();
    await user.click(hide);
    const show = within(status).getByRole("button", { name: "Show status panel" });
    expect(show).toHaveAttribute("aria-expanded", "false");
    expect(body).not.toBeVisible();
    expect(status).toHaveClass("is-collapsed");
    expect(status.parentElement).toHaveClass("status-collapsed");
    await user.click(show);
    expect(body).toBeVisible();
    expect(within(status).getByRole("button", { name: "Hide status panel" })).toHaveAttribute("aria-expanded", "true");
  });
});

describe("test isolation (no cascade between tests)", () => {
  it("an unmounted App never touches sessionStorage, even when its pending work finishes", async () => {
    const answer = deferred();
    const api = spyApi({}, "live");
    const realDecide = api.decide;
    api.decide = vi.fn(async (...a) => {
      await answer.promise;
      return realDecide(...a);
    });
    const { user, view } = await renderApp(api);
    await user.click(screen.getByLabelText("Message JARVIS"));
    await user.keyboard("Hello{Enter}");
    await screen.findByText(/Demo reply/);
    await user.click(screen.getByRole("button", { name: "Finish chat" }));
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");                          // answers No; the request is pending
    await waitFor(() => expect(api.decide).toHaveBeenCalled());

    view.unmount();
    window.sessionStorage.setItem(KEY, "f".repeat(32));        // e.g. the next test's session
    await act(async () => {
      answer.resolve();
      await answer.promise;
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(window.sessionStorage.getItem(KEY)).toBe("f".repeat(32));
  });

  it("starts every test with empty storage and nothing mounted", () => {
    expect(window.sessionStorage.length).toBe(0);
    expect(window.localStorage.length).toBe(0);
    expect(document.body.children.length).toBe(0);
  });
});
