"""Chat turns and the opt-in session endpoints (docs/P1_SESSION_API.md; design §7.4, §8, §9, §10.3).

Endpoints: ``POST /chat``, ``POST /sessions``, ``GET /sessions/{id}``,
``POST /sessions/{id}/end``, ``POST /sessions/{id}/decision``.

Consent is enforced here, in the backend:
* A turn never writes to the database. Its user message and reply are redacted
  as the turn completes and only the redacted text enters the in-memory
  transcript (``backend.sessions``). The original reply is returned once, in
  the HTTP response.
* The only write is ``repositories.save_session``, called only for a decision
  whose ``save`` is the JSON boolean ``true`` on an ended session. It is one
  transaction and re-scans the text. ``saved: true`` is returned only after it
  committed; any failure leaves the session ``ended`` and reports the failure.
* Memories are read for prompts and never written from here.

A turn (and a save) runs as its own task that owns the session's turn lock and
the chat slot, so a client disconnect never interrupts it halfway.

Deviation from the contract (§3.2), forced by P0: ``POST /chat`` without
``session_id`` must answer with exactly P0's three fields (P0's protected
``test_errors::test_missing_primary_falls_back`` compares the whole body), so
it is a one-shot turn: no session is created and nothing is kept. Sessions
start with ``POST /sessions``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from backend.context import IncompleteConversation, plan_first, turns_from_rows
from backend.errors import APIError, api_error
from backend.limits import AUTO_TITLE_CHARS, SESSION_ID_RE
from backend.secret_scanner import redact
from backend.sessions import ENDED, SAVE_QUESTION, Session
from backend.storage.repositories import (ConversationChanged, SavedTurn, load_memories,
                                          load_resume_context, save_session)
from backend.validation import clean_text

logger = logging.getLogger("jarvis")                  # P0's "chat ok" line keeps its logger
log = logging.getLogger("jarvis.chat")

ID_PATTERN = SESSION_ID_RE                             # session and conversation ids: 32 hex
router = APIRouter()


# ------------------------------------------------------------------ schemas
class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str
    session_id: Optional[str] = Field(default=None, pattern=ID_PATTERN)

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str) -> str:
        return clean_text(value, field="message")


class ChatContext(BaseModel):
    history_messages: int
    history_messages_omitted: int
    memories: int
    retried: bool


class ChatResponse(BaseModel):
    assistant: str = "JARVIS"
    response: str
    model: str
    session_id: str
    turn: int
    finish_reason: str
    redacted: bool
    context: ChatContext


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: Optional[str] = Field(default=None, pattern=ID_PATTERN)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    save: StrictBool                                    # true/false only; "yes", 1, null → 422


SessionPath = Path(pattern=ID_PATTERN)


def title_from(redacted_text: str) -> str:
    """Auto title: the first 60 characters of the redacted message, whitespace collapsed."""
    collapsed = " ".join(redacted_text.split())
    if len(collapsed) <= AUTO_TITLE_CHARS:
        return collapsed
    return collapsed[:AUTO_TITLE_CHARS].rstrip() + "…"


async def _no_body_or_empty_object(request: Request) -> None:
    """``/end`` takes no fields: accept no body, or an empty JSON object. Anything else
    (a form post, text, fields) is 422, so a form can't trigger it (design §7.1)."""
    raw = await request.body()
    ctype = request.headers.get("content-type", "")
    if not raw:
        if ctype and not ctype.lower().startswith("application/json"):
            raise _invalid_body()
        return
    if not ctype.lower().startswith("application/json"):
        raise _invalid_body()
    try:
        value = json.loads(raw)
    except ValueError:
        raise _invalid_body() from None
    if value != {} or not isinstance(value, dict):
        raise _invalid_body()


def _invalid_body() -> APIError:
    return APIError(422, "invalid_request", "Invalid request.",
                    errors=[{"loc": ["body"], "msg": "expected no body or an empty JSON object",
                             "type": "value_error"}])


def _session_view(request: Request, s: Session) -> Dict[str, Any]:
    st = request.app.state
    return {"session_id": s.id, "state": s.state, "conversation_id": s.conversation_id,
            "resumed": s.resumed, "turns": s.total_turns,
            "expires_in_seconds": st.sessions.expires_in(s)}


