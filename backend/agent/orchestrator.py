"""Plans and runs tool steps (plan §4.4–§4.6).

* At most 3 steps per request, 1 tool per step; a longer plan is refused before anything runs.
* Confirmation by tier: none for Tier 0–2 (a Tier 2 document read is announced); Tier 3 needs a spoken Yes
  OR a UI click; Tier 4 needs a spoken Yes AND a UI click, every time. A confirmation is one-shot and expires
  after 10 s (expiry = No). The spoken Yes itself is judged by the voice daemon's allowlist (plan §4.3).
* Taint: once a step has read a document, every later Tier ≥2 step needs confirmation and Tier ≥3 is refused.
* No automatic escalation: a failed step ends the plan.
"""
from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from backend.agent.registry import Registry, ToolContext, ToolRefused, ToolResult
from backend.agent.router import Intent, RuleRouter

log = logging.getLogger("jarvis.agent")
MAX_STEPS = 3
CONFIRM_WINDOW_S = 10.0


@dataclass(frozen=True)
class Step:
    tool: str
    args: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PendingConfirmation:
    id: str
    step: Step
    needs: str                               # "voice_or_ui" | "voice_and_ui"
    deadline: float
    remaining: List[Step]
    tainted: bool
    results: List[ToolResult]
    used: bool = False


@dataclass
class AgentReply:
    kind: str                                # control | chat | tool | confirm | refused
    speech: str = ""
    command: Optional[str] = None
    results: List[ToolResult] = field(default_factory=list)
    pending: Optional[PendingConfirmation] = None
    code: str = "ok"
    tool: str = ""                           # Run 10: the tool the request was routed to


class Orchestrator:
    def __init__(self, registry: Registry, *, rules: Optional[RuleRouter] = None, llm=None,
                 llm_enabled: bool = False, max_steps: int = MAX_STEPS,
                 clock: Callable[[], float] = time.monotonic, confirm_window_s: float = CONFIRM_WINDOW_S) -> None:
        self.registry = registry
        self.rules = rules or RuleRouter()
        self.llm = llm
        self.llm_enabled = llm_enabled
        self.max_steps = max_steps
        self.clock = clock
        self.confirm_window_s = confirm_window_s
        self.capabilities = ""                # Run 10: what the language model is told about the tools (factory)

    async def route(self, text: str) -> Intent:
        intent = self.rules.route(text)
        if intent.kind == "chat" and self.llm_enabled and self.llm is not None:
            try:
                intent = await self.llm.route(text)
            except Exception as e:                                    # any failure: ordinary chat
                log.info("llm routing failed type=%s; chat", type(e).__name__)
                intent = Intent("chat", rule="llm:error")
        return intent

    async def handle(self, text: str, ctx: ToolContext) -> AgentReply:
        intent = await self.route(text)
        log.info("routed kind=%s rule=%s", intent.kind, intent.rule.split(":")[0])
        if intent.kind == "control":
            return AgentReply("control", command=intent.name)
        if intent.kind == "chat":
            return AgentReply("chat")
        reply = await self.run_plan([Step(intent.name, intent.args)], ctx)
        reply.tool = intent.name
        return reply

    async def run_plan(self, steps: List[Step], ctx: ToolContext, *, tainted: bool = False,
                       results: Optional[List[ToolResult]] = None) -> AgentReply:
        if len(steps) > self.max_steps or not steps:
            log.info("plan refused steps=%d", len(steps))
            return AgentReply("refused", "That needs too many steps; please ask for one thing at a time.",
                              code="too_many_steps")
        results = list(results or [])
        for i, step in enumerate(steps):
            try:
                spec, _ = self.registry.check(step.tool, step.args)
            except ToolRefused:
                results.append(await self.registry.run(step.tool, step.args, ctx))   # audited refusal
                return self._reply(results, refused=True)
            needs = spec.confirmation
            if tainted and spec.risk_tier >= 3:
                self.registry.audit.record(request_id=ctx.request_id, tool=spec.name, tier=spec.risk_tier,
                                           args=step.args, result_code="tainted_plan", duration_ms=0)
                results.append(ToolResult("tainted_plan", "I won't do that after reading a document."))
                return self._reply(results, refused=True)
            if tainted and spec.risk_tier >= 2 and needs == "none":
                needs = "voice_or_ui"
            if needs != "none":
                pending = PendingConfirmation(secrets.token_hex(8), step, needs,
                                              self.clock() + self.confirm_window_s, list(steps[i + 1:]),
                                              tainted, results)
                return AgentReply("confirm", f"Should I {spec.description[0].lower()}{spec.description[1:].rstrip('.')}?",
                                  pending=pending, results=results)
            result = await self.registry.run(step.tool, step.args, ctx)
            results.append(result)
            tainted = tainted or result.reads_document
            if result.code != "ok":
                return self._reply(results, refused=True)
        return self._reply(results)

    async def confirm(self, pending: PendingConfirmation, ctx: ToolContext, *, voice_yes: bool = False,
                      ui_yes: bool = False) -> AgentReply:
        """Answer a pending confirmation. Expired, reused, or insufficient answers are No."""
        if pending.used:
            return AgentReply("refused", "That question was already answered.", code="already_answered")
        pending.used = True
        spec = self.registry.get(pending.step.tool)
        if self.clock() > pending.deadline:
            code = "confirmation_timeout"
        elif pending.needs == "voice_and_ui":
            code = "ok" if (voice_yes and ui_yes) else "not_confirmed"
        else:
            code = "ok" if (voice_yes or ui_yes) else "not_confirmed"
        if code != "ok":
            self.registry.audit.record(request_id=ctx.request_id, tool=spec.name, tier=spec.risk_tier,
                                       args=pending.step.args, result_code=code, duration_ms=0)
            return AgentReply("refused", "Okay, I won't.", code=code, results=pending.results)
        by = "+".join(s for s, yes in (("voice", voice_yes), ("ui", ui_yes)) if yes)
        result = await self.registry.run(pending.step.tool, pending.step.args, ctx, confirmed_by=by)
        results = pending.results + [result]
        if result.code != "ok" or not pending.remaining:
            return self._reply(results, refused=result.code != "ok")
        return await self.run_plan(pending.remaining, ctx, tainted=pending.tainted or result.reads_document,
                                   results=results)

    @staticmethod
    def _reply(results: List[ToolResult], refused: bool = False) -> AgentReply:
        speech = " ".join(r.speech for r in results if r.speech)
        return AgentReply("refused" if refused else "tool", speech, results=results,
                          code=results[-1].code if results else "ok")
