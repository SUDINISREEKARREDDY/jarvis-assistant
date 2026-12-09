import { STATE_LABELS } from "../voice.js";

function age(s) {
  return s == null ? "—" : `${s.toFixed(1)} s ago`;
}

export function micOn(voice) {
  return Boolean(voice?.daemon === "online" && voice.status?.mic_open);
}

// The "Voice" section of the status panel (plan §4.8).
export default function VoicePanel({ voice, onControl, busy, error }) {
  if (!voice) return null;
  const s = voice.status;
  const online = voice.daemon === "online" && s;
  return (
    <section className="voice" aria-label="Voice">
      <h3 className="panel-subtitle">Voice</h3>
      {!voice.enabled ? (
        <p className="muted small">
          {voice.daemon === "unreachable"
            ? "Voice status is not available."
            : "Voice is off. It needs JARVIS_VOICE_ENABLED=true and the voice daemon (see docs/VOICE.md)."}
        </p>
      ) : !online ? (
        <p className="small">
          <span className="dot dot-danger" aria-hidden="true" /> Voice: offline (the voice daemon is not running)
        </p>
      ) : (
        <>
          <p className="voice-state" role="status">
            <span className={`mic ${s.mic_open ? "mic-on" : "mic-off"}`} aria-hidden="true" />
            <span>{s.mic_open ? "Microphone on" : "Microphone off"}</span> · <span>{STATE_LABELS[s.state] || s.state}</span>
          </p>
          {s.state === "error" && s.error && <p className="small warn-text">Code: {s.error}</p>}
          <dl className="status-list">
            <dt>Echo mode</dt>
            <dd>{s.echo_mode === "headphones" ? "Headphones" : "Speakers (half-duplex)"}</dd>
            <dt>Wake word</dt>
            <dd>
              openWakeWord, threshold {s.wake_threshold}
            </dd>
            <dt>Speech to text</dt>
            <dd>{s.stt_engine === "parakeet" ? "Parakeet" : "whisper.cpp"}</dd>
            <dt>Voice</dt>
            <dd>
              {s.tts_engine === "kokoro" ? "Kokoro" : "macOS say"} ({s.tts_voice})
            </dd>
            <dt>Heartbeat</dt>
            <dd>{age(voice.heartbeat_age_s)}</dd>
          </dl>
          <div className="voice-controls">
            {s.state === "muted" ? (
              <button type="button" className="btn btn-primary" disabled={busy} onClick={() => onControl("resume")}>
                Resume listening
              </button>
            ) : (
              <button type="button" className="btn btn-danger" disabled={busy} onClick={() => onControl("stop_listening")}>
                Stop listening
              </button>
            )}
            <button
              type="button"
              className="btn"
              disabled={busy || !(s.state === "speaking" || s.state === "thinking")}
              onClick={() => onControl("stop_speaking")}
            >
              Stop speaking
            </button>
            <button
              type="button"
              className="btn"
              disabled={busy || ["muted", "standby", "awaiting_confirmation"].includes(s.state)}
              onClick={() => onControl("end_conversation")}
            >
              End conversation
            </button>
          </div>
        </>
      )}
      {error && (
        <p className="small warn-text" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}
