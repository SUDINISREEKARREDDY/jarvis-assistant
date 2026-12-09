// Renders one assistant reply as plain text (never HTML or Markdown). While a reply streams it gets the
// text so far and `streaming` (the message is hidden from screen readers until the final text replaces it,
// so a reply is announced once, on completion).
export default function AssistantReply({ text, streaming = false }) {
  return (
    <div className="msg-text" aria-busy={streaming || undefined}>
      {text}
    </div>
  );
}
