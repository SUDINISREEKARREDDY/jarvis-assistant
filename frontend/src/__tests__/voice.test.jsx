import { act, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import App from "../App.jsx";
import { createApi } from "../api.js";
import { createMockApi, DEMO_VOICE_STATES } from "../mockApi.js";
import VoicePanel from "../components/VoicePanel.jsx";
import { STATE_LABELS, useVoiceStatus } from "../voice.js";

const online = (state, extra = {}) => ({
  enabled: true,
  daemon: "online",
  heartbeat_age_s: 0.5,
  status: {
    state,
    mic_open: state !== "muted",
    speaking: state === "speaking",
    echo_mode: "headphones",
    wake_engine: "openwakeword",
    wake_threshold: 0.5,
    stt_engine: "parakeet",
    tts_engine: "kokoro",
    tts_voice: "af_heart",
    error: null,
    awaiting: null,
    seq: 3,
    ...extra,
  },
});

function demoApi(voiceState = "standby") {
  const api = createMockApi({ delayMs: 0, voiceState });
  for (const k of Object.keys(api)) if (typeof api[k] === "function") api[k] = vi.fn(api[k]);
  return api;
}

async function renderApp(api) {
  const user = userEvent.setup();
  render(<App initialApi={api} makeDemoApi={() => demoApi()} />);
  await waitFor(() => expect(api.voiceStatus).toHaveBeenCalled());
  return user;
}

describe("VoicePanel", () => {
  it("explains when voice is off", () => {
    render(<VoicePanel voice={{ enabled: false, daemon: "disabled", heartbeat_age_s: null, status: null }} onControl={() => {}} />);
    expect(screen.getByText(/Voice is off/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("shows offline and no controls", () => {
    render(<VoicePanel voice={{ enabled: true, daemon: "offline", heartbeat_age_s: 9, status: null }} onControl={() => {}} />);
    expect(screen.getByText(/Voice: offline/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it.each(DEMO_VOICE_STATES)("labels the %s state", (state) => {
    render(<VoicePanel voice={online(state)} onControl={() => {}} />);
    expect(screen.getByRole("status")).toHaveTextContent(STATE_LABELS[state]);
    expect(screen.getByRole("status")).toHaveTextContent(state === "muted" ? "Microphone off" : "Microphone on");
  });

  it("enables only the controls that make sense", () => {
    const { rerender } = render(<VoicePanel voice={online("standby")} onControl={() => {}} />);
    expect(screen.getByRole("button", { name: "Stop listening" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Stop speaking" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "End conversation" })).toBeDisabled();
    rerender(<VoicePanel voice={online("speaking")} onControl={() => {}} />);
    expect(screen.getByRole("button", { name: "Stop speaking" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "End conversation" })).toBeEnabled();
    rerender(<VoicePanel voice={online("muted")} onControl={() => {}} />);
    expect(screen.getByRole("button", { name: "Resume listening" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Stop listening" })).toBeNull();
  });

  it("never renders fields outside the fixed status schema", () => {
    render(<VoicePanel voice={online("speaking", { transcript: "SECRET-WORDS", session_id: "a".repeat(32) })} onControl={() => {}} />);
    expect(document.body.textContent).not.toContain("SECRET-WORDS");
    expect(document.body.textContent).not.toContain("a".repeat(32));
  });

  it("shows an error code as text only", () => {
    render(<VoicePanel voice={online("error", { error: "ollama_unavailable" })} onControl={() => {}} />);
    expect(screen.getByText("Code: ollama_unavailable")).toBeInTheDocument();
  });
});

describe("voice in the app (demo mode)", () => {
  it("shows the mic in the top bar and Stop really mutes", async () => {
    const api = demoApi("standby");
    const user = await renderApp(api);
    const bar = screen.getByRole("banner");
    expect(await within(bar).findByText("Mic on")).toBeInTheDocument();
    await user.click(within(bar).getByRole("button", { name: "Stop listening" }));
    expect(api.voiceControl).toHaveBeenCalledWith("stop_listening");
    expect(await within(bar).findByText("Mic off")).toBeInTheDocument();
    expect(screen.getByLabelText("Voice")).toHaveTextContent("Voice paused");
    await user.click(within(bar).getByRole("button", { name: "Resume" }));
    expect(await within(bar).findByText("Mic on")).toBeInTheDocument();
  });

  it("stop speaking from the panel", async () => {
    const api = demoApi("speaking");
    const user = await renderApp(api);
    const panel = await screen.findByLabelText("Voice");
    await user.click(within(panel).getByRole("button", { name: "Stop speaking" }));
    await waitFor(() => expect(panel).toHaveTextContent(STATE_LABELS.standby));
  });

  it("offline daemon: no top-bar indicator, a clear message", async () => {
    const api = demoApi("offline");
    await renderApp(api);
    expect(await screen.findByText(/Voice: offline/)).toBeInTheDocument();
    expect(within(screen.getByRole("banner")).queryByText(/Mic/)).toBeNull();
  });

  it("a failed control is reported", async () => {
    const api = demoApi("standby");
    api.voiceControl = vi.fn(async () => {
      const { ApiError } = await import("../api.js");
      throw new ApiError(409, "voice_offline", "The voice daemon is not running.");
    });
    const user = await renderApp(api);
    const panel = await screen.findByLabelText("Voice");
    await user.click(within(panel).getByRole("button", { name: "Stop listening" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent("The voice daemon is not running.");
  });
});

describe("useVoiceStatus", () => {
  it("polls when there is no event stream and stops on unmount", async () => {
    const api = { voiceStatus: vi.fn(async () => online("standby")), voiceEvents: null };
    const { result, unmount } = renderHook(() => useVoiceStatus(api, { pollMs: 20 }));
    await waitFor(() => expect(result.current.voice?.status?.state).toBe("standby"));
    await waitFor(() => expect(api.voiceStatus.mock.calls.length).toBeGreaterThanOrEqual(3));
    unmount();
    const n = api.voiceStatus.mock.calls.length;
    await new Promise((r) => setTimeout(r, 80));
    expect(api.voiceStatus.mock.calls.length).toBe(n);
  });

  it("uses the event stream when available (no polling)", async () => {
    let push;
    const close = vi.fn();
    const api = {
      voiceStatus: vi.fn(async () => online("standby")),
      voiceEvents: vi.fn((cb) => {
        push = cb;
        return close;
      }),
    };
    const { result, unmount } = renderHook(() => useVoiceStatus(api, { pollMs: 10 }));
    await waitFor(() => expect(result.current.voice).not.toBeNull());
    act(() => push(online("thinking")));
    expect(result.current.voice.status.state).toBe("thinking");
    await new Promise((r) => setTimeout(r, 50));
    expect(api.voiceStatus).toHaveBeenCalledTimes(1);
    unmount();
    expect(close).toHaveBeenCalled();
  });

  it("stops while the tab is hidden", async () => {
    const api = { voiceStatus: vi.fn(async () => online("standby")), voiceEvents: null };
    const vis = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const { unmount } = renderHook(() => useVoiceStatus(api, { pollMs: 15 }));
    await waitFor(() => expect(api.voiceStatus).toHaveBeenCalled());
    vis.mockReturnValue("hidden");
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    const n = api.voiceStatus.mock.calls.length;
    await new Promise((r) => setTimeout(r, 60));
    expect(api.voiceStatus.mock.calls.length).toBe(n);
    unmount();
  });

  it("is inert for an api without voice", () => {
    const { result } = renderHook(() => useVoiceStatus({}));
    expect(result.current.supported).toBe(false);
    expect(result.current.voice).toBeNull();
  });
});

describe("live api voice calls", () => {
  it("GET /voice/status and POST /voice/control with a fixed action", async () => {
    const f = vi.fn(async () => new Response(JSON.stringify({ queued: true }), { status: 200 }));
    const api = createApi(f);
    await api.voiceStatus();
    expect(f.mock.calls[0][0]).toBe("/voice/status");
    expect(f.mock.calls[0][1].method).toBe("GET");
    await api.voiceControl("stop_listening");
    expect(f.mock.calls[1][0]).toBe("/voice/control");
    expect(JSON.parse(f.mock.calls[1][1].body)).toEqual({ action: "stop_listening" });
    expect(() => api.voiceControl("record")).toThrow(TypeError);
  });

  it("voiceEvents falls back when EventSource is missing", () => {
    expect(createApi(vi.fn()).voiceEvents(() => {})).toBeNull();
  });
});
