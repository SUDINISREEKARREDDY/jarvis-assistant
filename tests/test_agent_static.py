"""Run 4 M5 static checks over every Python source under backend/ and voice/ (tests excluded):
no shell execution, no AppleScript, no TCC-requiring macOS API, process launches only at three reviewed places
with fixed argv lists, no tool above Tier 2 registered by the product code, and the agent reachable only
through the token-protected daemon route /voice/agent (Run 5)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from backend.agent.factory import build_agent
from backend.config import Settings

REPO = Path(__file__).resolve().parents[1]
SOURCES = sorted(p for d in ("backend", "voice") for p in (REPO / d).rglob("*.py")
                 if "tests" not in p.relative_to(REPO).parts)
# The only modules allowed to start a process, each with a fixed argv list and shell=False:
# storage/acl.py (P0, `/bin/ls -le` ACL check), voice/tts.py (`say` fallback), agent/tools_mac.py (`open -b`).
PROCESS_ALLOWED = {"backend/storage/acl.py", "voice/tts.py", "backend/agent/tools_mac.py"}

FORBIDDEN = {
    "shell=True": r"shell\s*=\s*True",
    "os.system": r"\bos\.system\s*\(",
    "os.popen": r"\bos\.popen\s*\(",
    "os.exec*/spawn*": r"\bos\.(?:exec[lv]p?e?|spawn[lv]p?e?|posix_spawnp?)\s*\(",
    "pty": r"^\s*(?:import pty|from pty )",
    "AppleScript / osascript / JXA": r"osascript|AppleScript|NSAppleScript|OSAScript|JavaScriptForAutomation",
    "pyobjc / Cocoa bridges": r"^\s*(?:import|from)\s+(?:objc|AppKit|Foundation|Quartz|CoreGraphics|ApplicationServices"
                              r"|ScriptingBridge|AVFoundation|EventKit|Contacts|Photos|ScreenCaptureKit)\b",
    "TCC APIs": r"AVCaptureDevice|EKEventStore|CNContactStore|PHPhotoLibrary|AXIsProcessTrusted|CGEventTap"
                r"|CGWindowListCreateImage|CGRequestScreenCaptureAccess|SCShareableContent|NSWorkspace",
    "keystroke / UI scripting": r"pyautogui|pynput|keystroke|CGEventPost",
    "tccutil / defaults write": r"tccutil|defaults\s+write",
}


def rel(p: Path) -> str:
    return str(p.relative_to(REPO))


def test_sources_were_found():
    names = {rel(p) for p in SOURCES}
    assert {"backend/agent/tools_mac.py", "backend/agent/registry.py", "voice/daemon.py"} <= names


@pytest.mark.parametrize("label", sorted(FORBIDDEN))
def test_forbidden_patterns_are_absent(label):
    pat = re.compile(FORBIDDEN[label], re.M)
    hits = [rel(p) for p in SOURCES if pat.search(p.read_text())]
    assert hits == [], hits


def _calls(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            owner = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
            yield node, owner, name


def test_process_launches_only_in_reviewed_modules():
    users = {rel(p) for p in SOURCES if re.search(r"^\s*(?:import subprocess|from subprocess )", p.read_text(), re.M)}
    assert users <= PROCESS_ALLOWED, users - PROCESS_ALLOWED


def test_every_subprocess_call_has_a_literal_argv_list_and_no_shell():
    for p in SOURCES:
        if rel(p) not in PROCESS_ALLOWED:
            continue
        for node, owner, name in _calls(ast.parse(p.read_text())):
            if owner == "subprocess" and name in ("run", "Popen", "call", "check_call", "check_output"):
                assert node.args and isinstance(node.args[0], ast.List), (rel(p), node.lineno)
                kw = {k.arg: k.value for k in node.keywords}
                assert "shell" not in kw or (isinstance(kw["shell"], ast.Constant) and kw["shell"].value is False)
                first = node.args[0].elts[0]
                assert not (isinstance(first, ast.Constant) and " " in str(first.value)), (rel(p), node.lineno)


def test_the_open_launcher_never_uses_dash_a_or_a_path():
    src = (REPO / "backend/agent/tools_mac.py").read_text()
    assert '["/usr/bin/open", "-b", bundle_id]' in src
    assert not re.search(r'"/usr/bin/open",\s*"-a"', src) and '"open", "-a"' not in src


def test_launch_bundle_is_called_only_as_the_default_launcher():
    hits = []
    for p in SOURCES:
        for i, line in enumerate(p.read_text().splitlines(), 1):
            if "launch_bundle" in line and not line.lstrip().startswith(("def launch_bundle", "#")):
                hits.append((rel(p), line.strip()))
    assert hits == [("backend/agent/tools_mac.py", "launch = launcher or launch_bundle")], hits


def test_no_eval_or_exec():
    for p in SOURCES:
        for node, owner, name in _calls(ast.parse(p.read_text())):
            if not owner and name in ("eval", "exec", "compile"):
                raise AssertionError((rel(p), node.lineno, name))


def test_product_code_registers_no_tool_above_tier_2():
    specs = build_agent(Settings(), launcher=lambda b: 0).registry.specs()
    assert specs and max(s.risk_tier for s in specs) <= 2
    assert {s.name for s in specs} == {"get_time", "get_date", "jarvis_status", "list_capabilities",
                                       "open_application", "search_approved_folder", "read_approved_document",
                                       "get_datetime", "calculate", "convert_units"}     # Run 8 (W1): Tier 0
    assert {s.name for s in specs if s.risk_tier == 0} >= {"get_datetime", "calculate", "convert_units"}


def test_agent_is_reachable_only_through_the_daemon_route():
    """Run 5 (R2): the agent is exposed by exactly one route, the token-protected daemon route /voice/agent inside
    the existing voice router (no main.py change). No other backend module imports the agent."""
    from backend.main import app

    def walk(routes):
        for r in routes:
            if getattr(r, "path", None):
                yield r.path
            inner = getattr(r, "original_router", None) or getattr(r, "router", None)
            if inner is not None and inner is not r:
                yield from walk(getattr(inner, "routes", []))
    paths = set(walk(app.routes))
    # The walk must really see the included routers (Run 4's version did not: it passed vacuously).
    assert {"/chat", "/chat/stream", "/sessions/{session_id}/cancel", "/voice/status", "/voice/control"} <= paths
    assert {p for p in paths if "agent" in p or "tool" in p} == {"/voice/agent"}, paths
    importers = {rel(p) for p in SOURCES if rel(p).startswith("backend/") and not rel(p).startswith("backend/agent/")
                 and "backend.agent" in p.read_text()}
    assert importers == {"backend/api/voice.py"}, importers
