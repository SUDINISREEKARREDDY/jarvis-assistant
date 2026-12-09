"""Run 4 M4: backend/agent — schema validation, registry (allowlist, unknown/disabled tools, timeout, output cap),
audit log (digest only, owner-only, append-only), rules-first routing (scripted Tier 0 intents: 100%),
control precedence, step limit, confirmation tiers, taint, LLM routing behind a flag (off by default)."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import time

import httpx
import pytest

from backend.agent import schema as js
from backend.agent.audit import AuditLog, AuditUnavailable, args_digest
from backend.agent.config import DEFAULT_APPS, AgentConfigError, load_agent_config
from backend.agent.factory import build_agent
from backend.agent.llm_router import LLMRouter, ollama_complete
from backend.agent.orchestrator import Orchestrator, Step
from backend.agent.registry import Registry, ToolContext, ToolResult, ToolSpec
from backend.agent.router import CONTROL, RuleRouter
from backend.agent.tools_basic import NO_ARGS, register_basic
from backend.config import ConfigError, Settings, load_settings

pytestmark = pytest.mark.anyio
CTX = ToolContext(request_id="req1", clock=lambda: 1_765_000_000.0)

# ------------------------------------------------------------------ scripted Tier 0 intents
TIER0 = {
    "get_time": ["What time is it?", "what's the time", "What is the time?", "Hey JARVIS, what time is it?",
                 "JARVIS, what time is it now?", "tell me the time", "Tell me the time, please.", "time",
                 "current time", "Do you know what time it is?", "do you know the time", "what's the time now",
                 "What time is it right now?", "Could you tell me the time?", "Can you tell me the time please?",
                 "got the time?", "the time", "What's the time, JARVIS?"],
    "get_date": ["What's the date?", "what is the date today", "What day is it?", "what day is today",
                 "What's today's date?", "tell me the date", "Tell me today's date.", "today's date", "date",
                 "What date is it today?", "which day is it", "Hey JARVIS what's today", "what is today",
                 "JARVIS, what's the date today?", "Could you tell me the date?", "the date"],
    "jarvis_status": ["status", "JARVIS status", "system status", "status report", "Are you online?",
                      "are you working", "are you ok", "Are you okay?", "how are your systems",
                      "is everything ok", "Is everything working?", "Hey JARVIS, status report."],
    "list_capabilities": ["What can you do?", "help", "Help!", "what are your skills", "What are your abilities?",
                          "what are your capabilities", "what tools do you have", "list your skills",
                          "List your tools.", "list capabilities", "Hey JARVIS, what can you do?"],
}
CHAT = ["What time does the shop open tomorrow?", "Write a poem about time", "time flies like an arrow",
        "What's the date of the next full moon?", "Is today a holiday in India?", "what's the status of my order",
        "help me write an email", "Can you help me with Python?", "What can you do about my headache?",
        "Tell me a story", "what day is Christmas this year", "stop the music in the song lyrics", "dates are tasty",
        "how do I set the time on my watch", "status of the Mars rover", "what are your thoughts on tea"]
CONTROLS = {"Hey JARVIS, stop.": "stop_speaking", "stop listening": "stop_listening", "Mute": "mute",
            "goodbye JARVIS": "end_conversation", "save this conversation": "end_conversation",
            "never mind": "stop_speaking", "Remember that my locker is 12": "remember_refused",
            "cancel": "stop_speaking"}


def test_scripted_tier0_intents_route_100_percent():
    r = RuleRouter()
    total = ok = 0
    for tool, phrases in TIER0.items():
        for p in phrases:
            total += 1
            intent = r.route(p)
            ok += intent.kind == "tool" and intent.name == tool
            assert (intent.kind, intent.name) == ("tool", tool), p
    assert total >= 55 and ok == total                      # 100% of the scripted set


@pytest.mark.parametrize("text", CHAT)
def test_ordinary_requests_stay_chat(text):
    assert RuleRouter().route(text).kind == "chat"


@pytest.mark.parametrize("text,cmd", CONTROLS.items())
def test_control_words_win(text, cmd):
    i = RuleRouter().route(text)
    assert i.kind == "control" and i.name == ("stop_listening" if cmd == "mute" else cmd)


def test_control_phrases_equal_the_voice_daemon():
    from voice.commands import _RULES, Command
    mapping = {Command.STOP_LISTENING: "stop_listening", Command.STOP_SPEAKING: "stop_speaking",
               Command.END_CONVERSATION: "end_conversation"}
    for cmd, phrases in _RULES.items():
        assert CONTROL[mapping[cmd]] == frozenset(phrases)


# ------------------------------------------------------------------ schema
@pytest.mark.parametrize("bad", [
    {"type": "object", "properties": {}},                                            # no additionalProperties:false
    {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": False},   # unbounded string
    {"type": "object", "properties": {"x": {"type": "number", "maximum": 1}}, "additionalProperties": False},
    {"type": "object", "properties": {"x": {"type": "string", "maxLength": 5, "format": "uri"}},
     "additionalProperties": False},
    {"type": "object", "properties": {"X-Y": {"type": "boolean"}}, "additionalProperties": False},
    {"type": "object", "properties": {}, "required": ["x"], "additionalProperties": False},
    {"type": "array"},
])
def test_unsupported_schemas_are_refused(bad):
    with pytest.raises(js.SchemaError):
        js.check_schema(bad)


S = {"type": "object", "additionalProperties": False, "required": ["app"],
     "properties": {"app": {"type": "string", "enum": ["Safari", "Notes"]},
                    "n": {"type": "integer", "minimum": 1, "maximum": 20},
                    "q": {"type": "string", "maxLength": 10, "pattern": r"[a-z ]+"},
                    "flag": {"type": "boolean"}}}


@pytest.mark.parametrize("args", [
    {"app": "Safari", "extra": 1}, {}, {"app": "Terminal"}, {"app": 5}, {"app": "Safari", "n": "3"},
    {"app": "Safari", "n": True}, {"app": "Safari", "n": 0}, {"app": "Safari", "n": 21},
    {"app": "Safari", "q": "x" * 11}, {"app": "Safari", "q": "rm -rf /"}, {"app": "Safari", "flag": 1},
    {"app": "Safari\x00"}, ["Safari"], None,
])
def test_invalid_arguments(args):
    js.check_schema(S)
    with pytest.raises(js.ArgumentError):
        js.validate(S, args)


def test_valid_arguments_are_copied():
    a = {"app": "Notes", "n": 3, "q": "hello", "flag": False}
    out = js.validate(S, a)
    assert out == a and out is not a


# ------------------------------------------------------------------ registry + audit
def make_registry(tmp_path=None, enabled=None):
    audit = AuditLog(str(tmp_path / "audit") if tmp_path else None, clock=lambda: 1_765_000_000.0)
    reg = Registry(audit, enabled=enabled)
    register_basic(reg)
    return reg


def tool(name, tier=0, func=None, timeout=1.0, params=None, reads=False):
    async def default(args, ctx):
        return ToolResult("ok", f"{name} done.", reads_document=reads)
    return ToolSpec(name=name, description=f"Do the {name} thing.", parameters=params or NO_ARGS, risk_tier=tier,
                    side_effects="test", required_permission="none", func=func or default, timeout_s=timeout)


async def test_unknown_tool_is_refused_and_audited():
    reg = make_registry()
    r = await reg.run("run_shell", {"cmd": "rm -rf ~"}, CTX)
    assert r.code == "unknown_tool"
    e = reg.audit.memory[-1]
    assert e["tool"] == "run_shell" and e["result_code"] == "unknown_tool" and e["tier"] is None
    assert "rm -rf" not in json.dumps(reg.audit.memory)
    r = await reg.run("../../etc", {}, CTX)
    assert r.code == "unknown_tool" and reg.audit.memory[-1]["tool"] == "invalid"


async def test_disabled_tool_is_refused():
    reg = make_registry(enabled=["get_time"])
    assert reg.enabled == ["get_time"]
    assert (await reg.run("get_date", {}, CTX)).code == "tool_not_enabled"
    assert (await reg.run("get_time", {}, CTX)).code == "ok"


async def test_invalid_arguments_refused_with_a_generic_message(jarvis_logs):
    reg = make_registry()
    r = await reg.run("get_time", {"tz": "Mars/Olympus"}, CTX)
    assert r.code == "invalid_arguments" and "Mars" not in r.speech and "Mars" not in jarvis_logs.text


def test_registration_rules():
    reg = make_registry()
    with pytest.raises(js.SchemaError):
        reg.register(tool("get_time"))                        # duplicate
    with pytest.raises(js.SchemaError):
        reg.register(tool("shell_x", tier=5))                 # Tier X does not exist
    with pytest.raises(js.SchemaError):
        reg.register(tool("Bad-Name"))
    with pytest.raises(js.SchemaError):
        reg.register(tool("slow_one", timeout=60))


async def test_timeout_and_errors_are_contained(jarvis_logs):
    reg = make_registry()

    async def sleepy(args, ctx):
        await asyncio.sleep(5)

    async def boom(args, ctx):
        raise RuntimeError("SECRET-INTERNAL /Users/x")

    async def chatty(args, ctx):
        return ToolResult("ok", "x" * 5000)

    reg.register(tool("sleepy_tool", func=sleepy, timeout=0.05))
    reg.register(tool("boom_tool", func=boom))
    reg.register(tool("chatty_tool", func=chatty))
    assert (await reg.run("sleepy_tool", {}, CTX)).code == "timeout"
    r = await reg.run("boom_tool", {}, CTX)
    assert r.code == "tool_error" and "SECRET" not in r.speech and "SECRET" not in jarvis_logs.text
    assert len((await reg.run("chatty_tool", {}, CTX)).speech) <= 600


async def test_audit_file_is_owner_only_append_only_and_has_digests(tmp_path):
    reg = make_registry(tmp_path)
    await reg.run("get_time", {}, CTX)
    await reg.run("nope_tool", {"secret": "hunter2"}, CTX)
    d = tmp_path / "audit"
    f = d / "audit.jsonl"
    assert stat.S_IMODE(os.lstat(d).st_mode) == 0o700 and stat.S_IMODE(os.lstat(f).st_mode) == 0o600
    lines = [json.loads(x) for x in f.read_text().splitlines()]
    assert [x["tool"] for x in lines] == ["get_time", "nope_tool"]
    assert set(lines[0]) == {"t", "request_id", "tool", "tier", "args_digest", "result_code", "duration_ms",
                             "confirmed_by"}
    assert lines[1]["args_digest"] == args_digest({"secret": "hunter2"}) and "hunter2" not in f.read_text()
    assert lines[0]["t"].endswith("+00:00")


def test_audit_refuses_symlinks_and_open_permissions(tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    (tmp_path / "audit").symlink_to(real)
    with pytest.raises(OSError):
        AuditLog(str(tmp_path / "audit"))
    loose = tmp_path / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)
    with pytest.raises(AuditUnavailable):
        AuditLog(str(loose))
    ok = tmp_path / "ok"
    log = AuditLog(str(ok))
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (ok / "audit.jsonl").symlink_to(victim)
    with pytest.raises(AuditUnavailable):
        log.record(request_id="r", tool="get_time", tier=0, args={}, result_code="ok", duration_ms=1)
    assert victim.read_text() == "keep"


def test_tier3_summary_is_redacted():
    log = AuditLog()
    key = "sk-ant-api03-" + "B" * 90
    log.record(request_id="r", tool="make_note", tier=3, args={}, result_code="ok", duration_ms=1,
               summary=f"create a note containing {key}")
    assert key not in log.memory[-1]["summary"]
    log.record(request_id="r", tool="get_time", tier=0, args={}, result_code="ok", duration_ms=1, summary="x")
    assert "summary" not in log.memory[-1]


# ------------------------------------------------------------------ Tier 0 tools
async def test_tier0_tools_speak():
    reg = make_registry()
    t = time.localtime(CTX.clock())
    r = await reg.run("get_time", {}, CTX)
    assert r.code == "ok" and r.speech.startswith("It's ") and r.data == {"hour": t.tm_hour, "minute": t.tm_min}
    r = await reg.run("get_date", {}, CTX)
    assert r.speech.startswith("Today is ") and str(t.tm_year) in r.speech
    r = await reg.run("list_capabilities", {}, ToolContext("r", extra={"specs": reg.specs()}))
    assert "tell the current local time" in r.speech and "tell today's date" in r.speech

    async def status():
        return {"model": "unavailable", "voice": "offline"}
    r = await reg.run("jarvis_status", {}, ToolContext("r", extra={"status": status}))
    assert r.speech == "The language model is unavailable right now. Voice is offline."


# ------------------------------------------------------------------ orchestrator
def orch(reg=None, **kw):
    return Orchestrator(reg or make_registry(), **kw)


async def test_handle_tool_chat_and_control():
    o = orch()
    assert (await o.handle("What time is it?", CTX)).kind == "tool"
    assert (await o.handle("Write me a haiku", CTX)).kind == "chat"
    r = await o.handle("stop listening", CTX)
    assert r.kind == "control" and r.command == "stop_listening"
    assert len(o.registry.audit.memory) == 1                         # only the tool call is audited


async def test_step_limit_refuses_before_anything_runs():
    o = orch()
    r = await o.run_plan([Step("get_time")] * 4, CTX)
    assert r.kind == "refused" and r.code == "too_many_steps" and o.registry.audit.memory == []
    r = await o.run_plan([Step("get_time"), Step("get_date"), Step("jarvis_status")], CTX)
    assert r.kind == "tool" and len(r.results) == 3


async def test_a_failed_step_ends_the_plan():
    o = orch()
    r = await o.run_plan([Step("get_time"), Step("nope_tool"), Step("get_date")], CTX)
    assert r.kind == "refused" and [x.code for x in r.results] == ["ok", "unknown_tool"]


def confirm_registry():
    reg = make_registry()
    reg.register(tool("read_doc", tier=2, reads=True))
    reg.register(tool("search_folder", tier=2))
    reg.register(tool("make_note", tier=3))
    reg.register(tool("trash_file", tier=4))
    return reg


async def test_tier3_needs_voice_or_ui():
    now = [0.0]
    o = orch(confirm_registry(), clock=lambda: now[0])
    r = await o.run_plan([Step("make_note")], CTX)
    assert r.kind == "confirm" and r.pending.needs == "voice_or_ui" and r.speech.startswith("Should I ")
    assert o.registry.audit.memory == []                              # nothing ran yet
    done = await o.confirm(r.pending, CTX, voice_yes=True)
    assert done.kind == "tool" and o.registry.audit.memory[-1]["confirmed_by"] == "voice"
    again = await o.confirm(r.pending, CTX, voice_yes=True)          # one-shot
    assert again.code == "already_answered"


async def test_tier4_needs_voice_and_ui_every_time():
    o = orch(confirm_registry(), clock=lambda: 0.0)
    for answer in ({"voice_yes": True}, {"ui_yes": True}, {}):
        r = await o.run_plan([Step("trash_file")], CTX)
        assert r.pending.needs == "voice_and_ui"
        res = await o.confirm(r.pending, CTX, **answer)
        assert res.kind == "refused" and res.code == "not_confirmed"
    r = await o.run_plan([Step("trash_file")], CTX)
    res = await o.confirm(r.pending, CTX, voice_yes=True, ui_yes=True)
    assert res.kind == "tool" and o.registry.audit.memory[-1]["confirmed_by"] == "voice+ui"


async def test_confirmation_expires_as_no():
    now = [0.0]
    o = orch(confirm_registry(), clock=lambda: now[0])
    r = await o.run_plan([Step("make_note")], CTX)
    now[0] = 10.5
    res = await o.confirm(r.pending, CTX, voice_yes=True, ui_yes=True)
    assert res.code == "confirmation_timeout" and o.registry.audit.memory[-1]["result_code"] == "confirmation_timeout"


async def test_taint_after_reading_a_document():
    o = orch(confirm_registry(), clock=lambda: 0.0)
    r = await o.run_plan([Step("read_doc"), Step("make_note")], CTX)
    assert r.kind == "refused" and r.code == "tainted_plan"
    assert [e["result_code"] for e in o.registry.audit.memory] == ["ok", "tainted_plan"]
    r = await o.run_plan([Step("read_doc"), Step("search_folder")], CTX)
    assert r.kind == "confirm" and r.pending.step.tool == "search_folder"       # Tier 2 now needs a yes
    res = await o.confirm(r.pending, CTX, ui_yes=True)
    assert res.kind == "tool"
    r = await o.run_plan([Step("search_folder"), Step("get_time")], CTX)         # no read: no taint
    assert r.kind == "tool"


async def test_taint_carries_through_a_confirmation():
    o = orch(confirm_registry(), clock=lambda: 0.0)
    r = await o.run_plan([Step("read_doc"), Step("search_folder"), Step("make_note")], CTX)
    res = await o.confirm(r.pending, CTX, voice_yes=True)
    assert res.code == "tainted_plan"


# ------------------------------------------------------------------ LLM routing (flag, off by default)
class FakeLLM:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def __call__(self, messages, schema):
        self.calls.append((messages, schema))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


async def test_llm_routing_is_off_by_default():
    llm = FakeLLM('{"intent":"tool","tool":"get_date"}')
    o = orch(llm=LLMRouter(llm, make_registry()))
    assert (await o.handle("could you check something for me", CTX)).kind == "chat" and llm.calls == []
    assert build_agent(Settings()).llm_enabled is False


@pytest.mark.parametrize("reply,kind", [
    ('{"intent":"tool","tool":"get_date","args":{}}', "tool"), ('{"intent":"chat"}', "chat"), ("not json", "chat"),
    ('{"intent":"tool","tool":"run_shell","args":{}}', "chat"), ('{"intent":"tool","tool":"get_date","args":[]}', "chat"),
    ('["tool"]', "chat"), (httpx.ConnectError("down"), "chat"), (RuntimeError("x"), "chat"),
])
async def test_llm_routing_when_enabled(reply, kind):
    reg = make_registry()
    llm = FakeLLM(reply)
    o = orch(reg, llm=LLMRouter(llm, reg), llm_enabled=True)
    r = await o.handle("could you check something for me", CTX)
    assert r.kind == kind
    assert llm.calls and "check something" in llm.calls[0][0][1]["content"]
    schema = llm.calls[0][1]
    assert schema["properties"]["tool"]["enum"] == reg.enabled


async def test_llm_cannot_pass_bad_arguments():
    reg = make_registry()
    llm = FakeLLM('{"intent":"tool","tool":"get_time","args":{"tz":"x"}}')
    o = orch(reg, llm=LLMRouter(llm, reg), llm_enabled=True)
    r = await o.handle("hmm", CTX)
    assert r.kind == "refused" and r.code == "invalid_arguments"


async def test_llm_only_sees_enabled_tools_and_never_controls():
    reg = make_registry(enabled=["get_time"])
    llm = FakeLLM('{"intent":"tool","tool":"jarvis_status"}')
    o = orch(reg, llm=LLMRouter(llm, reg), llm_enabled=True)
    assert (await o.handle("anything", CTX)).kind == "chat"
    assert llm.calls[0][1]["properties"]["tool"]["enum"] == ["get_time"]
    assert (await o.handle("stop", CTX)).kind == "control" and len(llm.calls) == 1   # rules first


async def test_ollama_complete_payload():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"content": '{"intent":"chat"}'}})

    complete = ollama_complete(Settings(), transport=httpx.MockTransport(handler))
    out = await complete([{"role": "user", "content": "hi"}], {"type": "object"})
    b = seen["body"]
    assert out == '{"intent":"chat"}'
    assert b["stream"] is False and b["think"] is False and b["format"] == {"type": "object"}
    assert b["model"] == "qwen3:4b" and b["options"]["temperature"] == 0


def test_llm_client_ignores_proxies():
    import inspect
    from backend.agent import llm_router
    assert "trust_env=False" in inspect.getsource(llm_router.ollama_complete)


# ------------------------------------------------------------------ config
def test_agent_settings():
    s = load_settings({"JARVIS_AGENT_LLM_ROUTING": "true", "JARVIS_AGENT_CONFIG_FILE": "/tmp/agent.json"})
    assert s.agent_llm_routing and s.agent_config_file == "/tmp/agent.json"
    assert load_settings({}).agent_llm_routing is False
    for bad in ("agent.json", "/tmp/../x.json", "/tmp/agent.txt"):
        with pytest.raises(ConfigError):
            load_settings({"JARVIS_AGENT_CONFIG_FILE": bad})


def test_agent_config_defaults_and_rules(tmp_path):
    c = load_agent_config(None)
    assert c.enabled_tools is None and c.approved_roots == () and c.apps == DEFAULT_APPS
    p = tmp_path / "agent.json"
    p.write_text(json.dumps({"enabled_tools": ["get_time"], "approved_roots": [], "apps": ["Notes"]}))
    os.chmod(p, 0o600)
    c = load_agent_config(str(p))
    assert c.enabled_tools == ("get_time",) and c.apps == ("Notes",)
    os.chmod(p, 0o644)
    with pytest.raises(AgentConfigError):
        load_agent_config(str(p))
    os.chmod(p, 0o600)
    link = tmp_path / "link.json"
    link.symlink_to(p)
    with pytest.raises(AgentConfigError):
        load_agent_config(str(link))
    p.write_text(json.dumps({"enabled_tools": ["get_time"], "run_anything": True}))
    with pytest.raises(AgentConfigError):
        load_agent_config(str(p))
    p.write_text("{not json")
    with pytest.raises(AgentConfigError):
        load_agent_config(str(p))


def test_build_agent_uses_the_config_and_audit_folder(tmp_path):
    p = tmp_path / "agent.json"
    p.write_text(json.dumps({"enabled_tools": ["get_date"]}))
    os.chmod(p, 0o600)
    db = os.path.join(os.path.realpath(tmp_path), "data", "jarvis.db")
    os.makedirs(os.path.dirname(db), mode=0o700)
    agent = build_agent(Settings(db_path=db, agent_config_file=str(p)))
    assert agent.registry.enabled == ["get_date"]
    assert agent.registry.audit.directory == os.path.join(os.path.dirname(db), "audit")


async def test_routing_logs_hold_no_text(jarvis_logs):
    o = orch()
    await o.handle("PELICAN what time is it", CTX)
    await o.handle("What time is it?", CTX)
    assert "PELICAN" not in jarvis_logs.text and "routed kind=tool" in jarvis_logs.text
