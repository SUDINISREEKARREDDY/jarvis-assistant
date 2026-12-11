"""The daemon's only network client: the JARVIS backend on a loopback port (plan §4.7).

* ``trust_env=False`` (proxy variables are ignored) and ``follow_redirects=False``.
* The base URL is validated by ``VoiceConfig`` (http, loopback host, explicit port, never 8000).
* The per-boot voice token is sent only to the ``/voice/*`` daemon routes.
* Error bodies are never read aloud or logged: only the status and a validated ``code`` are kept.
"""
from __future__ import annotations

import json
import os
import re
import stat
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx

TOKEN_HEADER = "X-JARVIS-Voice-Token"
_CODE_RE = re.compile(r"^[a-z_]{1,40}$")
MAX_TOKEN_BYTES = 256


class BackendError(Exception):
    """A failed backend call: HTTP ``status`` (0 = unreachable) and a short ``code``."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def read_token(path: str) -> str:
    """Read the backend's per-boot token: a regular file (no symlink), owned by this user, mode 0600."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise PermissionError("voice token file must be a regular 0600 file owned by this user")
        raw = os.read(fd, MAX_TOKEN_BYTES + 1)
    finally:
        os.close(fd)
    if not raw or len(raw) > MAX_TOKEN_BYTES:
        raise PermissionError("voice token file has an invalid size")
    return raw.decode("ascii").strip()


def default_token_path() -> str:
    """Where the backend writes the token by default: <repo>/data/voice.token."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "voice.token")


def _code_of(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        data = None
    code = data.get("code") if isinstance(data, dict) else None
    return code if isinstance(code, str) and _CODE_RE.match(code) else f"http_{response.status_code}"


async def _sse_lines(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    """Lines of an event stream, split at ``\\n`` only (a trailing ``\\r`` is dropped). httpx's ``aiter_lines`` also
    splits at U+2028, U+2029 and U+0085, which are ordinary characters inside a JSON string: a reply holding one of
    them used to end as ``bad_response`` (Run 8, W3 fuzzing). Decoding whole lines keeps split characters intact."""
    buf = b""
    async for chunk in chunks:
        *lines, buf = (buf + chunk).split(b"\n")
        for line in lines:
            yield line.removesuffix(b"\r").decode("utf-8", "replace")
    if buf:
        yield buf.removesuffix(b"\r").decode("utf-8", "replace")


class BackendClient:
    def __init__(self, base_url: str, *, token: Optional[str] = None, timeout_s: float = 200.0,
                 transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self._token = token
        self._client = httpx.AsyncClient(
            base_url=base_url, transport=transport, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(timeout_s, connect=3.0), headers={"Accept": "application/json"})

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: Optional[Dict[str, Any]] = None, *, voice: bool = False,
                    timeout: Optional[float] = None) -> Dict[str, Any]:
        headers = {TOKEN_HEADER: self._token} if voice and self._token else {}
        kw: Dict[str, Any] = {"headers": headers}
        if timeout is not None:
            kw["timeout"] = timeout
        try:
            r = await self._client.post(path, json=body if body is not None else {}, **kw)
        except httpx.HTTPError:
            raise BackendError(0, "backend_unreachable") from None
        if r.status_code >= 400:
            raise BackendError(r.status_code, _code_of(r))
        try:
            data = r.json()
        except ValueError:
            raise BackendError(r.status_code, "bad_response") from None
        if not isinstance(data, dict):
            raise BackendError(r.status_code, "bad_response")
        return data

    # ------------------------------------------------------------------ sessions
    async def create_session(self) -> str:
        # Run 7: "mode": "voice" asks the backend for short, plain, speakable replies (one to three sentences,
        # no markdown). The backend only adds a style line to the system prompt; nothing else changes.
        data = await self._post("/sessions", {"mode": "voice"})
        sid = data.get("session_id")
        if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-f]{32}", sid):
            raise BackendError(201, "bad_response")
        return sid

    async def chat_stream(self, session_id: str, message: str) -> AsyncIterator[Tuple[str, Dict[str, Any]]]:
        """``POST /chat/stream``: yields (event, data) pairs until done, error or cancelled."""
        try:
            async with self._client.stream("POST", "/chat/stream",
                                           json={"message": message, "session_id": session_id}) as r:
                if r.status_code >= 400:
                    await r.aread()
                    raise BackendError(r.status_code, _code_of(r))
                event: Optional[str] = None
                async for line in _sse_lines(r.aiter_bytes()):
                    if line.startswith("event: "):
                        event = line[7:]
                    elif line.startswith("data: ") and event is not None:
                        try:
                            data = json.loads(line[6:])
                        except ValueError:
                            raise BackendError(200, "bad_response") from None
                        if not isinstance(data, dict):
                            raise BackendError(200, "bad_response")
                        yield event, data
                        if event in ("done", "error", "cancelled"):
                            return
                        event = None
                raise BackendError(200, "stream_ended")
        except httpx.HTTPError:
            raise BackendError(0, "backend_unreachable") from None

    async def cancel(self, session_id: str) -> bool:
        return bool((await self._post(f"/sessions/{session_id}/cancel")).get("cancelled"))

    async def end(self, session_id: str) -> Dict[str, Any]:
        return await self._post(f"/sessions/{session_id}/end")

    async def decide(self, session_id: str, save: bool) -> Dict[str, Any]:
        if not isinstance(save, bool):
            raise TypeError("save must be a bool")
        return await self._post(f"/sessions/{session_id}/decision", {"save": save})

    # ------------------------------------------------------------------ voice routes (token)
    async def push_status(self, status: Dict[str, Any]) -> None:
        await self._post("/voice/status", status, voice=True, timeout=5.0)

    async def agent(self, text: str) -> Dict[str, Any]:
        """Route one transcript through the backend agent (``POST /voice/agent``). Returns a validated reply:
        {"kind": "control", "name"} | {"kind": "tool", "speech", "code"} | {"kind": "confirm", "prompt"} |
        {"kind": "chat"}. Anything malformed raises BackendError("bad_response")."""
        if not self._token:
            raise BackendError(0, "no_token")
        data = await self._post("/voice/agent", {"text": text}, voice=True, timeout=10.0)
        kind = data.get("kind")
        if kind == "chat":
            return {"kind": "chat"}
        if kind == "control" and isinstance(data.get("name"), str) and len(data["name"]) <= 40:
            return {"kind": "control", "name": data["name"]}
        if kind == "tool" and isinstance(data.get("speech"), str) and isinstance(data.get("code"), str):
            return {"kind": "tool", "speech": data["speech"][:600], "code": data["code"][:40]}
        if kind == "confirm" and isinstance(data.get("prompt"), str):
            return {"kind": "confirm", "prompt": data["prompt"][:300]}
        raise BackendError(200, "bad_response")

    async def commands(self, wait_s: float = 10.0) -> List[str]:
        data = await self._post("/voice/commands", {"wait_s": wait_s}, voice=True, timeout=wait_s + 5.0)
        out = data.get("commands")
        return [c for c in out if isinstance(c, str)] if isinstance(out, list) else []
