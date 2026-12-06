// Renders one assistant reply as plain text (never HTML or Markdown).
// v1 receives the whole reply at once. This component is the single place to swap
// for a streaming renderer later: it takes the text so far and a `streaming` flag.
export default function AssistantReply({ text, streaming = false }) {
  return (
    <div className="msg-text" aria-busy={streaming || undefined}>
      {text}
    </div>
  );
}
