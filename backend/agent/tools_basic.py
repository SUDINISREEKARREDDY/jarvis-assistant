"""Tier 0 tools: read-only, no side effects, no permissions (plan §4.6)."""
from __future__ import annotations

import time
from typing import Any, Dict

from backend.agent.registry import Registry, ToolContext, ToolResult, ToolSpec

NO_ARGS: Dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}
_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"]


async def get_time(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    t = time.localtime(ctx.clock())
    hour = t.tm_hour % 12 or 12
    return ToolResult("ok", f"It's {hour}:{t.tm_min:02d} {'AM' if t.tm_hour < 12 else 'PM'}.",
                      {"hour": t.tm_hour, "minute": t.tm_min})


async def get_date(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    t = time.localtime(ctx.clock())
    return ToolResult("ok", f"Today is {_DAYS[t.tm_wday]}, {t.tm_mday} {_MONTHS[t.tm_mon - 1]} {t.tm_year}.",
                      {"year": t.tm_year, "month": t.tm_mon, "day": t.tm_mday})


async def jarvis_status(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    provider = ctx.extra.get("status")
    s = await provider() if provider is not None else {}
    model = s.get("model", "unknown")
    parts = {"ok": "The language model is online.", "degraded": "I'm using the fallback model.",
             "unavailable": "The language model is unavailable right now."}
    speech = parts.get(model, "I'm running.")
    if s.get("voice") in ("online", "offline"):
        speech += f" Voice is {s['voice']}."
    return ToolResult("ok", speech, {"model": model, "voice": s.get("voice")})


async def list_capabilities(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    specs = ctx.extra.get("specs", [])
    lines = [s.description.rstrip(".")[0].lower() + s.description.rstrip(".")[1:] for s in specs]
    if not lines:
        return ToolResult("ok", "I can chat with you.")
    return ToolResult("ok", "I can chat with you, and " + "; ".join(lines) + ".", {"tools": [s.name for s in specs]})


def register_basic(registry: Registry) -> None:
    for name, desc, func in (
        ("get_time", "Tell the current local time.", get_time),
        ("get_date", "Tell today's date.", get_date),
        ("jarvis_status", "Report whether the language model and voice are online.", jarvis_status),
        ("list_capabilities", "List what I can do.", list_capabilities),
    ):
        registry.register(ToolSpec(name=name, description=desc, parameters=NO_ARGS, risk_tier=0,
                                   side_effects="none (read-only)", required_permission="none",
                                   func=func, timeout_s=2.0))
