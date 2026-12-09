import { micOn } from "./VoicePanel.jsx";

// Always visible in the top bar while the voice daemon is online: the microphone state and the
// Stop/Resume control (plan §4.1 "Visible mic state", §4.8 "big, always visible").
export default function MicIndicator({ voice, onControl, busy }) {
  if (!voice?.enabled || voice.daemon !== "online" || !voice.status) return null;
  const on = micOn(voice);
  return (
    <span className="mic-indicator">
      <span className={`mic ${on ? "mic-on" : "mic-off"}`} aria-hidden="true" />
      <span className="small">{on ? "Mic on" : "Mic off"}</span>
      {voice.status.state === "muted" ? (
        <button type="button" className="btn btn-small" disabled={busy} onClick={() => onControl("resume")}>
          Resume
        </button>
      ) : (
        <button type="button" className="btn btn-small btn-danger" disabled={busy} onClick={() => onControl("stop_listening")}>
          Stop listening
        </button>
      )}
    </span>
  );
}
