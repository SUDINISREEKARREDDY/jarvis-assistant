"""Voice status and control (Run 4, Phase 2; included by exception E2; plan §4.1, §4.7, §4.8).

The backend never captures audio. The separate voice daemon (``voice/``) is a client of this API:

* ``POST /voice/status``   daemon → backend: its state, a small fixed schema (no text, no ids, no audio), ≤ 1 KB.
* ``POST /voice/commands`` daemon → backend: long-poll (≤ 10 s) for control commands queued by the page.
  Both daemon routes need the per-boot token in ``X-JARVIS-Voice-Token``. The token is created at startup and
  written, mode 0600, to ``Settings.voice_token_path``; it is never logged and is removed at shutdown.
* ``GET /voice/status``    page: the last state, whether the daemon is online, heartbeat age.
* ``GET /voice/events``    page: the same as Server-Sent Events, sent on change plus a 15 s keep-alive.
* ``POST /voice/control``  page → backend: stop_listening | resume | stop_speaking | end_conversation.
  Origin-guarded like every state-changing route (cross-site pages are refused).
* ``POST /voice/agent``    daemon → backend (Run 5): one transcript (≤ 1000 characters, no ids) through the
  rules-first router and the agent (``backend/agent``). Reply: ``{"kind": "control", "name"}``,
  ``{"kind": "tool", "speech", "code"}``, ``{"kind": "confirm", "prompt"}`` (reserved for Tier 3, unused) or
  ``{"kind": "chat"}`` (the daemon then streams an ordinary chat turn). Token-protected like the other daemon
  routes. The text is never logged; the audit log keeps only tool names, codes and argument digests. Run 10: the
  outcome is kept in memory for five minutes as fixed words ("opened Safari"), for the next voice turn's prompt.

Voice is off unless ``JARVIS_VOICE_ENABLED=true``; then daemon routes are refused with 403 ``voice_disabled``.
No transcript, session id or audio ever passes through these routes or their logs.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Deque, Dict, List, Literal, Optional

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.agent.audit import AuditUnavailable
from backend.agent.capabilities import ActionNotes, voice_extra
from backend.agent.config import AgentConfigError
from backend.agent.factory import build_agent
from backend.agent.registry import ToolContext
from backend.errors import APIError

log = logging.getLogger("jarvis.voice")
security_log = logging.getLogger("jarvis.security")

TOKEN_HEADER = "x-jarvis-voice-token"
MAX_STATUS_BYTES = 1024
MAX_AGENT_TEXT = 1000
MAX_AGENT_BYTES = 4096
MAX_COMMAND_WAIT_S = 10.0
KEEPALIVE_S = 15.0
MAX_PENDING_COMMANDS = 8

VoiceState = Literal["muted", "standby", "wake_detected", "listening", "endpointing", "transcribing", "thinking",
                     "speaking", "follow_up", "awaiting_confirmation", "error"]
ControlAction = Literal["stop_listening", "resume", "stop_speaking", "end_conversation"]


class VoiceStatusIn(BaseModel):
    """What the daemon may report. Fixed fields only: no text, transcript, session id or audio."""
    model_config = ConfigDict(extra="forbid", strict=True)

    state: VoiceState
    mic_open: bool
    speaking: bool
    echo_mode: Literal["headphones", "half_duplex"]
    wake_engine: Literal["openwakeword"]
    wake_threshold: float = Field(ge=0.0, le=1.0)
    stt_engine: Literal["parakeet", "whispercpp"]
    tts_engine: Literal["kokoro", "say"]
    tts_voice: str = Field(pattern=r"^[A-Za-z0-9_]{1,32}$")
    error: Optional[str] = Field(default=None, pattern=r"^[a-z_]{1,40}$")
    awaiting: Optional[Literal["save", "action"]] = None
    tool_name: Optional[str] = Field(default=None, pattern=r"^[a-z_]{1,40}$")
    tool_tier: Optional[int] = Field(default=None, ge=0, le=4)
    seq: int = Field(ge=0, le=2**53)


class ControlIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: ControlAction


class AgentIn(BaseModel):
    """One transcript for the agent. Text only: no session id, no audio, no other fields."""
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=MAX_AGENT_TEXT)


class CommandsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    wait_s: float = Field(default=0.0, ge=0.0, le=MAX_COMMAND_WAIT_S)


class VoiceHub:
    """In-memory voice state shared by the routes (one per app)."""

    def __init__(self, *, enabled: bool, offline_after_s: float, clock=time.monotonic) -> None:
        self.enabled = enabled
        self.offline_after_s = offline_after_s
        self.clock = clock
        self.token: Optional[str] = secrets.token_urlsafe(32) if enabled else None
        self.status: Optional[Dict[str, Any]] = None
        self.last_seen: Optional[float] = None
        self.commands: Deque[str] = deque()
        self.version = 0
        self.closed = False
        self._changed = asyncio.Condition()

    def online(self) -> bool:
        return self.last_seen is not None and self.clock() - self.last_seen <= self.offline_after_s

    def public(self) -> Dict[str, Any]:
        if not self.enabled:
            return {"enabled": False, "daemon": "disabled", "heartbeat_age_s": None, "status": None}
        online = self.online()
        age = None if self.last_seen is None else round(self.clock() - self.last_seen, 1)
        return {"enabled": True, "daemon": "online" if online else "offline", "heartbeat_age_s": age,
                "status": dict(self.status) if (online and self.status) else None}

    async def notify(self) -> None:
        async with self._changed:
            self.version += 1
            self._changed.notify_all()

    async def wait_change(self, version: int, timeout: float) -> bool:
        """Wait until ``self.version != version`` (or closed). True if it changed."""
        async with self._changed:
            try:
                await asyncio.wait_for(self._changed.wait_for(lambda: self.version != version or self.closed),
                                       timeout)
            except asyncio.TimeoutError:
                return False
        return self.version != version

    async def close(self) -> None:
        self.closed = True
        await self.notify()


# ------------------------------------------------------------------ token file
def write_token(path: str, token: str) -> None:
    """Atomically write ``token`` to ``path`` with mode 0600 (no symlinks followed)."""
    directory, name = os.path.split(path)
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        tmp = f".{name}.{secrets.token_hex(6)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, token.encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            os.unlink(tmp, dir_fd=dfd)
            raise
    finally:
        os.close(dfd)


def remove_token(path: str, token: str) -> None:
    """Remove the token file if it still holds this boot's token (never follows a symlink)."""
    directory, name = os.path.split(path)
    try:
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        except OSError:
            return
        try:
            current = os.read(fd, 256).decode("ascii", "replace")
        finally:
            os.close(fd)
        if hmac.compare_digest(current, token):
            os.unlink(name, dir_fd=dfd)
    finally:
        os.close(dfd)


