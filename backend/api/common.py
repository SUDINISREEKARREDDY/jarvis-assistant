"""Shared pieces of the storage API: IDs, paging, cursors, timestamps, text checks (design §7.1)."""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from datetime import datetime, timezone
from typing import Optional, Tuple

from fastapi import Path, Query

from backend.errors import APIError, api_error
from backend.secret_scanner import first_rule

log = logging.getLogger("jarvis.api")

ID_PATTERN = r"^[0-9a-f]{32}$"
_ID_RE = re.compile(ID_PATTERN)
MAX_INT = 2**63 - 1
CURSOR_MAX_CHARS = 200
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")

ConversationId = Path(pattern=ID_PATTERN)
MemoryId = Path(pattern=ID_PATTERN)


def limit_query(default: int):
    return Query(default, ge=1, le=100)


BeforeQuery = Query(None, ge=1, le=MAX_INT)
CursorQuery = Query(None)


def iso(ms: int) -> str:
    """Unix milliseconds -> ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (UTC)."""
    dt = datetime.fromtimestamp(ms // 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def encode_cursor(t: int, id_: str) -> str:
    raw = json.dumps({"id": id_, "t": t}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _no_duplicate_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def decode_cursor(cursor: Optional[str]) -> Optional[Tuple[int, str]]:
    """Strict decode; any failure is 422 invalid_cursor. Returns (t, id) or None."""
    if cursor is None:
        return None
    try:
        if len(cursor) > CURSOR_MAX_CHARS or not _B64URL_RE.match(cursor) or len(cursor) % 4 == 1:
            raise ValueError("format")
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
        if not isinstance(data, dict) or set(data) != {"id", "t"}:
            raise ValueError("keys")
        t, id_ = data["t"], data["id"]
        if type(t) is not int or not 1 <= t <= MAX_INT:
            raise ValueError("t")
        if not isinstance(id_, str) or not _ID_RE.match(id_):
            raise ValueError("id")
    except (ValueError, binascii.Error, UnicodeDecodeError, RecursionError):
        raise api_error("invalid_cursor") from None
    return t, id_


def reject_secret(text: str, field: str) -> None:
    """422 secret_detected naming the first matching rule (never the value)."""
    rule = first_rule(text)
    if rule is not None:
        log.info("write refused: secret_detected field=%s rule=%s", field, rule)
        raise api_error("secret_detected", errors=[
            {"loc": ["body", field], "msg": f"matched rule: {rule}", "type": "secret_detected"}])


__all__ = ["APIError", "BeforeQuery", "ConversationId", "CursorQuery", "ID_PATTERN", "MemoryId",
           "decode_cursor", "encode_cursor", "iso", "limit_query", "reject_secret"]
