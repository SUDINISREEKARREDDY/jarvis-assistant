import { useCallback, useEffect, useRef, useState } from "react";
import { NETWORK_ERROR } from "./api.js";
import { clearSessionId, loadSessionId, saveSessionId } from "./sessionStore.js";
import ArcReactor from "./components/ArcReactor.jsx";
import Composer from "./components/Composer.jsx";
import ConfirmDialog from "./components/ConfirmDialog.jsx";
import MessageList from "./components/MessageList.jsx";
import SaveDialog from "./components/SaveDialog.jsx";
import SavedList from "./components/SavedList.jsx";
import MicIndicator from "./components/MicIndicator.jsx";
import StatusPanel from "./components/StatusPanel.jsx";
import { useVoiceStatus } from "./voice.js";

const EMPTY_LIST = { items: [], next: null, error: null };

function sessionFrom(data, idleWindow, newTurns = 0) {
  return {
    id: data.session_id,
    state: data.state,
    conversationId: data.conversation_id,
    resumed: data.resumed,
    turns: data.turns,
    newTurns,
    idleWindow,
    expiresAt: Date.now() + data.expires_in_seconds * 1000,
    expired: false,
  };
}

const storedMessage = (m) => ({
  key: `s${m.id}`,
  role: m.role,
  content: m.content,
  redacted: m.redacted,
  stored: true,
});

function useSecondsLeft(expiresAt, active) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return undefined;
    setNow(Date.now());
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [active, expiresAt]);
  return expiresAt ? Math.max(0, Math.ceil((expiresAt - now) / 1000)) : 0;
}

