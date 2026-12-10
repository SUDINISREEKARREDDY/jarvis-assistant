"""In-memory chat sessions (opt-in storage; docs/P1_SESSION_API.md).

A session's transcript exists ONLY in this process's memory. It is written to
SQLite only by an explicit "yes" decision (``chat_service``). Ending without a
decision, idle expiry, shutdown, a restart or a crash discards it.

* Session IDs: 32 hex characters from ``secrets`` (CSPRNG). They are never
  logged (paths in the access log are masked in ``backend.main``).
* States: ``active`` (chat allowed) → ``ended`` (the save question was asked)
  → removed (decided, discarded or expired).
* Idle expiry uses the injected clock (``app.state.clock``, unix ms) and
  ``Settings.session_idle_seconds``. A session whose turn lock is held (a reply
  or a save is running) is never expired.
* Only redacted text is kept: each turn is redacted as it completes, before it
  is added (``SavedTurn`` holds ``RedactedText``).
* A session that resumed a saved conversation holds that conversation's lock
  (rename/delete get 409) until the session is removed.
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from backend.concurrency import KeyedGate
from backend.context import StoredTurn
from backend.errors import api_error
from backend.limits import MAX_TURNS_PER_SESSION
from backend.storage.repositories import SavedTurn

log = logging.getLogger("jarvis.sessions")

ACTIVE, ENDED = "active", "ended"
SAVE_QUESTION = "Would you like to save this conversation?"


@dataclass(eq=False)
class Session:
    id: str
    created_at: int
    last_active: int
    state: str = ACTIVE
    conversation_id: Optional[str] = None        # set when the session resumed a saved conversation
    base_last_id: Optional[int] = None           # last message id of the resumed conversation
    base_message_count: int = 0                  # messages already saved in the resumed conversation
    resume_turns: Tuple[StoredTurn, ...] = ()    # its newest saved turns (redacted), newest first
    turns: List[SavedTurn] = field(default_factory=list)   # this session's own turns (redacted)
    discarded: bool = False
    mode: Optional[str] = None                   # Run 7: "voice" = speakable reply style; None = default

    @property
    def resumed(self) -> bool:
        return self.conversation_id is not None

    @property
    def new_turns(self) -> int:
        return len(self.turns)

    @property
    def total_turns(self) -> int:
        """Saved turns of the resumed conversation plus this session's new turns."""
        return self.base_message_count // 2 + len(self.turns)

    def history_newest_first(self) -> List[StoredTurn]:
        own = [StoredTurn(str(t.user), str(t.assistant), t.user_redacted or t.assistant_redacted)
               for t in reversed(self.turns)]
        return own + list(self.resume_turns)

    def messages_available(self) -> int:
        return self.base_message_count + 2 * len(self.turns)


class SessionManager:
    def __init__(self, *, idle_seconds: int, max_sessions: int, clock: Callable[[], int],
                 conversation_gate: KeyedGate, session_locks: KeyedGate) -> None:
        self._idle_ms = idle_seconds * 1000
        self._max = max_sessions
        self._clock = clock
        self._gate = conversation_gate
        self._locks = session_locks
        self._sessions: Dict[str, Session] = {}

    # ------------------------------------------------------------------ lifecycle
    def __len__(self) -> int:
        return len(self._sessions)

    def check_capacity(self) -> None:
        self.sweep()
        if len(self._sessions) >= self._max:
            raise api_error("too_many_sessions")

    def create(self, *, conversation_id: Optional[str] = None, base_last_id: Optional[int] = None,
               base_message_count: int = 0,
               resume_turns: Tuple[StoredTurn, ...] = (), mode: Optional[str] = None) -> Session:
        """Register a new session. For a resumed conversation the caller already holds its
        conversation lock with kind "session"; the session now owns it."""
        self.check_capacity()
        now = self._clock()
        sid = secrets.token_hex(16)
        while sid in self._sessions:                       # practically unreachable
            sid = secrets.token_hex(16)
        s = Session(sid, now, now, conversation_id=conversation_id, base_last_id=base_last_id,
                    base_message_count=base_message_count, resume_turns=resume_turns, mode=mode)
        self._sessions[sid] = s
        log.info("session started resumed=%s open_sessions=%d", s.resumed, len(self._sessions))
        return s

    def _expired(self, s: Session, now: int) -> bool:
        return now - s.last_active >= self._idle_ms and self._locks.held(s.id) is None

    def get(self, sid: str) -> Session:
        """The open session, or 404 session_not_found (unknown, decided, discarded or expired)."""
        s = self._sessions.get(sid)
        if s is None:
            raise api_error("session_not_found")
        if self._expired(s, self._clock()):
            self.discard(s, reason="idle")
            raise api_error("session_not_found")
        return s

    def touch(self, s: Session) -> None:
        s.last_active = max(s.last_active, self._clock())

    def expires_in(self, s: Session) -> int:
        remaining = self._idle_ms - (self._clock() - s.last_active)
        return max(0, remaining // 1000)

    def check_can_chat(self, s: Session) -> None:
        if s.state != ACTIVE:
            raise api_error("session_ended")
        if len(s.turns) >= MAX_TURNS_PER_SESSION:
            raise api_error("session_full")

    def end(self, s: Session) -> None:
        s.state = ENDED
        self.touch(s)

    def discard(self, s: Session, *, reason: str) -> None:
        """Forget the session and its transcript; release the resumed conversation's lock."""
        if self._sessions.get(s.id) is not s:
            return
        del self._sessions[s.id]
        s.discarded = True
        s.turns.clear()                                    # drop the transcript text now
        s.resume_turns = ()
        if s.conversation_id is not None and self._gate.held(s.conversation_id) == "session":
            self._gate.release(s.conversation_id, "session")
        log.info("session closed reason=%s open_sessions=%d", reason, len(self._sessions))

    def sweep(self) -> int:
        now = self._clock()
        expired = [s for s in self._sessions.values() if self._expired(s, now)]
        for s in expired:
            self.discard(s, reason="idle")
        return len(expired)

    def discard_all(self, *, reason: str) -> int:
        sessions = list(self._sessions.values())
        for s in sessions:
            self.discard(s, reason=reason)
        return len(sessions)
