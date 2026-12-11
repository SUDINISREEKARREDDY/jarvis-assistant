"""Run 8 W2: static and dynamic checks behind ``docs/SECURITY_EVIDENCE.md`` that no earlier test covered.

* no unsafe deserialisation (pickle, marshal, shelve, yaml) and no dynamic import except two reviewed constants;
* every listener is loopback: one ``uvicorn.run`` with the validated host, no other server or raw socket;
* every HTTP client ignores proxies, follows no redirects and is created only in a reviewed module;
* no log call formats message content, tokens, ids or exception text; audit lines hold digests only;
* only the Yes decision writes a conversation and only the /memories API writes a memory;
* the web page has no way to reach the agent, and a chat message never runs a tool;
* no audit log, no action.
"""
from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

import pytest

from backend.agent.audit import AuditLog, AuditUnavailable
from backend.agent.config import AgentConfig
from backend.agent.factory import build_agent
from backend.agent.registry import ToolContext
from backend.config import ConfigError, Settings
from p1_support import db_path_in, decide, end, new_session, say
from test_agent_static import REPO, rel

SOURCES = sorted(p for d in ("backend", "voice", "tools") for p in (REPO / d).rglob("*.py")
                 if "tests" not in p.relative_to(REPO).parts)
TREES = {rel(p): ast.parse(p.read_text()) for p in SOURCES}
FRONTEND = sorted(p for p in (REPO / "frontend" / "src").rglob("*.js*")
                  if not {"__tests__", "test"} & set(p.relative_to(REPO).parts))
MARK = "PELICAN-7731"


def dotted(node) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join(reversed(parts + ([node.id] if isinstance(node, ast.Name) else ["?"])))


def calls(tree):
    return [(n, dotted(n.func)) for n in ast.walk(tree) if isinstance(n, ast.Call)]


def imports(tree):
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            yield from (a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            yield n.module


def test_the_scan_sees_the_product():
    assert {"backend/main.py", "backend/agent/registry.py", "voice/daemon.py", "tools/bench_voice_models.py"} <= set(TREES)
    assert {"api.js", "App.jsx", "VoicePanel.jsx"} <= {p.name for p in FRONTEND}


# ------------------------------------------------------------------ code execution and deserialisation
UNSAFE_MODULES = {"pickle", "cPickle", "_pickle", "marshal", "shelve", "dill", "joblib", "cloudpickle", "yaml",
                  "jsonpickle", "code", "codeop", "pty", "commands"}


def test_no_unsafe_deserialisation_module_is_imported():
    bad = [(f, m) for f, t in TREES.items() for m in imports(t) if m.split(".")[0] in UNSAFE_MODULES]
    assert bad == []


def test_no_eval_exec_or_shell_anywhere_including_dev_tools():
    bad = []
    for f, t in TREES.items():
        for n, name in calls(t):
            if name in ("eval", "exec", "compile", "builtins.eval", "builtins.exec", "os.system", "os.popen"):
                bad.append((f, n.lineno, name))
            if any(k.arg == "shell" and not (isinstance(k.value, ast.Constant) and k.value.value is False)
                   for k in n.keywords):
                bad.append((f, n.lineno, "shell="))
    assert bad == []


def test_dynamic_imports_are_two_reviewed_constants():
    found = {(f, name.split(".")[-1]) for f, t in TREES.items() for n, name in calls(t)
             if name.split(".")[-1] in ("__import__", "import_module")}
    assert found == {("backend/main.py", "__import__"), ("voice/audio_io.py", "import_module")}
    for n, name in calls(TREES["backend/main.py"]):
        if name == "__import__":
            assert isinstance(n.args[0], ast.Constant) and n.args[0].value == "backend.api.voice"
    assert 'LIBRARY = "sounddevice"' in (REPO / "voice/audio_io.py").read_text()


# ------------------------------------------------------------------ listeners
def test_the_only_listener_is_uvicorn_on_the_validated_host():
    runs = [(f, n) for f, t in TREES.items() for n, name in calls(t) if name in ("uvicorn.run", "uvicorn.Server",
                                                                                "uvicorn.Config")]
    assert [f for f, _ in runs] == ["backend/__main__.py"]
    kw = {k.arg: k.value for k in runs[0][1].keywords}
    assert dotted(kw["host"]) == "settings.host" and dotted(kw["port"]) == "settings.port"
    assert kw["proxy_headers"].value is False and kw["access_log"].value is False


def test_no_other_server_or_raw_socket():
    bad = [(f, m) for f, t in TREES.items() for m in imports(t)
           if m.split(".")[0] in {"socket", "socketserver", "xmlrpc", "websockets", "zeroconf", "ftplib", "smtplib",
                                  "telnetlib"} or m in ("http.server", "wsgiref.simple_server")]
    bad += [(f, name) for f, t in TREES.items() for _, name in calls(t)
            if name.split(".")[-1] in ("start_server", "start_unix_server", "create_server", "serve_forever",
                                       "create_datagram_endpoint")]
    assert bad == []


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "192.168.1.10", "10.0.0.1", "example.com", "127.0.0.1.evil.com",
                                  "localhost.evil.com", "2130706433", "0x7f000001", "169.254.169.254", "*"])
