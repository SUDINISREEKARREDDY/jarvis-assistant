import { useEffect, useRef } from "react";
import ArcReactor from "./ArcReactor.jsx";
import AssistantReply from "./AssistantReply.jsx";

export default function MessageList({ messages, pending, canLoadOlder, onLoadOlder, emptyHint }) {
  const endRef = useRef(null);
  const tail = messages.length ? messages[messages.length - 1].content.length : 0;
  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: "end" });
  }, [messages.length, pending, tail]);

  return (
    <div className="messages" role="log" aria-label="Messages" aria-live="polite" aria-relevant="additions">
      {canLoadOlder && (
        <button type="button" className="btn btn-quiet load-older" onClick={onLoadOlder}>
          Load earlier messages
        </button>
      )}
      {messages.length === 0 && !pending && (
        <div className="empty">
          <ArcReactor size="large" />
          <p className="muted">{emptyHint}</p>
        </div>
      )}
      {messages.map((m) => (
        <article
          key={m.key}
          className={`msg msg-${m.role}${m.pending ? " msg-pending" : ""}${m.live ? " msg-streaming" : ""}${
            m.discarded ? " msg-discarded" : ""
          }`}
          aria-hidden={m.live || undefined}
        >
          <h3 className="msg-author">{m.role === "user" ? "You" : "JARVIS"}</h3>
          {m.role === "assistant" ? (
            <AssistantReply text={m.content} streaming={Boolean(m.live)} />
          ) : (
            <div className="msg-text">{m.content}</div>
          )}
          {m.note && <p className="msg-note">{m.note}</p>}
          {m.redacted && (
            <p className="msg-note">
              {m.stored
                ? "A secret was removed before this was saved."
                : "A secret was detected: the copy JARVIS keeps has it replaced with [REDACTED]."}
            </p>
          )}
        </article>
      ))}
      {pending && (
        <div className="thinking" role="status">
          <span className="thinking-dots" aria-hidden="true">
            <span />
            <span />
            <span />
          </span>
          JARVIS is thinking…
        </div>
      )}
      <div ref={endRef} />
    </div>
  );
}
