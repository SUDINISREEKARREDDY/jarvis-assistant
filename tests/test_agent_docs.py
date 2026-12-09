"""docs/TOOLS.md lists exactly the registered tools with their tiers (Run 4, M4)."""
from __future__ import annotations

import re
from pathlib import Path

from backend.agent.factory import build_agent
from backend.config import Settings

DOC = Path(__file__).resolve().parents[1] / "docs" / "TOOLS.md"


def test_tools_table_matches_the_registry():
    rows = re.findall(r"^\| `([a-z_]+)` \| (\d) \|", DOC.read_text(), re.M)
    reg = build_agent(Settings()).registry
    assert {n: int(t) for n, t in rows} == {s.name: s.risk_tier for s in reg.specs()}


def test_every_tool_follows_the_definition_shape():
    for spec in build_agent(Settings()).registry.specs():
        d = spec.describe()
        assert set(d) == {"name", "description", "parameters", "risk_tier", "side_effects", "required_permission",
                          "confirmation", "timeout_s", "audit"}
        assert d["parameters"]["additionalProperties"] is False
        assert d["audit"]["fields"] == ["tool", "tier", "args_digest", "result_code", "duration_ms", "confirmed_by"]
