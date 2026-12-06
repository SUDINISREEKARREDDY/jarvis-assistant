"""Serve the built web interface (``frontend/dist``) at ``/app``.

* Only if the build exists (checked per request: 404 otherwise). ``GET /`` is unchanged.
* GET only. Paths are resolved inside the build folder; anything that escapes it (``..``,
  symlinks, absolute paths), hidden files and NUL bytes get 404.
* Every file is sent with a strict CSP (no inline scripts or styles), ``nosniff`` and
  ``Referrer-Policy: no-referrer``.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
CSP = ("default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; frame-ancestors 'none'")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

router = APIRouter()


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not Found")


def _resolve(rel: str) -> Path:
    root_path = FRONTEND_DIST                    # read at request time (tests replace it)
    if not root_path.is_dir():
        raise _not_found()
    root = root_path.resolve()
    parts = [p for p in rel.split("/") if p]
    if ("\x00" in rel or "\\" in rel or rel.startswith("/")
            or any(p in (".", "..") or p.startswith(".") for p in parts)):
        raise _not_found()
    target = (root.joinpath(*parts) if parts else root / "index.html").resolve()
    if os.path.commonpath([str(root), str(target)]) != str(root) or not target.is_file():
        raise _not_found()
    return target


def _file(rel: str) -> FileResponse:
    return FileResponse(_resolve(rel), headers=SECURITY_HEADERS)


@router.get("/app", include_in_schema=False)
async def app_index() -> FileResponse:
    return _file("")


@router.get("/app/{path:path}", include_in_schema=False)
async def app_file(path: str) -> FileResponse:
    return _file(path)