@asynccontextmanager
async def voice_lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = app.state.settings
    hub = VoiceHub(enabled=settings.voice_enabled, offline_after_s=settings.voice_offline_after_s)
    app.state.voice = hub
    app.state.voice_agent = None
    app.state.voice_notes = ActionNotes(hub.clock)          # Run 10: what the tools just did, for the next voice turn
    app.state.voice_extra = lambda: voice_extra(app.state)
    if hub.enabled:
        # Tests may inject {"launcher", "home", "clock"}; production never sets agent_overrides, so the real
        # launcher is used (and only ever for an allowlisted app).
        overrides = getattr(app.state, "agent_overrides", None) or {}
        try:
            app.state.voice_agent = build_agent(settings, **overrides)
            log.info("voice agent ready tools=%d", len(app.state.voice_agent.registry.enabled))
        except (AgentConfigError, AuditUnavailable, OSError) as e:
            log.error("voice agent unavailable type=%s; /voice/agent refused", type(e).__name__)
    path = settings.voice_token_path if hub.enabled else None
    if path is not None:
        try:
            write_token(path, hub.token)  # type: ignore[arg-type]
            log.info("voice enabled; token file written (mode 0600)")
        except OSError as e:
            log.error("voice token file could not be written type=%s; voice daemon routes refused",
                      type(e).__name__)
            hub.token = None
            path = None
    elif hub.enabled:
        log.info("voice enabled; token kept in memory only (no database folder)")
    try:
        yield
    finally:
        await hub.close()
        if path is not None and hub.token is not None:
            try:
                remove_token(path, hub.token)
            except OSError as e:
                log.warning("voice token file not removed type=%s", type(e).__name__)


router = APIRouter(lifespan=voice_lifespan)


def _hub(request: Request) -> VoiceHub:
    return request.app.state.voice


def _err(status: int, code: str, message: str) -> APIError:
    return APIError(status, code, message)


def _check_daemon(request: Request) -> VoiceHub:
    hub = _hub(request)
    if not hub.enabled:
        raise _err(403, "voice_disabled", "Voice is turned off (JARVIS_VOICE_ENABLED).")
    if hub.token is None:
        raise _err(503, "voice_unavailable", "Voice is unavailable: the token file could not be written.")
    sent = request.headers.getlist(TOKEN_HEADER)
    if len(sent) != 1 or not hmac.compare_digest(sent[0].encode("utf-8", "replace"), hub.token.encode("ascii")):
        security_log.warning("voice daemon request refused reason=%s", "missing" if not sent else "bad_token")
        raise _err(401, "voice_unauthorized", "Missing or wrong voice token.")
    return hub


async def _small_json(request: Request, limit: int) -> Any:
    raw = await request.body()
    if len(raw) > limit:
        raise _err(413, "payload_too_large", "Request body is too large.")
    if not request.headers.get("content-type", "").lower().startswith("application/json"):
        raise _err(422, "invalid_request", "Expected a JSON body.")
    try:
        return json.loads(raw)
    except ValueError:
        raise _err(422, "invalid_request", "Invalid JSON.") from None


def _validate(model, data: Any):
    try:
        return model.model_validate(data)
    except ValidationError:
        raise _err(422, "invalid_request", "Invalid request.") from None


