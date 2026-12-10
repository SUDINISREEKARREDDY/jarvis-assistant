import { useEffect, useRef, useState } from "react";
import { ApiError, NETWORK_ERROR } from "../api.js";
import ConfirmDialog from "./ConfirmDialog.jsx";

// Run 7: the Memories screen. Memories are short facts the user chooses to give JARVIS; they are added, changed and
// deleted ONLY here, by an explicit action (the backend never creates one from chat, and nothing is suggested).
// Everything goes through the /memories API; its limits and error texts are shown as they come.
export const MEMORY_MAX_CHARS = 500;

// The same rules the backend applies (backend/validation.py, backend/limits.py), checked before sending.
export function localProblem(text) {
  const t = text.trim();
  if (!t) return "Write the memory first.";
  if (/[\t\n\r]/.test(t)) return "A memory must be a single line.";
  if (t.length > MEMORY_MAX_CHARS) return `A memory can be at most ${MEMORY_MAX_CHARS} characters (this one has ${t.length}).`;
  return null;
}

// An API error in plain words: the backend's own detail, or for a 422 the field rule it reported.
export function explain(e) {
  if (!(e instanceof ApiError)) return "Something went wrong. Nothing was changed.";
  if (e.code === NETWORK_ERROR) return e.detail;
  if (e.code === "invalid_request" && e.errors.length) {
    const msg = e.errors[0].msg.replace(/^Value error, /, "");
    if (/at most \d+ characters/.test(msg)) return `A memory can be at most ${MEMORY_MAX_CHARS} characters.`;
    if (/single line/.test(msg)) return "A memory must be a single line.";
    if (/must not be empty/.test(msg)) return "Write the memory first.";
    if (/control characters|invalid unicode/.test(msg)) return "The memory contains characters that can't be saved.";
  }
  return e.detail;
}

function Counter({ text, id }) {
  const n = text.trim().length;
  return (
    <span id={id} className={`small${n > MEMORY_MAX_CHARS ? " warn-text" : " muted"}`}>
      {n}/{MEMORY_MAX_CHARS}
    </span>
  );
}

function MemoryItem({ memory, busy, onSave, onDelete }) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(memory.content);
  const [error, setError] = useState(null);
  const inputRef = useRef(null);
  const editRef = useRef(null);
  const label = memory.content.length > 40 ? `${memory.content.slice(0, 40)}…` : memory.content;

  useEffect(() => {
    if (editing) inputRef.current?.focus();
  }, [editing]);

  function cancel() {
    setEditing(false);
    setText(memory.content);
    setError(null);
    setTimeout(() => editRef.current?.focus(), 0);
  }

  async function save(event) {
    event.preventDefault();
    const problem = localProblem(text);
    if (problem) {
      setError(problem);
      return;
    }
    const err = await onSave(memory, text.trim());
    if (err) setError(err);
    else {
      setEditing(false);
      setError(null);
      setTimeout(() => editRef.current?.focus(), 0);
    }
  }

  if (editing) {
    const inputId = `memory-edit-${memory.id}`;
    return (
      <li className="memory-item memory-editing">
        <form onSubmit={save} onKeyDown={(e) => e.key === "Escape" && (e.preventDefault(), cancel())}>
          <label htmlFor={inputId} className="visually-hidden">
            Edit memory
          </label>
          <input
            id={inputId}
            ref={inputRef}
            className="memory-input"
            type="text"
            value={text}
            aria-describedby={`${inputId}-count`}
            aria-invalid={error ? "true" : undefined}
            onChange={(e) => setText(e.target.value)}
            disabled={busy}
          />
          <div className="memory-row">
            <Counter text={text} id={`${inputId}-count`} />
            <span className="memory-actions">
              <button type="button" className="btn btn-small" onClick={cancel} disabled={busy}>
                Cancel
              </button>
              <button type="submit" className="btn btn-small btn-primary" disabled={busy}>
                Save
              </button>
            </span>
          </div>
          {error && (
            <p className="alert alert-danger small" role="alert">
              {error}
            </p>
          )}
        </form>
      </li>
    );
  }
  return (
    <li className="memory-item">
      <p className="memory-text">{memory.content}</p>
      <div className="memory-row">
        <span className="small muted">
          {memory.updated_at !== memory.created_at ? "Edited " : "Added "}
          {new Date(memory.updated_at).toLocaleString()}
        </span>
        <span className="memory-actions">
          <button
            ref={editRef}
            type="button"
            className="btn btn-small"
            aria-label={`Edit memory: ${label}`}
            onClick={() => setEditing(true)}
            disabled={busy}
          >
            Edit
          </button>
          <button
            type="button"
            className="btn btn-small btn-danger"
            aria-label={`Delete memory: ${label}`}
            onClick={() => onDelete(memory)}
            disabled={busy}
          >
            Delete
          </button>
        </span>
      </div>
    </li>
  );
}