def test_a_non_loopback_listener_or_model_server_is_refused(host):
    with pytest.raises(ConfigError):
        Settings(host=host)
    with pytest.raises(ConfigError):
        Settings(ollama_url="http://[::]:11434" if host == "::" else f"http://{host}:11434")


def test_scripts_and_the_dev_server_bind_loopback_only():
    assert 'host: "127.0.0.1"' in (REPO / "frontend/vite.config.js").read_text()
    scripts = json.loads((REPO / "frontend/package.json").read_text())["scripts"]
    assert not any("--host" in v for v in scripts.values()), scripts
    for sh in [REPO / "run.sh", *sorted((REPO / "voice").glob("*.sh"))]:
        txt = sh.read_text()
        assert "0.0.0.0" not in txt and not re.search(r"JARVIS_HOST=(?!127\.0\.0\.1)", txt), sh.name


# ------------------------------------------------------------------ outbound connections
HTTP_CLIENT_MODULES = {"backend/ollama_service.py", "backend/agent/llm_router.py", "voice/backend_client.py",
                       "voice/demo_file_conversation.py", "tools/bench_voice_models.py"}


def test_http_clients_are_reviewed_ignore_proxies_and_follow_no_redirects():
    users = set()
    for f, t in TREES.items():
        for n, name in calls(t):
            if name in ("httpx.AsyncClient", "httpx.Client"):
                users.add(f)
                kw = {k.arg: k.value for k in n.keywords}
                if "transport" in kw and isinstance(kw["transport"], ast.Call):      # in-process ASGI (dev tools only)
                    assert f in ("voice/demo_file_conversation.py", "tools/bench_voice_models.py"), f
                    continue
                for flag in ("trust_env", "follow_redirects"):
                    assert flag in kw and kw[flag].value is False, (f, n.lineno, flag)
            assert name not in {"httpx." + m for m in ("get", "post", "put", "patch", "delete", "request", "stream")}, f
    assert users == HTTP_CLIENT_MODULES
    other = [(f, m) for f, t in TREES.items() for m in imports(t)
             if m.split(".")[0] in ("requests", "aiohttp", "urllib3") or m in ("urllib.request", "http.client")]
    assert other == []


# ------------------------------------------------------------------ logs
FORBIDDEN_LOG_NAMES = {"text", "transcript", "sentence", "reply", "message", "content", "delta", "utterance",
                       "session_id", "sid", "phrase", "answer", "question", "body", "prompt", "token", "document",
                       "args", "arguments", "query", "title", "memory", "raw", "payload", "data", "speech",
                       "expression", "path"}
LOGGERS = {"log", "logger", "security_log", "access_logger"}
LEVELS = {"debug", "info", "warning", "error", "critical", "exception", "log"}


