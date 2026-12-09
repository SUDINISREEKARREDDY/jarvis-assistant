"""Small-LLM routing, second after the rules (plan §4.4). OFF by default (``JARVIS_AGENT_LLM_ROUTING``).

The model must answer with JSON matching a constrained schema built from the ENABLED tools:
``{"intent": "chat" | "tool", "tool": <enabled name>, "args": {...}}``. Anything else — invalid JSON, an
unknown or disabled tool, a control word — is an ordinary chat answer. The model only proposes; the
registry validates the arguments and decides. It can never pick a control action or widen permissions.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Dict, List

import httpx

from backend.agent.router import Intent

log = logging.getLogger("jarvis.agent")
Complete = Callable[[List[Dict[str, str]], Dict[str, Any]], Awaitable[str]]

ROUTER_PROMPT = (
    "You route requests for a local assistant. Reply ONLY with JSON matching the schema. Use intent \"tool\" "
    "only when one of the tools below clearly does exactly what is asked; otherwise use intent \"chat\". "
    "Never invent tools or arguments.\nTools:\n")


def routing_schema(specs) -> Dict[str, Any]:
    names = [s.name for s in specs]
    return {"type": "object", "additionalProperties": False, "required": ["intent"],
            "properties": {"intent": {"type": "string", "enum": ["chat", "tool"]},
                           "tool": {"type": "string", "enum": names or ["none"]},
                           "args": {"type": "object"}}}


class LLMRouter:
    def __init__(self, complete: Complete, registry) -> None:
        self.complete = complete
        self.registry = registry

    async def route(self, text: str) -> Intent:
        specs = [s for s in self.registry.specs() if s.risk_tier <= 2]
        if not specs:
            return Intent("chat", rule="llm:no_tools")
        tools = "\n".join(json.dumps({"name": s.name, "description": s.description, "parameters": s.parameters})
                          for s in specs)
        messages = [{"role": "system", "content": ROUTER_PROMPT + tools}, {"role": "user", "content": text}]
        try:
            raw = await self.complete(messages, routing_schema(specs))
            data = json.loads(raw)
        except (ValueError, httpx.HTTPError) as e:
            log.info("llm routing fell back to chat type=%s", type(e).__name__)
            return Intent("chat", rule="llm:invalid")
        if not isinstance(data, dict) or data.get("intent") != "tool":
            return Intent("chat", rule="llm:chat")
        name, args = data.get("tool"), data.get("args", {})
        if name not in [s.name for s in specs] or not isinstance(args, dict):
            log.info("llm routing proposed an unavailable tool; chat instead")
            return Intent("chat", rule="llm:unknown_tool")
        return Intent("tool", name, args, rule="llm")


def ollama_complete(settings, *, transport=None) -> Complete:
    """A JSON-constrained, non-streaming Ollama call (loopback, no proxies, thinking off, temperature 0)."""
    async def complete(messages: List[Dict[str, str]], schema: Dict[str, Any]) -> str:
        async with httpx.AsyncClient(base_url=settings.ollama_base_url, transport=transport, trust_env=False,
                                     follow_redirects=False, timeout=httpx.Timeout(30.0, connect=5.0)) as c:
            r = await c.post("/api/chat", json={
                "model": settings.primary_model, "messages": messages, "stream": False, "think": False,
                "format": schema, "options": {"num_ctx": 4096, "num_predict": 200, "temperature": 0}})
            r.raise_for_status()
            content = r.json().get("message", {}).get("content", "")
            if not isinstance(content, str):
                raise ValueError("bad content")
            return content
    return complete