export default function App({ initialApi, makeDemoApi }) {
  const [api, setApi] = useState(initialApi);
  const voice = useVoiceStatus(api);
  const [health, setHealth] = useState(null);
  const [offline, setOffline] = useState(false);
  const [session, setSession] = useState(null);
  const [messages, setMessages] = useState([]);
  const [viewing, setViewing] = useState(null);
  const [olderBefore, setOlderBefore] = useState(null);
  const [pending, setPending] = useState(false);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);
  const [dialog, setDialog] = useState(null);
  const [list, setList] = useState(EMPTY_LIST);
  const [statusOpen, setStatusOpen] = useState(true);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [lastModel, setLastModel] = useState(null);
  const keySeq = useRef(0);
  const nextKey = () => `m${keySeq.current++}`;
  const sidebarToggle = useRef(null);

  // Work still in flight when the App unmounts (a closed tab, or the next test) must never
  // touch sessionStorage: it would forget or overwrite a session that is not this App's.
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  const forgetSessionId = () => {
    if (alive.current) clearSessionId();
  };
  const rememberSessionId = (id) => {
    if (alive.current) saveSessionId(id);
  };

  // Escape closes the saved-conversations drawer (narrow windows) and returns focus to its toggle.
  useEffect(() => {
    if (!sidebarOpen) return undefined;
    const onKey = (e) => {
      if (e.key === "Escape" && !e.defaultPrevented) {
        setSidebarOpen(false);
        sidebarToggle.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [sidebarOpen]);

  const remaining = useSecondsLeft(session?.expiresAt, Boolean(session && !session.expired));

  // ---------------------------------------------------------------- loading
  const checkHealth = useCallback(async () => {
    try {
      const h = await api.health();
      setHealth({ status: h.status, model: h.models?.primary?.name ?? null });
      setOffline(false);
      return true;
    } catch (e) {
      if (e.code === NETWORK_ERROR) {
        setOffline(true);
        setHealth({ status: "offline", model: null });
      }
      return false;
    }
  }, [api]);

  const refreshList = useCallback(async () => {
    try {
      const r = await api.listConversations();
      setList({ items: r.items, next: r.next_cursor, error: null });
    } catch (e) {
      setList((l) => ({ ...l, error: `Saved conversations could not be loaded: ${e.detail}` }));
    }
  }, [api]);

  async function loadMore() {
    try {
      const r = await api.listConversations(list.next);
      setList((l) => ({ items: [...l.items, ...r.items], next: r.next_cursor, error: null }));
    } catch (e) {
      setList((l) => ({ ...l, error: `More conversations could not be loaded: ${e.detail}` }));
    }
  }

  async function showConversation(conv) {
    const r = await api.listMessages(conv.id);
    setMessages(r.items.map(storedMessage));
    setOlderBefore(r.next_before);
    setViewing({ id: conv.id, title: conv.title ?? null });
  }

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const reachable = await checkHealth();
      if (cancelled || !reachable) return;
      await refreshList();
      if (cancelled || api.mode !== "live") return;
      const id = loadSessionId();
      if (!id) return;
      try {
        const s = await api.getSession(id);
        if (cancelled) return;
        const restored = sessionFrom(s, null, s.messages.length / 2);
        if (s.resumed) {
          const r = await api.listMessages(s.conversation_id);
          setOlderBefore(r.next_before);
          setViewing({ id: s.conversation_id, title: null });
          setMessages([
            ...r.items.map(storedMessage),
            ...s.messages.map((m, i) => ({ key: `r${i}`, role: m.role, content: m.content, redacted: m.redacted })),
          ]);
        } else {
          setMessages(s.messages.map((m, i) => ({ key: `r${i}`, role: m.role, content: m.content, redacted: m.redacted })));
        }
        setSession(restored);
        setNotice("Your unsaved chat was restored.");
        if (s.state === "ended") {
          setDialog({ type: "save", question: null, busy: false, error: null });
        }
      } catch (e) {
        if (cancelled) return;
        if (e.code === "session_not_found") {
          forgetSessionId();
          setNotice("Your previous chat was not saved: it expired or JARVIS restarted, so its messages were discarded.");
        } else {
          setError(`Your previous chat could not be restored: ${e.detail}`);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [api, checkHealth, refreshList]);

  // A session that ran out of idle time is gone on the backend: say so honestly.
  useEffect(() => {
    if (session && !session.expired && remaining === 0) {
      forgetSessionId();
      setDialog((d) => (d?.type === "save" ? null : d));
      setSession((s) => (s ? { ...s, expired: true } : s));
      setError("This chat expired after inactivity. JARVIS discarded its unsaved messages; nothing was saved.");
    }
  }, [remaining, session]);

  // ---------------------------------------------------------------- helpers
  function sessionGone(message) {
    forgetSessionId();
    setSession(null);
    setDialog(null);
    setMessages([]);
    setViewing(null);
    setError(message);
  }

  function handleError(e, what) {
    if (e.code === "session_not_found") {
      sessionGone("This chat expired or JARVIS restarted. Its unsaved messages were discarded; nothing was saved.");
      return;
    }
    if (e.code === NETWORK_ERROR) setOffline(true);
    setError(`${what}: ${e.detail}`);
  }

  async function afterSessionClosed() {
    forgetSessionId();
    setSession(null);
    if (viewing) {
      try {
        await showConversation(viewing);
      } catch (e) {
        setMessages([]);
        setViewing(null);
        setError(`The saved conversation could not be loaded: ${e.detail}`);
      }
    } else {
      setMessages([]);
    }
  }

  // ---------------------------------------------------------------- chat
  async function send(text) {
    const message = text.trim();
    if (!message || pending) return;
    if (session && (session.state !== "active" || session.expired)) return;
    setError(null);
    setNotice(null);
    const userKey = nextKey();
    setMessages((m) => [...m, { key: userKey, role: "user", content: message, redacted: false, pending: true }]);
    setDraft("");
    setPending(true);
    try {
      let s = session;
      if (!s) {
        const created = await api.createSession();
        s = sessionFrom(created, created.expires_in_seconds);
        rememberSessionId(s.id);
        setSession(s);
      }
      const r = await api.chat(s.id, message);
      setMessages((m) => [
        ...m.map((x) => (x.key === userKey ? { ...x, pending: false, redacted: r.redacted } : x)),
        { key: nextKey(), role: "assistant", content: r.response, redacted: false },
      ]);
      setLastModel(r.model);
      let idleWindow = s.idleWindow;
      let expiresAt = idleWindow ? Date.now() + idleWindow * 1000 : s.expiresAt;
      if (!idleWindow) {
        try {
          const fresh = await api.getSession(s.id); // just touched: remaining = the full window
          idleWindow = fresh.expires_in_seconds;
          expiresAt = Date.now() + idleWindow * 1000;
        } catch {
          /* the countdown stays approximate */
        }
      }
      setSession((prev) =>
        prev && prev.id === s.id
          ? { ...prev, turns: r.turn, newTurns: prev.newTurns + 1, idleWindow, expiresAt }
          : prev,
      );
    } catch (e) {
      setMessages((m) => m.filter((x) => x.key !== userKey));
      setDraft(message);
      handleError(e, "The message was not answered");
    } finally {
      setPending(false);
    }
  }

  async function finish() {
    if (!session || pending) return;
    setError(null);
    setNotice(null);
    try {
      const r = await api.endSession(session.id);
      if (r.state === "discarded") {
        await afterSessionClosed();
        setNotice("Nothing new was said, so there was nothing to save.");
        return;
      }
      setSession((s) => ({ ...s, state: "ended" }));
      setDialog({ type: "save", question: r.question, busy: false, error: null });
    } catch (e) {
      handleError(e, "The chat could not be finished");
    }
  }

  async function decide(save) {
    if (!session || dialog?.busy) return;
    setDialog((d) => ({ ...d, busy: true, error: null }));
    try {
      const r = await api.decide(session.id, save === true);
      setDialog(null);
      forgetSessionId();
      setSession(null);
      if (r.saved) {
        setNotice(r.created ? "Conversation saved on this computer." : "The new messages were added to the saved conversation.");
        await refreshList();
        try {
          await showConversation({ id: r.conversation_id, title: viewing?.title ?? null });
        } catch {
          setMessages([]);
          setViewing(null);
        }
      } else {
        await afterSessionClosed();
        setNotice("Discarded. Nothing was saved.");
      }
    } catch (e) {
      if (e.code === "session_not_found") {
        sessionGone("This chat expired before your answer arrived, so nothing was saved.");
        return;
      }
      setDialog((d) => ({
        ...d,
        busy: false,
        error: save
          ? `Saving failed — nothing was saved. ${e.detail} You can try again, or choose No to discard.`
          : `The chat could not be discarded: ${e.detail}`,
      }));
    }
  }

  // ---------------------------------------------------------------- saved conversations
  function blockedBySession() {
    if (session && !session.expired) {
      setNotice("Finish the current chat first (Finish chat), then open another one.");
      return true;
    }
    return false;
  }

  async function open(conv) {
    if (blockedBySession()) return;
    setError(null);
    setNotice(null);
    setSidebarOpen(false);
    if (session?.expired) setSession(null);
    try {
      await showConversation(conv);
    } catch (e) {
      handleError(e, "The conversation could not be opened");
      if (e.code === "conversation_not_found") refreshList();
    }
  }

  async function loadOlder() {
    if (!viewing || !olderBefore) return;
    try {
      const r = await api.listMessages(viewing.id, olderBefore);
      setMessages((m) => [...r.items.map(storedMessage), ...m]);
      setOlderBefore(r.next_before);
    } catch (e) {
      handleError(e, "Earlier messages could not be loaded");
    }
  }

  async function continueChat() {
    if (!viewing || session) return;
    setError(null);
    setNotice(null);
    try {
      const created = await api.createSession(viewing.id);
      const s = sessionFrom(created, created.expires_in_seconds);
      rememberSessionId(s.id);
      setSession(s);
    } catch (e) {
      handleError(e, "This conversation cannot be continued");
    }
  }

  function newChat() {
    setSidebarOpen(false);
    if (session && !session.expired) {
      finish();
      return;
    }
    setSession(null);
    setViewing(null);
    setMessages([]);
    setOlderBefore(null);
    setError(null);
    setNotice(null);
  }

  async function confirmDelete() {
    const conv = dialog.conversation;
    setDialog((d) => ({ ...d, busy: true, error: null }));
    try {
      await api.deleteConversation(conv.id);
      setDialog(null);
      if (viewing?.id === conv.id) {
        setViewing(null);
        setMessages([]);
      }
      setNotice(`Deleted “${conv.title}”.`);
      await refreshList();
    } catch (e) {
      if (e.code === "conversation_not_found") {
        setDialog(null);
        setNotice("That conversation was already deleted.");
        await refreshList();
        return;
      }
      setDialog((d) => ({ ...d, busy: false, error: e.detail }));
    }
  }

  function switchToDemo() {
    setApi(makeDemoApi());
    setSession(null);
    setMessages([]);
    setViewing(null);
    setList(EMPTY_LIST);
    setError(null);
    setNotice("Demo mode: canned replies, nothing is sent to a model and nothing is stored.");
  }

  // ---------------------------------------------------------------- render
  const active = session && !session.expired;
  const canChat = !session || (session.state === "active" && !session.expired);
  const title = viewing
    ? viewing.title || list.items.find((c) => c.id === viewing.id)?.title || "Saved conversation"
    : "New chat";
  let composerReason = null;
  if (session?.expired) composerReason = "This chat expired. Start a new chat.";
  else if (session?.state === "ended") composerReason = "This chat has ended.";
  else if (viewing && !session) composerReason = "Choose “Continue this chat” to add to it.";
  const composerDisabled = pending || !canChat || (viewing && !session);

  return (
    <div className="app">
      <a className="skip-link" href="#composer-input">
        Skip to message box
      </a>
      <header className="topbar">
        <button
          type="button"
          ref={sidebarToggle}
          className="btn btn-icon sidebar-toggle"
          aria-expanded={sidebarOpen}
          aria-controls="saved-sidebar"
          aria-label={sidebarOpen ? "Hide saved conversations" : "Show saved conversations"}
          onClick={() => setSidebarOpen((v) => !v)}
        >
          ☰
        </button>
        <ArcReactor />
        <h1 className="brand">
          J.A.R.V.I.S <span className="brand-sub">local assistant</span>
        </h1>
        {api.mode === "demo" && <span className="badge badge-warn">Demo mode</span>}
        <MicIndicator voice={voice.voice} onControl={voice.control} busy={voice.busy} />
      </header>

      {offline && api.mode === "live" && (
        <div className="banner alert alert-warning" role="alert">
          <span>JARVIS’s backend is not reachable. Start it with ./run.sh, then retry.</span>
          <span className="banner-actions">
            <button type="button" className="btn btn-small" onClick={() => checkHealth().then((ok) => ok && refreshList())}>
              Retry
            </button>
            <button type="button" className="btn btn-small" onClick={switchToDemo}>
              Use demo mode
            </button>
          </span>
        </div>
      )}

      <div className={`layout${statusOpen ? "" : " status-collapsed"}`}>
        <SavedList
          list={list}
          activeId={viewing?.id}
          open={sidebarOpen}
          onOpen={open}
          onDelete={(c) => {
            if (session?.conversationId === c.id && !session.expired) {
              setNotice("Finish the chat that is using this conversation first.");
              return;
            }
            setDialog({ type: "delete", conversation: c, busy: false, error: null });
          }}
          onLoadMore={loadMore}
          onNewChat={newChat}
        />

        <main className="chat hud-panel" aria-labelledby="chat-title">
          <div className="chat-head">
            <h2 id="chat-title" className="chat-title">
              {title}
            </h2>
            <div className="chat-actions">
              {viewing && !session && (
                <>
                  <button type="button" className="btn btn-small" onClick={continueChat}>
                    Continue this chat
                  </button>
                  <button
                    type="button"
                    className="btn btn-small btn-danger"
                    onClick={() =>
                      setDialog({ type: "delete", conversation: { id: viewing.id, title }, busy: false, error: null })
                    }
                  >
                    Delete
                  </button>
                </>
              )}
              {active && session.state === "active" && (
                <button type="button" className="btn btn-small btn-primary" onClick={finish} disabled={pending}>
                  Finish chat
                </button>
              )}
            </div>
          </div>
          {notice && (
            <p className="alert alert-info" role="status">
              {notice}
            </p>
          )}
          {error && (
            <p className="alert alert-danger" role="alert">
              {error}
            </p>
          )}
          <MessageList
            messages={messages}
            pending={pending}
            canLoadOlder={Boolean(viewing && olderBefore)}
            onLoadOlder={loadOlder}
            emptyHint="Ask JARVIS anything. This chat is kept only in memory until you finish it and choose to save."
          />
          <Composer
            value={draft}
            onChange={setDraft}
            onSend={send}
            disabled={Boolean(composerDisabled)}
            disabledReason={composerReason}
          />
        </main>

        <StatusPanel
          open={statusOpen}
          onToggle={() => setStatusOpen((v) => !v)}
          mode={api.mode}
          health={health}
          model={lastModel || health?.model}
          session={session}
          remaining={remaining}
          voice={voice.supported ? voice : null}
        />
      </div>

      {dialog?.type === "save" && (
        <SaveDialog question={dialog.question} busy={dialog.busy} error={dialog.error} onDecide={decide} />
      )}
      {dialog?.type === "delete" && (
        <ConfirmDialog
          title="Delete this conversation?"
          message={`“${dialog.conversation.title}” and all its messages will be permanently deleted from this computer.`}
          confirmLabel="Delete permanently"
          busy={dialog.busy}
          error={dialog.error}
          onConfirm={confirmDelete}
          onCancel={() => setDialog(null)}
        />
      )}
    </div>
  );
}
