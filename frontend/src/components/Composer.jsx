const MAX_CHARS = 8000;

export default function Composer({ value, onChange, onSend, disabled, disabledReason }) {
  function submit(event) {
    event.preventDefault();
    if (!disabled && value.trim()) onSend(value);
  }
  function onKeyDown(event) {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) submit(event);
  }
  return (
    <form className="composer" onSubmit={submit}>
      <label htmlFor="composer-input" className="visually-hidden">
        Message JARVIS
      </label>
      <textarea
        id="composer-input"
        value={value}
        maxLength={MAX_CHARS}
        rows={3}
        placeholder={disabled && disabledReason ? disabledReason : "Message JARVIS (Enter to send, Shift+Enter for a new line)"}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={onKeyDown}
        disabled={disabled}
        aria-describedby="composer-count"
      />
      <div className="composer-row">
        <span id="composer-count" className="muted small">
          {value.length}/{MAX_CHARS}
        </span>
        <button type="submit" className="btn btn-primary" disabled={disabled || !value.trim()}>
          Send
        </button>
      </div>
    </form>
  );
}