def _log_problems(tree):
    out = []
    for n, name in calls(tree):
        owner, _, level = name.rpartition(".")
        if owner not in LOGGERS or level not in LEVELS:
            continue
        if level == "exception" or any(k.arg in ("exc_info", "stack_info") for k in n.keywords):
            out.append((n.lineno, "traceback"))
        if not n.args or not isinstance(n.args[0], ast.Constant):
            out.append((n.lineno, "message is not a constant"))
        for a in n.args[1:]:
            if isinstance(a, ast.Call) and dotted(a.func) == "len":
                continue                                       # lengths are allowed
            used = {x.id for x in ast.walk(a) if isinstance(x, ast.Name)} | {
                x.attr for x in ast.walk(a) if isinstance(x, ast.Attribute)}
            if isinstance(a, ast.Attribute) and dotted(a) in ("reply.kind", "reply.code", "result.model",
                                                              "result.fallback_used", "result.created"):
                continue
            if used & FORBIDDEN_LOG_NAMES:
                out.append((n.lineno, sorted(used & FORBIDDEN_LOG_NAMES)))
            if isinstance(a, ast.Name) and a.id in ("e", "exc", "error", "err"):
                out.append((n.lineno, "exception text"))
    return out


def test_no_log_call_formats_content_tokens_ids_or_exception_text():
    found = {f: p for f, t in TREES.items() if f.startswith("backend/") and (p := _log_problems(t))}
    assert found == {}


def test_the_log_check_itself_catches_leaks():
    for bad in ('log.info("x %s", message)', 'log.info(f"x {message}")', 'logger.error("x %s", exc)',
                'log.exception("boom")', 'log.error("x", exc_info=True)', 'log.info("t %s", hub.token)',
                'security_log.warning("%s", request.session_id)', 'log.info("%s", str(body.text)[:10])'):
        assert _log_problems(ast.parse(bad)), bad
    for ok in ('log.info("chars=%d", len(message))', 'log.error("x type=%s", type(e).__name__)',
               'log.info("kind=%s", reply.kind)'):
        assert _log_problems(ast.parse(ok)) == [], ok


# ------------------------------------------------------------------ audit
AUDIT_KEYS = {"t", "request_id", "tool", "tier", "args_digest", "result_code", "duration_ms", "confirmed_by"}


@pytest.mark.anyio
async def test_audit_lines_of_every_tool_hold_digests_only(tmp_path, jarvis_logs):
    """Every registered tool, with the marker in each string argument: the line has the fixed keys and no content."""
    root = Path(os.path.realpath(tmp_path)) / "home" / "Files"
    root.mkdir(parents=True, mode=0o700)
    (root / f"{MARK}.txt").write_text(f"document text {MARK}")
    s = Settings(db_path=db_path_in(tmp_path))
    os.makedirs(os.path.dirname(s.db_path), mode=0o700)
    agent = build_agent(s, config=AgentConfig(approved_roots=(str(root),)), launcher=lambda b: 0, home=str(root.parent))
    specs = agent.registry.specs()
    for spec in specs:
        props = spec.parameters.get("properties", {})
        args = {k: (MARK if p["type"] == "string" else 1) for k, p in props.items()}
        await agent.registry.run(spec.name, args, ToolContext("r"))
    ok = await agent.registry.run("read_approved_document", {"root": "Files", "path": f"{MARK}.txt"}, ToolContext("r"))
    assert ok.code == "ok" and MARK in ok.speech + json.dumps(ok.data)            # the marker really went through
    blob = (Path(s.db_path).parent / "audit" / "audit.jsonl").read_text()
    lines = [json.loads(x) for x in blob.splitlines()]
    assert {x["tool"] for x in lines} == {x.name for x in specs} and all(set(x) == AUDIT_KEYS for x in lines)
    assert all(re.fullmatch(r"[0-9a-f]{64}", x["args_digest"]) for x in lines)
    assert MARK not in blob and MARK not in jarvis_logs.text


@pytest.mark.anyio
async def test_no_audit_log_no_action(tmp_path, jarvis_logs):
    """An action must never happen unaudited: if the audit file cannot be written, the tool is not run."""
    d = tmp_path / "audit"
    launched = []
    agent = build_agent(Settings(), audit=AuditLog(str(d)), launcher=lambda b: launched.append(b) or 0)
    assert (await agent.registry.run("open_application", {"app": "Safari"}, ToolContext("r"))).code == "ok"
    assert len(launched) == 1
    for break_it in ("mode", "symlink", "gone"):
        f = d / "audit.jsonl"
        if f.is_symlink() or f.exists():
            f.unlink()
        if break_it == "mode":
            f.write_text("")
            os.chmod(f, 0o644)
        elif break_it == "symlink":
            (tmp_path / "victim").write_text("keep")
            f.symlink_to(tmp_path / "victim")
        else:
            d.rmdir()
        with pytest.raises(AuditUnavailable):
            await agent.registry.run("open_application", {"app": "Safari"}, ToolContext("r"))
        assert len(launched) == 1, break_it
    assert (tmp_path / "victim").read_text() == "keep"
    assert "the tool was not run" in jarvis_logs.text


