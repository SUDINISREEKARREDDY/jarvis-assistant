"""The tool registry: the ONLY way a tool runs (plan §4.5).

* Only tools registered in code exist; there is no dynamic loading. The enabled set is a subset (config).
* Every call: the tool must exist (else ``unknown_tool``) and be enabled (else ``tool_not_enabled``); the
  arguments must match the tool's schema exactly (else ``invalid_arguments``); the call has a timeout and
  the spoken output is capped; every call — refused or not — is written to the audit log (digest only). If the
  audit log cannot be written, no tool runs.
* Tiers: 0 read-only, 1 low-risk reversible, 2 approved-folder search/read, 3 modifying (confirmation by voice
  or UI), 4 destructive/sensitive (voice AND UI every time). Tier X capabilities do not exist.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple

from backend.agent import schema as js

log = logging.getLogger("jarvis.agent")

CONFIRMATION_FOR_TIER = {0: "none", 1: "none", 2: "none", 3: "voice_or_ui", 4: "voice_and_ui"}
MAX_SPEECH_CHARS = 600
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,39}$")


class ToolRefused(Exception):
    """A call that did not run. ``code`` is a short, loggable reason."""

    def __init__(self, code: str, speech: str) -> None:
        super().__init__(code)
        self.code = code
        self.speech = speech


@dataclass(frozen=True)
class ToolResult:
    code: str                              # "ok" or a short failure code
    speech: str                            # what may be said/shown to the user (already safe)
    data: Dict[str, Any] = field(default_factory=dict)
    reads_document: bool = False           # sets the taint for the rest of the request (§4.5)


ToolFunc = Callable[[Dict[str, Any], "ToolContext"], Awaitable[ToolResult]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Dict[str, Any]
    risk_tier: int
    side_effects: str
    required_permission: str
    func: ToolFunc
    timeout_s: float = 5.0
    announce: bool = False                 # Tier 2 read: "Reading <name>." before it runs
    invalid_speech: str = ""               # Run 10: said instead of the general refusal when the arguments don't fit

    @property
    def confirmation(self) -> str:
        return CONFIRMATION_FOR_TIER[self.risk_tier]

    def describe(self) -> Dict[str, Any]:
        """The §4.5 definition (what docs/TOOLS.md and the LLM router see)."""
        return {"name": self.name, "description": self.description, "parameters": self.parameters,
                "risk_tier": self.risk_tier, "side_effects": self.side_effects,
                "required_permission": self.required_permission, "confirmation": self.confirmation,
                "timeout_s": self.timeout_s,
                "audit": {"log": True, "fields": ["tool", "tier", "args_digest", "result_code", "duration_ms",
                                                  "confirmed_by"]}}


@dataclass
class ToolContext:
    """Per-request context handed to tools. ``clock`` is unix seconds; ``extra`` holds injected services."""
    request_id: str
    clock: Callable[[], float] = time.time
    extra: Dict[str, Any] = field(default_factory=dict)


class Registry:
    def __init__(self, audit, *, enabled: Optional[Iterable[str]] = None) -> None:
        self._tools: Dict[str, ToolSpec] = {}
        self._enabled_cfg: Optional[FrozenSet[str]] = frozenset(enabled) if enabled is not None else None
        self.audit = audit

    # ------------------------------------------------------------------ registration
    def register(self, spec: ToolSpec) -> None:
        if not _NAME_RE.match(spec.name):
            raise js.SchemaError(f"bad tool name {spec.name!r}")
        if spec.name in self._tools:
            raise js.SchemaError(f"tool {spec.name} registered twice")
        if spec.risk_tier not in CONFIRMATION_FOR_TIER:
            raise js.SchemaError("risk_tier must be 0-4 (Tier X tools cannot be registered)")
        if not 0 < spec.timeout_s <= 30:
            raise js.SchemaError("timeout_s must be in (0, 30]")
        js.check_schema(spec.parameters)
        self._tools[spec.name] = spec

    @property
    def enabled(self) -> List[str]:
        names = sorted(self._tools)
        return names if self._enabled_cfg is None else [n for n in names if n in self._enabled_cfg]

    def specs(self) -> List[ToolSpec]:
        return [self._tools[n] for n in self.enabled]

    def get(self, name: str) -> ToolSpec:
        spec = self._tools.get(name) if isinstance(name, str) else None
        if spec is None:
            raise ToolRefused("unknown_tool", "I can't do that.")
        if name not in self.enabled:
            raise ToolRefused("tool_not_enabled", "That ability is turned off.")
        return spec

    def check(self, name: Any, args: Any) -> Tuple[ToolSpec, Dict[str, Any]]:
        spec = self.get(name)
        try:
            return spec, js.validate(spec.parameters, args)
        except js.ArgumentError as e:
            log.info("tool %s refused reason=%s", spec.name, e.reason)
            raise ToolRefused("invalid_arguments", spec.invalid_speech or "I couldn't use that request safely.") from None

    # ------------------------------------------------------------------ execution
    async def run(self, name: Any, args: Any, ctx: ToolContext, *, confirmed_by: str = "none") -> ToolResult:
        """Validate, run with a timeout, cap the output, audit. Refusals are audited and returned as results."""
        started = time.perf_counter()
        tool = name if isinstance(name, str) and _NAME_RE.match(name) else "invalid"
        tier: Optional[int] = None
        try:
            spec, clean = self.check(name, args)
            tier = spec.risk_tier
            self.audit.ensure_writable()               # no audit, no action: raises AuditUnavailable (Run 8, W2)
            try:
                result = await asyncio.wait_for(spec.func(clean, ctx), timeout=spec.timeout_s)
            except asyncio.TimeoutError:
                result = ToolResult("timeout", "That took too long, so I stopped.")
            except ToolRefused:
                raise
            except Exception as e:                                   # type only, never the message
                log.error("tool %s failed type=%s", spec.name, type(e).__name__)
                result = ToolResult("tool_error", "Something went wrong with that.")
        except ToolRefused as r:
            result = ToolResult(r.code, r.speech)
        if len(result.speech) > MAX_SPEECH_CHARS:
            result = ToolResult(result.code, result.speech[:MAX_SPEECH_CHARS - 1] + "…", result.data,
                                result.reads_document)
        self.audit.record(request_id=ctx.request_id, tool=tool, tier=tier, args=args, result_code=result.code,
                          duration_ms=(time.perf_counter() - started) * 1000, confirmed_by=confirmed_by)
        return result
