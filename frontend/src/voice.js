// Voice status for the page (Run 4, plan §4.8). The page never touches audio: it shows what the
// voice daemon reports through the backend and sends four control actions. Status carries no text,
// no transcript and no ids. Server-Sent Events while the tab is visible; polling every 2 s otherwise.
import { useCallback, useEffect, useRef, useState } from "react";

export { VOICE_ACTIONS } from "./api.js";

export const STATE_LABELS = {
  muted: "Voice paused",
  standby: "Listening for “Hey JARVIS”",
  wake_detected: "Wake word heard",
  listening: "Listening…",
  endpointing: "Hearing you…",
  transcribing: "Transcribing…",
  thinking: "Thinking…",
  speaking: "Speaking",
  follow_up: "Still listening…",
  awaiting_confirmation: "Waiting for your answer: save?",
  error: "Problem — back to standby shortly",
};

export function useVoiceStatus(api, { pollMs = 2000 } = {}) {
  const [voice, setVoice] = useState(null);
  const [controlError, setControlError] = useState(null);
  const [busy, setBusy] = useState(false);
  const alive = useRef(true);
  const supported = typeof api?.voiceStatus === "function";

  useEffect(() => {
    alive.current = true;
    if (!supported) return undefined;
    let stopEvents = null;
    let timer = null;
    const load = async () => {
      try {
        const s = await api.voiceStatus();
        if (alive.current) setVoice(s);
      } catch {
        if (alive.current) setVoice({ enabled: false, daemon: "unreachable", heartbeat_age_s: null, status: null });
      }
    };
    const start = () => {
      load();
      stopEvents = typeof api.voiceEvents === "function" ? api.voiceEvents((s) => alive.current && setVoice(s)) : null;
      if (!stopEvents) timer = setInterval(load, pollMs);
    };
    const stop = () => {
      if (stopEvents) stopEvents();
      if (timer) clearInterval(timer);
      stopEvents = null;
      timer = null;
    };
    const onVisibility = () => (document.visibilityState === "hidden" ? stop() : !stopEvents && !timer && start());
    start();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      alive.current = false;
      stop();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [api, supported, pollMs]);

  const control = useCallback(
    async (action) => {
      setBusy(true);
      setControlError(null);
      try {
        await api.voiceControl(action);
        const s = await api.voiceStatus();
        if (alive.current) setVoice(s);
      } catch (e) {
        if (alive.current) setControlError(e?.detail || "The voice command could not be sent.");
      } finally {
        if (alive.current) setBusy(false);
      }
    },
    [api],
  );

  return { voice, control, busy, controlError, supported };
}
