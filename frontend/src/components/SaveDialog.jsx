import { useRef, useState } from "react";
import Modal from "./Modal.jsx";

// The save question after "Finish chat". "No" is preselected; Escape answers No.
// The answer sent to the backend is a strict boolean.
export default function SaveDialog({ question, busy, error, onDecide }) {
  const [choice, setChoice] = useState("no");
  const confirmRef = useRef(null);

  function submit(event) {
    event.preventDefault();
    if (!busy) onDecide(choice === "yes");
  }

  return (
    <Modal
      titleId="save-title"
      describedById="save-help"
      initialFocusRef={confirmRef}
      onEscape={() => {
        if (!busy) onDecide(false);
      }}
    >
      <form onSubmit={submit}>
        <h2 id="save-title" className="modal-title">
          {question || "Would you like to save this conversation?"}
        </h2>
        <p id="save-help" className="muted">
          Nothing has been saved yet. If you choose No, this chat is discarded.
        </p>
        <fieldset className="choices" disabled={busy}>
          <legend className="visually-hidden">Save this conversation?</legend>
          <label className="choice">
            <input
              type="radio"
              name="save"
              value="no"
              checked={choice === "no"}
              onChange={() => setChoice("no")}
            />
            <span>No — discard it</span>
          </label>
          <label className="choice">
            <input
              type="radio"
              name="save"
              value="yes"
              checked={choice === "yes"}
              onChange={() => setChoice("yes")}
            />
            <span>Yes — save it on this computer</span>
          </label>
        </fieldset>
        {error && (
          <p className="alert alert-danger" role="alert">
            {error}
          </p>
        )}
        <div className="modal-actions">
          <button ref={confirmRef} type="submit" className="btn btn-primary" disabled={busy}>
            {busy ? "Working…" : "Confirm"}
          </button>
        </div>
        <p className="muted small">Esc = No</p>
      </form>
    </Modal>
  );
}