# ------------------------------------------------------------------ daemon routes
@router.post("/voice/status")
async def push_status(request: Request) -> Dict[str, Any]:
    hub = _check_daemon(request)
    body = _validate(VoiceStatusIn, await _small_json(request, MAX_STATUS_BYTES))
    new = body.model_dump()
    was_online = hub.online()
    hub.last_seen = hub.clock()
    changed = new != hub.status or not was_online
    hub.status = new
    if changed:
        log.info("voice state=%s mic_open=%s", new["state"], new["mic_open"])
        await hub.notify()
    return {"ok": True}


@router.post("/voice/commands")
async def take_commands(request: Request) -> Dict[str, List[str]]:
    hub = _check_daemon(request)
    raw = await request.body()
    data = {} if not raw else await _small_json(request, 256)
    wait_s = _validate(CommandsIn, data).wait_s
    was_online = hub.online()
    hub.last_seen = hub.clock()
    if not was_online:
        await hub.notify()
    if not hub.commands and wait_s > 0 and not hub.closed:
        await hub.wait_change(hub.version, wait_s)
    out = list(hub.commands)
    hub.commands.clear()
    hub.last_seen = hub.clock()
    return {"commands": out}


@router.post("/voice/agent")
async def agent(request: Request) -> Dict[str, Any]:
    hub = _check_daemon(request)
    text = _validate(AgentIn, await _small_json(request, MAX_AGENT_BYTES)).text
    orch = getattr(request.app.state, "voice_agent", None)
    if orch is None:
        raise _err(503, "agent_unavailable", "The agent is unavailable (see the server log).")
    hub.last_seen = hub.clock()

    async def status() -> Dict[str, Any]:
        report = await request.app.state.ollama.health()
        return {"model": report.get("status"), "voice": "online" if hub.online() else "offline"}

    ctx = ToolContext(request_id=getattr(request.state, "request_id", "-"),
                      extra={"status": status, "specs": orch.registry.specs()})
    try:
        reply = await orch.handle(text, ctx)
    except AuditUnavailable:                       # no audit, no action (already logged by type)
        raise _err(503, "agent_unavailable", "The agent is unavailable (see the server log).") from None
    log.info("voice agent kind=%s code=%s", reply.kind, reply.code)
    if reply.results:
        request.app.state.voice_notes.add(reply.tool, reply.code, reply.results[-1].data.get("app"))
    if reply.kind == "control":
        return {"kind": "control", "name": reply.command}
    if reply.kind == "chat":
        return {"kind": "chat"}
    if reply.kind == "confirm":                    # reserved: no Tier 3 tool exists; the pending step is dropped
        return {"kind": "confirm", "prompt": reply.speech}
    return {"kind": "tool", "speech": reply.speech or "Sorry, I couldn't do that.", "code": reply.code}


# ------------------------------------------------------------------ page routes
@router.get("/voice/status")
async def get_status(request: Request) -> Dict[str, Any]:
    return _hub(request).public()


@router.post("/voice/control")
async def control(request: Request) -> Dict[str, Any]:
    hub = _hub(request)
    action = _validate(ControlIn, await _small_json(request, 256)).action
    if not hub.enabled:
        raise _err(409, "voice_disabled", "Voice is turned off.")
    if not hub.online():
        raise _err(409, "voice_offline", "The voice daemon is not running.")
    if action == "stop_listening":
        hub.commands.appendleft(action)            # Stop goes first, always
    elif len(hub.commands) >= MAX_PENDING_COMMANDS:
        raise _err(429, "voice_busy", "Too many voice commands are waiting. Try again shortly.")
    else:
        hub.commands.append(action)
    log.info("voice control action=%s", action)
    await hub.notify()
    return {"queued": True, "action": action}


async def status_events(hub: VoiceHub, *, keepalive_s: float = KEEPALIVE_S, recheck_s: float = 2.0,
                        max_events: Optional[int] = None) -> AsyncIterator[bytes]:
    """SSE: the public status now, then on every change (including online → offline, re-checked every
    ``recheck_s``), with a comment line as keep-alive after ``keepalive_s`` without an event."""
    sent = 0
    last: Optional[Dict[str, Any]] = None                  # the last sent status without heartbeat_age_s
    last_sent = hub.clock()
    while not hub.closed:
        version = hub.version
        current = hub.public()
        key = {k: v for k, v in current.items() if k != "heartbeat_age_s"}   # the age alone is not a change
        if key != last:
            last, last_sent = key, hub.clock()
            sent += 1
            yield ("event: status\ndata: " + json.dumps(current, separators=(",", ":")) + "\n\n").encode()
            if max_events is not None and sent >= max_events:
                return
        elif hub.clock() - last_sent >= keepalive_s:
            last_sent = hub.clock()
            yield b": keep-alive\n\n"
        await hub.wait_change(version, min(recheck_s, keepalive_s))


@router.get("/voice/events")
async def events(request: Request) -> StreamingResponse:
    return StreamingResponse(status_events(_hub(request)), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