# ------------------------------------------------------------------ persistence
def _callers(name):
    """(file, enclosing function) of every reference to ``name`` outside its definition and imports."""
    out = set()
    for f, t in TREES.items():
        for fn in ast.walk(t):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name != name:
                for n in ast.walk(fn):
                    if isinstance(n, ast.Name) and n.id == name:
                        out.add((f, fn.name))
    return out


def test_only_the_yes_decision_saves_and_only_the_memories_api_writes_memories():
    assert _callers("save_session") == {("backend/chat_service.py", "_save")}
    assert _callers("_save") == {("backend/chat_service.py", "decide")}
    assert _callers("create_memory") == {("backend/api/memories.py", "create")}
    src = (REPO / "backend/chat_service.py").read_text()
    body = src[src.index("async def decide("):src.index("async def _save(")]
    assert body.index("if body.save is not True:") < body.index("_save(request, s)")      # No is handled first
    writers = {f for f, t in TREES.items() for n in ast.walk(t) if isinstance(n, ast.Constant)
               and isinstance(n.value, str) and re.search(r"\bINSERT INTO (conversations|messages|memories)\b", n.value)}
    assert writers == {"backend/storage/repositories.py"}


# ------------------------------------------------------------------ the page, the chat and the agent
def test_the_web_page_never_names_the_daemon_routes_or_token():
    src = {p.name: p.read_text() for p in FRONTEND}
    for name, txt in src.items():
        assert not re.search(r"/voice/(agent|commands)|voice-token", txt, re.I), name
        assert not re.search(r"dangerouslySetInnerHTML|\.innerHTML|\beval\(|new Function|document\.write|localStorage"
                             r"|indexedDB|getUserMedia|MediaRecorder|new WebSocket", txt), name
        assert not re.search(r"""["'`]https?://""", txt), name                       # same origin only
    html = (REPO / "frontend/index.html").read_text()
    assert not re.search(r"https?://|<script>|\son\w+=", html)


@pytest.mark.anyio
async def test_a_chat_message_never_runs_a_tool(fake_ollama, tmp_path, monkeypatch):
    """The agent is reachable only with the daemon's token: the same words typed in the chat are only a prompt, and
    a saved or unsaved chat writes no audit line."""
    import httpx
    from backend.main import create_app

    launched = []
    app = create_app(Settings(voice_enabled=True, db_path=db_path_in(tmp_path)),
                     transport=httpx.MockTransport(fake_ollama))
    app.state.agent_overrides = {"launcher": lambda b: launched.append(b) or 0}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8001") as c:
            sid = await new_session(c)
            assert (await say(c, sid, "open Safari"))["response"] == "Hello from qwen"
            r = await c.post("/chat", json={"message": "open Safari"})
            assert r.status_code == 200
            await end(c, sid)
            assert (await decide(c, sid, False)).json() == {"saved": False, "discarded": True}
            page = await c.post("/voice/agent", json={"text": "open Safari"}, headers={"Origin": "http://127.0.0.1:8001"})
            assert page.status_code == 401 and page.json()["code"] == "voice_unauthorized"
            token = app.state.voice.token
            ok = await c.post("/voice/agent", json={"text": "open Safari"}, headers={"x-jarvis-voice-token": token})
            assert ok.json()["kind"] == "tool" and len(launched) == 1                  # the daemon route does work
            audit = Path(app.state.settings.db_path).parent / "audit" / "audit.jsonl"
            assert len(audit.read_text().splitlines()) == 1
            os.chmod(audit, 0o644)                                                     # now unusable
            refused = await c.post("/voice/agent", json={"text": "open Safari"}, headers={"x-jarvis-voice-token": token})
            assert refused.status_code == 503 and refused.json()["code"] == "agent_unavailable" and len(launched) == 1