# ------------------------------------------------------------------ POST /chat
@router.post("/chat")
async def chat(body: ChatRequest, request: Request) -> Dict[str, Any]:
    """With ``session_id``: a turn in that session (full response). Without it: a P0-style
    one-shot turn. It creates no session, keeps nothing, and returns exactly P0's fields
    ``{assistant, response, model}`` (P0's tests require that exact shape)."""
    st = request.app.state
    settings = st.settings
    if len(body.message) > settings.max_message_chars:
        raise APIError(422, "message_too_long",
                       f"Message is too long (maximum {settings.max_message_chars} characters).")
    slots: asyncio.Semaphore = st.chat_slots
    session: Optional[Session] = None
    if body.session_id is not None:
        session = st.sessions.get(body.session_id)                 # 404
        st.sessions.check_can_chat(session)                        # 409 ended / full
        if not st.session_locks.try_acquire(session.id, "turn"):   # never waits
            raise api_error("session_busy")
    if slots.locked():                                             # P0 check, unchanged
        if session is not None:
            st.session_locks.release(session.id, "turn")
        raise api_error("busy")
    await slots.acquire()            # not locked and no await since the check: does not suspend
    try:
        task = st.runner.start(_run_turn(request, session, body.message))
    except BaseException:
        slots.release()
        if session is not None:
            st.session_locks.release(session.id, "turn")
        raise
    try:
        return await asyncio.shield(task)        # the turn's own errors propagate unchanged
    except asyncio.CancelledError:
        st.runner.mark_orphaned(task)            # the handler was cancelled; the turn continues
        raise


async def _run_turn(request: Request, session: Optional[Session], message: str) -> Dict[str, Any]:
    st = request.app.state
    try:
        started = st.clock()
        history = []
        available = 0
        if session is not None:
            st.sessions.touch(session)
            available = session.messages_available()
            history = session.history_newest_first()
        memories = await st.db.run(load_memories)                 # read only, never written here
        plan = plan_first(memories, history, message)
        result = await st.ollama.chat(plan)
        # Lengths only: prompt and answer text are never logged (P0 line, word for word).
        logger.info("chat ok model=%s fallback=%s chars_in=%d chars_out=%d",
                    result.model, result.fallback_used, len(message), len(result.text))
        if session is None:
            return {"assistant": "JARVIS", "response": result.text, "model": result.model}
        user_saved, u_rules = redact(message)                      # before it enters the transcript
        asst_saved, a_rules = redact(result.text)
        session.turns.append(SavedTurn(
            user=user_saved, assistant=asst_saved, user_redacted=bool(u_rules),
            assistant_redacted=bool(a_rules), model=result.model, finish_reason=result.finish_reason,
            prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
            user_at=started, assistant_at=max(started, st.clock())))
        st.sessions.touch(session)
        rules = u_rules + a_rules
        if rules:
            log.info("turn redacted redactions=%d rules=%s", len(rules), ",".join(sorted(set(rules))))
        history_messages = 2 * len(result.plan.history)
        return ChatResponse(
            response=result.text, model=result.model, session_id=session.id,
            turn=session.total_turns, finish_reason=result.finish_reason,
            redacted=bool(rules),
            context=ChatContext(history_messages=history_messages,
                                history_messages_omitted=max(0, available - history_messages),
                                memories=len(memories), retried=result.retried)).model_dump()
    finally:
        st.chat_slots.release()                  # released by the task, never by the handler
        if session is not None:
            st.session_locks.release(session.id, "turn")


