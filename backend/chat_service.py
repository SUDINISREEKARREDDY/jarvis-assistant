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

Run 4 (exceptions E1 + E3, approved 2026-12-09):
* ``POST /chat/stream`` (sessions only) streams a turn as Server-Sent Events: ``start``, ``delta``…,
  then exactly one of ``done`` (the same body as ``POST /chat`` with a session), ``error`` (the P0
  error shape plus ``status``) or ``cancelled``. All checks run before the stream starts, with the same
  limits, error codes and shapes as ``/chat``. The transcript is updated ONLY when the turn completes,
  with the same redaction. A client disconnect does not interrupt the turn (the P1 rule): it completes
  and is added to the transcript.
* ``POST /sessions/{id}/cancel`` cancels a streaming turn in flight: the Ollama request is closed, the
  turn is NOT added to the transcript, the locks and the chat slot are released before the response, and
  a later turn works. Idempotent: with no turn in flight it returns ``cancelled: false``. A non-streaming
  ``/chat`` turn or a save in progress is not cancellable (409 ``session_busy``), so ``/chat`` behaves
  exactly as before.

Deviation from the contract (§3.2), forced by P0: ``POST /chat`` without
``session_id`` must answer with exactly P0's three fields (P0's protected
``test_errors::test_missing_primary_falls_back`` compares the whole body), so
it is a one-shot turn: no session is created and nothing is kept. Sessions
start with ``POST /sessions``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Literal, Optional

from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from backend.context import IncompleteConversation, plan_first, turns_from_rows
from backend.errors import CATALOGUE, APIError, api_error
from backend.limits import AUTO_TITLE_CHARS, SESSION_ID_RE
from backend.ollama_service import ChatResult, OllamaError
from backend.secret_scanner import redact
from backend.sessions import ENDED, SAVE_QUESTION, Session
from backend.storage.database import StorageUnavailable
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


class StreamChatRequest(BaseModel):
    """``POST /chat/stream``: sessions only (``session_id`` is required)."""
    model_config = ConfigDict(extra="forbid")

    message: str
    session_id: str = Field(pattern=ID_PATTERN)

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str) -> str:
        return clean_text(value, field="message")


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: Optional[str] = Field(default=None, pattern=ID_PATTERN)
    # Run 7: optional reply style. "voice" appends VOICE_STYLE to the system prompt of every turn of this
    # session (one to three plain, speakable sentences). Absent or null: exactly the default behaviour.
    mode: Optional[Literal["voice"]] = None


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


def _voice_extra(st) -> str:
    """Run 10: what the voice tools can do and just did. The voice router provides it, so the agent is not imported here."""
    provide = getattr(st, "voice_extra", None)
    return provide() if provide is not None else ""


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
        voice = session is not None and session.mode == "voice"
        plan = plan_first(memories, history, message, voice=voice, voice_extra=_voice_extra(st) if voice else "")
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


# ------------------------------------------------------------------ POST /chat/stream (E1)
CANCEL_WAIT_SECONDS = 10.0
SSE_HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}


@dataclass(eq=False)
class _StreamTurn:
    """A streaming turn in flight: its task, its event queue and whether a cancel was requested."""
    queue: "asyncio.Queue[tuple]" = field(default_factory=asyncio.Queue)
    task: Optional[asyncio.Task] = None
    cancel_requested: bool = False

    def put(self, event: str, data: Dict[str, Any]) -> None:
        self.queue.put_nowait((event, data))        # never waits: bounded by the reply cap


def _stream_turns(st) -> Dict[str, _StreamTurn]:
    if not hasattr(st, "stream_turns"):
        st.stream_turns = {}
    return st.stream_turns


