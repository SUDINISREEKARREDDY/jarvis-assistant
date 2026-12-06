"""Memories (design §7.11–§7.15). Written only through these endpoints, never from chat."""
from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.api.common import (CursorQuery, MemoryId, decode_cursor, encode_cursor, iso, limit_query,
                                reject_secret)
from backend.api.conversations import checkpoint_after_delete
from backend.limits import MEMORY_MAX_CHARS
from backend.storage.repositories import (MemoryRow, create_memory, delete_memory, get_memory, list_memories,
                                          update_memory)
from backend.validation import clean_text

router = APIRouter()
log = logging.getLogger("jarvis.api")


class MemoryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(...)

    @field_validator("content")
    @classmethod
    def _content(cls, v: str) -> str:
        v = clean_text(v, field="content", single_line=True)
        if len(v) > MEMORY_MAX_CHARS:
            raise ValueError(f"content must be at most {MEMORY_MAX_CHARS} characters")
        return v


def memory_json(m: MemoryRow) -> Dict[str, Any]:
    return {"id": m.id, "content": m.content, "created_at": iso(m.created_at),
            "updated_at": iso(m.updated_at)}


@router.post("/memories", status_code=201)
async def create(body: MemoryBody, request: Request) -> JSONResponse:
    reject_secret(body.content, "content")
    st = request.app.state
    row = await st.db.run(create_memory, uuid.uuid4().hex, body.content, st.clock())
    log.info("memory created")
    return JSONResponse(memory_json(row), status_code=201, headers={"Location": f"/memories/{row.id}"})


@router.get("/memories")
async def memories(request: Request, limit: int = limit_query(50),
                   cursor: Optional[str] = CursorQuery) -> Dict[str, Any]:
    after = decode_cursor(cursor)
    rows, more, usage = await request.app.state.db.run(list_memories, limit, after)
    nxt = encode_cursor(rows[-1].created_at, rows[-1].id) if more and rows else None
    return {"items": [memory_json(m) for m in rows], "next_cursor": nxt, "usage": usage}


@router.get("/memories/{memory_id}")
async def memory(request: Request, memory_id: str = MemoryId) -> Dict[str, Any]:
    return memory_json(await request.app.state.db.run(get_memory, memory_id))


@router.patch("/memories/{memory_id}")
async def update(body: MemoryBody, request: Request, memory_id: str = MemoryId) -> Dict[str, Any]:
    reject_secret(body.content, "content")
    st = request.app.state
    return memory_json(await st.db.run(update_memory, memory_id, body.content, st.clock()))


@router.delete("/memories/{memory_id}", status_code=204)
async def delete(request: Request, memory_id: str = MemoryId) -> Response:
    st = request.app.state
    await st.db.run(delete_memory, memory_id)
    log.info("memory deleted")
    st.db.submit_cleanup(checkpoint_after_delete, reason="delete")
    return Response(status_code=204)
