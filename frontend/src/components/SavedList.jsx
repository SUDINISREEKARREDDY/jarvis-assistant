function when(iso) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleString();
}

export default function SavedList({ list, activeId, onOpen, onDelete, onLoadMore, onNewChat, open }) {
  return (
    <nav id="saved-sidebar" className={`sidebar hud-panel${open ? " is-open" : ""}`} aria-label="Saved conversations">
      <div className="panel-head">
        <h2 className="panel-title">Saved</h2>
        <button type="button" className="btn btn-primary btn-small" onClick={onNewChat}>
          New chat
        </button>
      </div>
      {list.error && (
        <p className="alert alert-warning small" role="alert">
          {list.error}
        </p>
      )}
      {list.items.length === 0 && !list.error && (
        <p className="muted small">No saved conversations. Chats are saved only if you choose to.</p>
      )}
      <ul className="saved-list">
        {list.items.map((c) => (
          <li key={c.id} className={c.id === activeId ? "is-active" : undefined}>
            <button
              type="button"
              className="saved-open"
              onClick={() => onOpen(c)}
              aria-current={c.id === activeId ? "true" : undefined}
            >
              <span className="saved-title">{c.title}</span>
              <span className="saved-meta">
                {when(c.updated_at)} · {c.message_count} messages
              </span>
            </button>
            <button
              type="button"
              className="btn btn-icon btn-danger-quiet"
              aria-label={`Delete “${c.title}”`}
              title="Delete"
              onClick={() => onDelete(c)}
            >
              ✕
            </button>
          </li>
        ))}
      </ul>
      {list.next && (
        <button type="button" className="btn btn-quiet" onClick={onLoadMore}>
          Load more
        </button>
      )}
    </nav>
  );
}
