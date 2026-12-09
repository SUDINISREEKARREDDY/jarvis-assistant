import VoicePanel from "./VoicePanel.jsx";

function mmss(seconds) {
  const s = Math.max(0, seconds);
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}

const BACKEND_LABEL = {
  ok: "Online",
  degraded: "Online (fallback model)",
  unavailable: "Ollama unavailable",
  offline: "Offline",
};

export default function StatusPanel({ open, onToggle, mode, health, model, session, remaining, voice = null }) {
  const sessionLabel = !session
    ? "None"
    : session.expired
      ? "Expired"
      : session.state === "ended"
        ? "Ended — waiting for your answer"
        : session.resumed
          ? "Active (continuing a saved chat)"
          : "Active";
  const backend = mode === "demo" ? "Demo mode" : BACKEND_LABEL[health?.status] || "Checking…";
  const tone =
    mode === "demo" || health?.status === "degraded"
      ? "warn"
      : health?.status === "ok"
        ? "ok"
        : health
          ? "danger"
          : "";
  return (
    <aside className={`status hud-panel${open ? "" : " is-collapsed"}`} aria-label="Status">
      <div className="panel-head">
        {open && <h2 className="panel-title">Status</h2>}
        <button
          type="button"
          className="btn btn-icon"
          aria-expanded={open}
          aria-controls="status-body"
          aria-label={open ? "Hide status panel" : "Show status panel"}
          onClick={onToggle}
        >
          {open ? "›" : "‹"}
        </button>
      </div>
      <div id="status-body" hidden={!open}>
        <dl className="status-list">
          <dt>Backend</dt>
          <dd>
            <span className={`dot dot-${tone}`} aria-hidden="true" /> {backend}
          </dd>
          <dt>Model</dt>
          <dd>{model || "—"}</dd>
          <dt>Session</dt>
          <dd>{sessionLabel}</dd>
          <dt>Turns</dt>
          <dd>{session ? session.turns : "—"}</dd>
          <dt>Idle timeout</dt>
          <dd className={session && !session.expired && remaining <= 120 ? "warn-text" : undefined}>
            {session && !session.expired ? mmss(remaining) : "—"}
          </dd>
        </dl>
        <p className="muted small">
          {mode === "demo"
            ? "Demo mode: replies are canned and nothing is stored anywhere."
            : "Nothing is saved unless you choose Yes when you finish a chat."}
        </p>
        {voice && <VoicePanel voice={voice.voice} onControl={voice.control} busy={voice.busy} error={voice.controlError} />}
      </div>
    </aside>
  );
}
