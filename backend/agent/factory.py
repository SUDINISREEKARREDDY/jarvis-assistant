"""Builds the agent from settings (not wired to any HTTP route in Run 4)."""
from __future__ import annotations

import os
import time
from typing import Optional

from backend.agent.audit import AuditLog
from backend.agent.capabilities import capability_text
from backend.agent.config import AgentConfig, load_agent_config
from backend.agent.llm_router import LLMRouter, ollama_complete
from backend.agent.orchestrator import Orchestrator
from backend.agent.registry import Registry
from backend.agent.router import RuleRouter
from backend.agent.tools_basic import register_basic
from backend.agent.tools_local import register_local
from backend.agent.tools_mac import register_mac


def audit_dir_for(settings) -> Optional[str]:
    return os.path.join(os.path.dirname(settings.db_path), "audit") if settings.db_path else None


def build_agent(settings, *, config: Optional[AgentConfig] = None, audit: Optional[AuditLog] = None,
                launcher=None, home: Optional[str] = None, clock=time.monotonic,
                ollama_transport=None) -> Orchestrator:
    cfg = config if config is not None else load_agent_config(settings.agent_config_file)
    audit = audit if audit is not None else AuditLog(audit_dir_for(settings))
    registry = Registry(audit, enabled=cfg.enabled_tools)
    register_basic(registry)
    register_local(registry)                      # Run 8 (W1): Tier 0 local tools
    register_mac(registry, cfg, launcher=launcher, home=home)
    llm = LLMRouter(ollama_complete(settings, transport=ollama_transport), registry)
    custom = [name for name, _ in cfg.custom_apps]
    orch = Orchestrator(registry, rules=RuleRouter(custom), llm=llm, llm_enabled=settings.agent_llm_routing, clock=clock)
    orch.capabilities = capability_text(registry.enabled, (*cfg.apps, *custom), [os.path.basename(r) for r in cfg.approved_roots])
    return orch