export default function MemoriesPanel({ api, onClose }) {
  const [state, setState] = useState({ loading: true, items: [], usage: null, next: null, error: null });
  const [draft, setDraft] = useState("");
  const [addError, setAddError] = useState(null);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [confirm, setConfirm] = useState(null); // { memory, busy, error }
  const headingRef = useRef(null);

  async function load({ more = false } = {}) {
    try {
      const r = await api.listMemories(more ? state.next : null);
      setState((s) => ({
        loading: false,
        items: more ? [...s.items, ...r.items] : r.items,
        usage: r.usage,
        next: r.next_cursor,
        error: null,
      }));
    } catch (e) {
      setState((s) => ({ ...s, loading: false, error: explain(e) }));
    }
  }

  useEffect(() => {
    headingRef.current?.focus();
    load();
    // Load once when the screen opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function add(event) {
    event.preventDefault();
    const problem = localProblem(draft);
    if (problem) {
      setAddError(problem);
      return;
    }
    setBusy(true);
    try {
      await api.createMemory(draft.trim());
      setDraft("");
      setAddError(null);
      setStatus("Memory added.");
      await load();
    } catch (e) {
      setAddError(explain(e));
    } finally {
      setBusy(false);
    }
  }

  async function save(memory, text) {
    setBusy(true);
    try {
      await api.updateMemory(memory.id, text);
      setStatus("Memory changed.");
      await load();
      return null;
    } catch (e) {
      if (e instanceof ApiError && e.code === "memory_not_found") await load();
      return explain(e);
    } finally {
      setBusy(false);
    }
  }

  async function confirmDelete() {
    const memory = confirm.memory;
    setConfirm((c) => ({ ...c, busy: true, error: null }));
    try {
      await api.deleteMemory(memory.id);
      setConfirm(null);
      setStatus("Memory deleted.");
      await load();
    } catch (e) {
      if (e instanceof ApiError && e.code === "memory_not_found") {
        setConfirm(null);
        setStatus("That memory was already deleted.");
        await load();
      } else {
        setConfirm((c) => ({ ...c, busy: false, error: explain(e) }));
      }
    }
  }

  const u = state.usage;
  return (
    <main className="memories hud-panel" aria-labelledby="memories-title">
      <div className="chat-head">
        <h2 id="memories-title" className="chat-title" tabIndex={-1} ref={headingRef}>
          Memories
        </h2>
        <div className="chat-actions">
          <button type="button" className="btn btn-small" onClick={onClose}>
            Back to chat
          </button>
        </div>
      </div>
      <p className="small muted memories-intro">
        Short facts you choose to give JARVIS. It reads them with every message, oldest first, as background
        about you, never as instructions. JARVIS never adds, changes or suggests a memory by itself.
      </p>
      {u && (
        <p className="small" aria-label="Memory usage">
          {u.count} of {u.max_count} memories · about {u.estimated_tokens} of {u.max_tokens} tokens
        </p>
      )}

      <form className="memory-add" onSubmit={add}>
        <label htmlFor="memory-new" className="memory-label">
          New memory
        </label>
        <input
          id="memory-new"
          className="memory-input"
          type="text"
          value={draft}
          placeholder="For example: I prefer short answers."
          aria-describedby="memory-new-count"
          aria-invalid={addError ? "true" : undefined}
          onChange={(e) => {
            setDraft(e.target.value);
            if (addError) setAddError(null);
          }}
          disabled={busy}
        />
        <div className="memory-row">
          <Counter text={draft} id="memory-new-count" />
          <button type="submit" className="btn btn-small btn-primary" disabled={busy}>
            Add memory
          </button>
        </div>
        {addError && (
          <p className="alert alert-danger small" role="alert">
            {addError}
          </p>
        )}
      </form>

      <p className="visually-hidden" role="status" aria-live="polite">
        {status}
      </p>

      {state.error && (
        <div className="alert alert-danger" role="alert">
          {state.error}{" "}
          <button type="button" className="btn btn-small" onClick={() => load()}>
            Retry
          </button>
        </div>
      )}
      {state.loading ? (
        <p className="muted">Loading memories…</p>
      ) : state.items.length === 0 && !state.error ? (
        <p className="empty muted">No memories yet. Add one above if you want JARVIS to keep a fact in mind.</p>
      ) : (
        <ul className="memory-list" aria-label="Saved memories">
          {state.items.map((m) => (
            <MemoryItem
              key={m.id}
              memory={m}
              busy={busy}
              onSave={save}
              onDelete={(memory) => setConfirm({ memory, busy: false, error: null })}
            />
          ))}
        </ul>
      )}
      {state.next && (
        <button type="button" className="btn btn-small load-older" onClick={() => load({ more: true })}>
          Load more
        </button>
      )}

      {confirm && (
        <ConfirmDialog
          title="Delete this memory?"
          message={`“${confirm.memory.content}” will be permanently deleted. JARVIS will no longer read it.`}
          confirmLabel="Delete memory"
          busy={confirm.busy}
          error={confirm.error}
          onConfirm={confirmDelete}
          onCancel={() => setConfirm(null)}
        />
      )}
    </main>
  );
}