# ------------------------------------------------------------------ sessions
@router.post("/sessions", status_code=201)
async def create_session(body: SessionCreate, request: Request) -> JSONResponse:
    st = request.app.state
    st.sessions.check_capacity()                                   # 429 too_many_sessions
    cid = body.conversation_id
    if cid is None:
        s = st.sessions.create()
        return JSONResponse(_session_view(request, s), status_code=201)
    if not st.gate.try_acquire(cid, "session"):                    # open elsewhere, renaming, deleting
        raise api_error("conversation_busy")
    try:
        ctx = await st.db.run(load_resume_context, cid)            # 404 conversation_not_found
        if ctx.incomplete:
            raise api_error("conversation_incomplete")
        try:
            resume_turns = tuple(turns_from_rows(ctx.rows_newest_first))
        except IncompleteConversation:
            raise api_error("conversation_incomplete") from None
        s = st.sessions.create(conversation_id=cid, base_last_id=ctx.last_message_id,
                               base_message_count=ctx.conversation.message_count,
                               resume_turns=resume_turns)
    except BaseException:
        st.gate.release(cid, "session")
        raise
    return JSONResponse(_session_view(request, s), status_code=201)


@router.get("/sessions/{session_id}")
async def get_session(request: Request, session_id: str = SessionPath) -> Dict[str, Any]:
    st = request.app.state
    s = st.sessions.get(session_id)                                # does not count as activity
    messages: List[Dict[str, Any]] = []
    for t in s.turns:
        messages.append({"role": "user", "content": str(t.user), "redacted": t.user_redacted})
        messages.append({"role": "assistant", "content": str(t.assistant),
                         "redacted": t.assistant_redacted})
    return {**_session_view(request, s), "messages": messages}


@router.post("/sessions/{session_id}/end")
async def end_session(request: Request, session_id: str = SessionPath) -> Dict[str, Any]:
    await _no_body_or_empty_object(request)
    st = request.app.state
    s = st.sessions.get(session_id)
    if st.session_locks.held(s.id) is not None:
        raise api_error("session_busy")
    if s.new_turns == 0:                                           # D5: nothing to save
        turns = s.total_turns
        st.sessions.discard(s, reason="empty")
        return {"session_id": s.id, "state": "discarded", "turns": turns, "question": None,
                "default": "no"}
    st.sessions.end(s)                                             # idempotent
    return {"session_id": s.id, "state": ENDED, "turns": s.total_turns, "question": SAVE_QUESTION,
            "default": "no"}


@router.post("/sessions/{session_id}/decision")
async def decide(body: DecisionRequest, request: Request,
                 session_id: str = SessionPath) -> Dict[str, Any]:
    st = request.app.state
    s = st.sessions.get(session_id)
    if s.state != ENDED:
        raise api_error("session_not_ended")
    if not st.session_locks.try_acquire(s.id, "decision"):
        raise api_error("session_busy")
    st.sessions.touch(s)
    if body.save is not True:
        try:
            st.sessions.discard(s, reason="declined")
        finally:
            st.session_locks.release(s.id, "decision")
        return {"saved": False, "discarded": True}
    try:
        task = st.runner.start(_save(request, s), name="jarvis-save")
    except BaseException:
        st.session_locks.release(s.id, "decision")
        raise
    try:
        conversation_id, message_count, created = await asyncio.shield(task)
    except asyncio.CancelledError:
        st.runner.mark_orphaned(task)            # the save finishes; the session is removed if it committed
        raise
    return {"saved": True, "conversation_id": conversation_id, "message_count": message_count,
            "created": created}


async def _save(request: Request, s: Session):
    st = request.app.state
    try:
        turns = list(s.turns)
        if s.resumed:
            cid, title = s.conversation_id, None
        else:
            cid, title = uuid.uuid4().hex, title_from(turns[0].user)
        try:
            result = await st.db.run(save_session, cid, s.base_last_id, s.resumed, title, turns,
                                     st.clock())
        except ConversationChanged:
            raise api_error("conversation_changed") from None
        # Committed. Only now is the session gone and success reported.
        message_count = s.base_message_count + len(result.message_ids)
        redacted = sum(1 for t in turns if t.user_redacted or t.assistant_redacted)
        st.sessions.discard(s, reason="saved")
        log.info("session saved created=%s turns=%d redacted_turns=%d", result.created, len(turns),
                 redacted)
        return result.conversation_id, message_count, result.created
    except BaseException as e:
        log.warning("session save failed: %s (nothing was saved; session kept)", type(e).__name__)
        raise
    finally:
        st.session_locks.release(s.id, "decision")
