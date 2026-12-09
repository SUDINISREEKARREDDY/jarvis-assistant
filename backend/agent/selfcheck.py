"""Read-only self-check of the agent setup (Run 5, R3).

    .venv/bin/python -m backend.agent.selfcheck --config ~/Desktop/JARVIS-Development/jarvis-config/agent.json

Loads the agent config with the real loader, builds the agent (approved roots validated), then, through the
orchestrator: searches for and reads ``hello.txt`` in the first approved root, and checks that a ``..`` path,
an absolute path, a hidden file, a missing file and an unapproved folder are refused. It never writes anything:
the audit log is kept in memory, no app is launched (the launcher refuses), the folder is only read, and only
result codes are printed (no file content).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import List, Optional, Sequence, Tuple

from backend.agent.audit import AuditLog
from backend.agent.config import load_agent_config
from backend.agent.factory import build_agent
from backend.agent.orchestrator import Step
from backend.agent.registry import ToolContext
from backend.agent.tools_mac import UNTRUSTED_HEADER
from backend.config import Settings


def _no_launch(bundle_id: str) -> int:
    raise RuntimeError("the self-check never launches apps")


async def run_checks(config_path: str, *, home: Optional[str] = None) -> List[Tuple[str, bool, str]]:
    cfg = load_agent_config(config_path)
    if not cfg.approved_roots:
        return [("approved roots configured", False, "none")]
    agent = build_agent(Settings(), config=cfg, audit=AuditLog(), launcher=_no_launch, home=home)
    label = os.path.basename(cfg.approved_roots[0])
    ctx = ToolContext(request_id="selfcheck")
    out: List[Tuple[str, bool, str]] = [("approved roots configured", True, label)]

    async def step(tool, **args):
        r = await agent.run_plan([Step(tool, args)], ctx)
        return r.results[-1] if r.results else None

    r = await step("search_approved_folder", root=label, query="hello")
    found = [i["path"] for i in (r.data or {}).get("results", [])] if r else []
    out.append(("search finds hello.txt", r is not None and r.code == "ok" and "hello.txt" in found, r.code if r else "-"))
    r = await step("read_approved_document", root=label, path="hello.txt")
    ok = r is not None and r.code == "ok" and r.reads_document and r.data["document"].startswith(UNTRUSTED_HEADER)
    out.append(("read hello.txt (returned as untrusted data)", ok, r.code if r else "-"))
    for desc, path, want in (("'..' refused", "../hello.txt", "bad_path"),
                             ("absolute path refused", "/etc/hosts.txt", "bad_path"),
                             ("hidden file refused", ".hidden.txt", "bad_path"),
                             ("missing file reported", "no-such-file-selfcheck.txt", "not_found")):
        r = await step("read_approved_document", root=label, path=path)
        out.append((desc, r is not None and r.code == want, r.code if r else "-"))
    r = await step("search_approved_folder", root="Documents" if label.lower() != "documents" else "Desktop",
                   query="x")
    out.append(("unapproved folder refused", r is not None and r.code == "root_not_approved", r.code if r else "-"))
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m backend.agent.selfcheck", description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=os.environ.get("JARVIS_AGENT_CONFIG_FILE"))
    a = ap.parse_args(argv)
    if not a.config:
        print("FAIL: no agent config (use --config or JARVIS_AGENT_CONFIG_FILE)")
        return 2
    results = asyncio.run(run_checks(os.path.expanduser(a.config)))
    for desc, ok, code in results:
        print(f"{'PASS' if ok else 'FAIL'}  {desc}  [{code}]")
    passed = all(ok for _, ok, _ in results)
    print("ALL PASSED" if passed else "SOME CHECKS FAILED")
    return 0 if passed else 1


if __name__ == "__main__":                                   # pragma: no cover
    sys.exit(main())