def _sse(event: str, data: Dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n".encode()


async def _sse_events(handle: _StreamTurn) -> AsyncIterator[bytes]:
    while True:
        event, data = await handle.queue.get()
        yield _sse(event, data)
        if event in ("done", "error", "cancelled"):
            return


@router.post("/chat/stream")
async def chat_stream(body: StreamChatRequest, request: Request) -> StreamingResponse:
    """A session turn streamed as Server-Sent Events. Every check happens before the stream starts and
    fails with the same status, code and body as ``POST /chat``."""
    st = request.app.state
    settings = st.settings
    if len(body.message) > settings.max_message_chars:
        raise APIError(422, "message_too_long",
                       f"Message is too long (maximum {settings.max_message_chars} characters).")
    slots: asyncio.Semaphore = st.chat_slots
    session = st.sessions.get(body.session_id)                     # 404
    st.sessions.check_can_chat(session)                            # 409 ended / full
    if not st.session_locks.try_acquire(session.id, "turn"):       # never waits
        raise api_error("session_busy")
    if slots.locked():
        st.session_locks.release(session.id, "turn")
        raise api_error("busy")
    await slots.acquire()            # not locked and no await since the check: does not suspend
    handle = _StreamTurn()
    try:
        handle.task = st.runner.start(_run_stream_turn(request, session, body.message, handle),
                                      name="jarvis-stream-turn")
    except BaseException:
        slots.release()
        st.session_locks.release(session.id, "turn")
        raise
    _stream_turns(st)[session.id] = handle
    return StreamingResponse(_sse_events(handle), media_type="text/event-stream", headers=SSE_HEADERS)


def _error_event(request: Request, status: int, code: str, detail: str) -> Dict[str, Any]:
    rid = request.scope.get("state", {}).get("request_id", "-")
    return {"detail": detail, "code": code, "request_id": rid, "status": status}


async def _run_stream_turn(request: Request, session: Session, message: str,
                           handle: _StreamTurn) -> Optional[Dict[str, Any]]:
    st = request.app.state
    registry = _stream_turns(st)
    try:
        started = st.clock()
        st.sessions.touch(session)
        available = session.messages_available()
        history = session.history_newest_first()
        memories = await st.db.run(load_memories)                 # read only, never written here
        voice = session.mode == "voice"
        plan = plan_first(memories, history, message, voice=voice, voice_extra=_voice_extra(st) if voice else "")
        handle.put("start", {"session_id": session.id, "turn": session.total_turns + 1})
        result: Optional[ChatResult] = None
        deltas = 0
        async with contextlib.aclosing(st.ollama.chat_stream(plan)) as stream:
            async for item in stream:
                if isinstance(item, ChatResult):
                    result = item
                else:
                    deltas += 1
                    handle.put("delta", {"text": item})
        assert result is not None
        # Lengths only: prompt and answer text are never logged.
        log.info("chat stream ok model=%s fallback=%s chars_in=%d chars_out=%d deltas=%d",
                 result.model, result.fallback_used, len(message), len(result.text), deltas)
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
        payload = ChatResponse(
            response=result.text, model=result.model, session_id=session.id,
            turn=session.total_turns, finish_reason=result.finish_reason, redacted=bool(rules),
            context=ChatContext(history_messages=history_messages,
                                history_messages_omitted=max(0, available - history_messages),
                                memories=len(memories), retried=result.retried)).model_dump()
        handle.put("done", payload)
        return payload
    except asyncio.CancelledError:
        if not handle.cancel_requested:                            # shutdown: end the stream, then let the runner see it
            status, detail = CATALOGUE["internal_error"]
            handle.put("error", _error_event(request, status, "internal_error", detail))
            raise
        log.info("stream turn cancelled (not added to the transcript)")
        handle.put("cancelled", {"session_id": session.id, "turn": session.total_turns})
        return None
    except OllamaError as e:
        handle.put("error", _error_event(request, e.status_code, e.code, e.public_message))
        return None
    except APIError as e:
        handle.put("error", _error_event(request, e.status_code, e.code, e.message))
        return None
    except (StorageUnavailable, sqlite3.DatabaseError) as e:       # as the /chat handlers map them
        log.warning("stream turn storage error type=%s", type(e).__name__)
        status, detail = CATALOGUE["storage_unavailable"]
        handle.put("error", _error_event(request, status, "storage_unavailable", detail))
        return None
    except Exception as e:                                         # type only, never the message
        log.error("stream turn failed type=%s", type(e).__name__)
        status, detail = CATALOGUE["internal_error"]
        handle.put("error", _error_event(request, status, "internal_error", detail))
        return None
    finally:
        if registry.get(session.id) is handle:
            del registry[session.id]
        st.chat_slots.release()                  # released by the task, never by the handler
        st.session_locks.release(session.id, "turn")


@router.post("/sessions/{session_id}/cancel")
async def cancel_turn(request: Request, session_id: str = SessionPath) -> Dict[str, Any]:
    """Cancel the streaming turn in flight (barge-in). Idempotent."""
    await _no_body_or_empty_object(request)
    st = request.app.state
    s = st.sessions.get(session_id)                                # 404
    handle = _stream_turns(st).get(s.id)
    if handle is None or handle.task is None or handle.task.done():
        if st.session_locks.held(s.id) is not None:                # a /chat turn or a save: not cancellable
            raise api_error("session_busy")
        return {"session_id": s.id, "cancelled": False, "turns": s.total_turns}
    handle.cancel_requested = True
    handle.task.cancel()
    await asyncio.wait({handle.task}, timeout=CANCEL_WAIT_SECONDS)   # locks are released when it ends
    return {"session_id": s.id, "cancelled": True, "turns": s.total_turns}


# ------------------------------------------------------------------ sessions
@router.post("/sessions", status_code=201)
async def create_session(body: SessionCreate, request: Request) -> JSONResponse:
    st = request.app.state
    st.sessions.check_capacity()                                   # 429 too_many_sessions
    cid = body.conversation_id
    if cid is None:
        s = st.sessions.create(mode=body.mode)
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
                               resume_turns=resume_turns, mode=body.mode)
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
