"""Saved conversations (design §7.6–§7.10). Read, rename, delete; created only by a session save."""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.api.common import (BeforeQuery, ConversationId, CursorQuery, decode_cursor, encode_cursor,
                                iso, limit_query, reject_secret)
from backend.concurrency import run_owned
from backend.limits import TITLE_MAX_CHARS
from backend.storage.repositories import (ConversationRow, MessageRow, checkpoint_truncate,
                                          delete_conversation, get_conversation, list_conversations,
                                          list_messages, rename_conversation)
from backend.validation import clean_text

router = APIRouter()
log = logging.getLogger("jarvis.api")


class TitleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(...)

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = clean_text(v, field="title", single_line=True)
        if len(v) > TITLE_MAX_CHARS:
            raise ValueError(f"title must be at most {TITLE_MAX_CHARS} characters")
        return v


def conversation_json(r: ConversationRow) -> Dict[str, Any]:
    return {"id": r.id, "title": r.title, "created_at": iso(r.created_at),
            "updated_at": iso(r.updated_at), "message_count": r.message_count}


def message_json(m: MessageRow) -> Dict[str, Any]:
    return {"id": m.id, "role": m.role, "content": m.content, "created_at": iso(m.created_at),
            "model": m.model, "finish_reason": m.finish_reason, "redacted": m.redacted}


def checkpoint_after_delete(conn) -> tuple:
    """Post-commit cleanup job: its outcome is only logged and never changes the response."""
    result = checkpoint_truncate(conn)
    if result[0]:
        log.info("checkpoint after delete busy; deleted content may stay in the WAL until a later "
                 "checkpoint")
    return result


@router.get("/conversations")
async def conversations(request: Request, limit: int = limit_query(20),
                        cursor: Optional[str] = CursorQuery) -> Dict[str, Any]:
    after = decode_cursor(cursor)
    rows, more = await request.app.state.db.run(list_conversations, limit, after)
    nxt = encode_cursor(rows[-1].updated_at, rows[-1].id) if more and rows else None
    return {"items": [conversation_json(r) for r in rows], "next_cursor": nxt}


@router.get("/conversations/{conversation_id}")
async def conversation(request: Request, conversation_id: str = ConversationId) -> Dict[str, Any]:
    return conversation_json(await request.app.state.db.run(get_conversation, conversation_id))


@router.patch("/conversations/{conversation_id}")
async def rename(body: TitleUpdate, request: Request,
                 conversation_id: str = ConversationId) -> Dict[str, Any]:
    reject_secret(body.title, "title")
    st = request.app.state
    row = await run_owned(st.gate, st.db, conversation_id, "rename", rename_conversation,
                          conversation_id, body.title, st.clock())
    return conversation_json(row)


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete(request: Request, conversation_id: str = ConversationId) -> Response:
    st = request.app.state
    await run_owned(st.gate, st.db, conversation_id, "delete", delete_conversation, conversation_id)
    log.info("conversation deleted")
    st.db.submit_cleanup(checkpoint_after_delete, reason="delete")      # not awaited (§6.3)
    return Response(status_code=204)


@router.get("/conversations/{conversation_id}/messages")
async def messages(request: Request, conversation_id: str = ConversationId,
                   limit: int = limit_query(50), before: Optional[int] = BeforeQuery) -> Dict[str, Any]:
    rows, more = await request.app.state.db.run(list_messages, conversation_id, limit, before)
    return {"conversation_id": conversation_id, "items": [message_json(m) for m in rows],
            "next_before": rows[0].id if more and rows else None}
