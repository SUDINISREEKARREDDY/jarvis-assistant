import { useRef } from "react";
import Modal from "./Modal.jsx";

// Confirmation for destructive actions. "Cancel" has the focus; Escape cancels.
export default function ConfirmDialog({ title, message, confirmLabel, busy, error, onConfirm, onCancel }) {
  const cancelRef = useRef(null);
  return (
    <Modal
      titleId="confirm-title"
      describedById="confirm-message"
      initialFocusRef={cancelRef}
      tone="danger"
      onEscape={() => {
        if (!busy) onCancel();
      }}
    >
      <h2 id="confirm-title" className="modal-title">
        {title}
      </h2>
      <p id="confirm-message">{message}</p>
      {error && (
        <p className="alert alert-warning" role="alert">
          {error}
        </p>
      )}
      <div className="modal-actions">
        <button ref={cancelRef} type="button" className="btn" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        <button type="button" className="btn btn-danger" onClick={onConfirm} disabled={busy}>
          {busy ? "Deleting…" : confirmLabel}
        </button>
      </div>
    </Modal>
  );
}
