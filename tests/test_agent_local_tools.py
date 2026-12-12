"""Run 8 W1: the three Tier 0 local tools (get_datetime, calculate, convert_units).

Through the registry only (schema, timeout, capped speech, audit digest), routed rules-first, no network, no files,
no side effects. ``calculate`` never uses eval/exec: a strict ``ast`` whitelist with bounds.
"""
from __future__ import annotations

import ast
import inspect
import json
import random
import re
import time

import pytest

from backend.agent import tools_local
from backend.agent.audit import FILE_NAME, MEMORY_MAX, AuditLog
from backend.agent.orchestrator import Orchestrator
from backend.agent.registry import Registry, ToolContext
from backend.agent.router import RuleRouter
from backend.agent.tools_basic import register_basic
from backend.agent.tools_local import (CalcError, convert, evaluate, register_local, speak_number)

pytestmark = pytest.mark.anyio
FIXED = time.mktime((2026, 12, 11, 21, 5, 0, 0, 0, -1))         # a Friday, local time


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make(tmp_path, enabled=None):
    audit = AuditLog(str(tmp_path / "audit"))
    reg = Registry(audit, enabled=enabled)
    register_basic(reg)
    register_local(reg)
    return reg, audit


def ctx():
    return ToolContext("req-w1", clock=lambda: FIXED)


def audit_lines(tmp_path):
    lines = []
    for f in sorted((tmp_path / "audit").glob("*")):
        lines += [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
    return lines


# ------------------------------------------------------------------ registration and schemas
def test_registered_as_tier_0_without_side_effects(tmp_path):
    reg, _ = make(tmp_path)
    for name in ("get_datetime", "calculate", "convert_units"):
        spec = reg.get(name)
        assert spec.risk_tier == 0 and spec.confirmation == "none" and spec.required_permission == "none"
        assert spec.side_effects.startswith("none") and spec.timeout_s <= 2.0 and not spec.announce


def test_the_module_has_no_io_and_no_eval():
    src = inspect.getsource(tools_local)
    tree = ast.parse(src)
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert imported <= {"__future__", "ast", "math", "time", "typing", "backend"}
    calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert not calls & {"eval", "exec", "compile", "open", "__import__", "getattr", "setattr", "input"}
    body = [n for n in tree.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    code = ast.unparse(ast.Module(body=body, type_ignores=[]))          # the code without the module docstring
    for word in ("subprocess", "socket", "httpx", "urllib", "os.system", "shell=True", "pickle", "open(", "eval(",
                 "exec(", "compile(", "__import__"):
        assert word not in code, word


@pytest.mark.parametrize("name,args", [
    ("calculate", {}), ("calculate", {"expression": 5}), ("calculate", {"expression": ""}),
    ("calculate", {"expression": "1+1", "x": 1}), ("calculate", {"expression": "__import__('os')"}),
    ("calculate", {"expression": "1" * 121}), ("calculate", {"expression": "١٢+1"}), ("calculate", {"expression": "1e999"}),
    ("calculate", {"expression": "nan"}), ("calculate", {"expression": "inf*1"}), ("calculate", {"expression": "a"}),
    ("convert_units", {"value": "5", "from_unit": "mile"}), ("convert_units", {"value": 5, "from_unit": "mile",
                                                                               "to_unit": "kilometre"}),
    ("convert_units", {"value": "5", "from_unit": "parsec", "to_unit": "metre"}),
    ("convert_units", {"value": "1e9", "from_unit": "mile", "to_unit": "metre"}),
    ("convert_units", {"value": "nan", "from_unit": "mile", "to_unit": "metre"}),
    ("convert_units", {"value": "٥", "from_unit": "mile", "to_unit": "metre"}),
    ("get_datetime", {"tz": "UTC"}), ("get_datetime", None),
])
async def test_schema_rejections_are_refused_and_audited(tmp_path, name, args):
    reg, _ = make(tmp_path)
    r = await reg.run(name, args, ctx())
    assert r.code == "invalid_arguments" and r.speech == "I couldn't use that request safely."
    rec = audit_lines(tmp_path)[-1]
    assert rec["tool"] == name and rec["result_code"] == "invalid_arguments"


# ------------------------------------------------------------------ get_datetime
async def test_get_datetime_speaks_date_time_and_zone(tmp_path):
    reg, _ = make(tmp_path)
    r = await reg.run("get_datetime", {}, ctx())
    t = time.localtime(FIXED)
    assert r.code == "ok" and r.speech.startswith("It's 9:05 PM on Friday, 11 December 2026, ")
    assert (t.tm_zone or "local time") in r.speech and "UTC " in r.speech
    assert r.data["utc_offset_minutes"] == t.tm_gmtoff // 60


@pytest.mark.parametrize("secs,words", [(19800, "UTC plus 5:30"), (0, "UTC plus 0"), (-18000, "UTC minus 5"),
                                        (-12600, "UTC minus 3:30"), (45900, "UTC plus 12:45")])
def test_offset_words(secs, words):
    assert tools_local._offset_words(secs) == words


# ------------------------------------------------------------------ calculate
@pytest.mark.parametrize("expr,value", [
    ("12 * 15", 180), ("1+2*3", 7), ("(1+2)*3", 9), ("-4 + 10", 6), ("--4", 4), ("+3", 3), ("7 / 2", 3.5),
    ("7 // 2", 3), ("7 % 3", 1), ("2 ** 10", 1024), ("2 ** -1", 0.5), ("0.1 + 0.2", 0.1 + 0.2), ("144 / 12", 12),
    ("10 ** 15", 10 ** 15), ("((((1))))", 1), ("-2 ** 2", -4), ("1.5 * 4", 6.0), ("100 - 0.25", 99.75),
])
def test_evaluate_normal_cases(expr, value):
    assert evaluate(expr) == value


@pytest.mark.parametrize("expr,reason", [
    ("__import__('os')", "not_arithmetic"), ("9**9**9", "too_large"), ("10 ** 16", "too_large"),
    ("2 ** 65", "too_large"), ("1" * 121, "not_arithmetic"), ("١٢+1", "not_arithmetic"), ("1e999", "not_arithmetic"),
    ("nan", "not_arithmetic"), ("inf", "not_arithmetic"), ("1/0", "division_by_zero"), ("5 % 0", "division_by_zero"),
    ("5 // 0", "division_by_zero"), ("0 ** -1", "division_by_zero"), ("(" * 13 + "1" + ")" * 13, "not_arithmetic"),
    ("(1", "not_arithmetic"), ("1)", "not_arithmetic"), ("1 +", "not_arithmetic"), ("", "not_arithmetic"),
    ("'a'", "not_arithmetic"), ("x", "not_arithmetic"), ("1 if 1 else 2", "not_arithmetic"), ("[1]", "not_arithmetic"),
    ("(-8) ** 0.5", "not_arithmetic"), ("1 < 2", "not_arithmetic"), ("1 << 2", "not_arithmetic"),
    ("1 & 2", "not_arithmetic"), ("~1", "not_arithmetic"), ("0.0000000001 * 1", "too_small"),
    ("999999999999 * 999999999999", "too_large"), ("+".join(["1"] * 40), "not_arithmetic"), ("1_000", "not_arithmetic"),
    ("0x10", "not_arithmetic"), ("1j", "not_arithmetic"), ("().__class__", "not_arithmetic"), (None, "not_arithmetic"),
])
def test_evaluate_refusals(expr, reason):
    with pytest.raises(CalcError) as e:
        evaluate(expr)
    assert e.value.reason == reason


def test_evaluate_never_calls_eval(monkeypatch):
    """eval/exec are never called; compile only as ast.parse uses it (PyCF_ONLY_AST: a syntax tree, no code)."""
    import builtins
    real_compile = builtins.compile
    seen = []

    def only_ast(source, filename, mode, flags=0, *a, **k):
        seen.append(flags)
        assert flags & ast.PyCF_ONLY_AST, "compile() was asked for code, not a syntax tree"
        return real_compile(source, filename, mode, flags, *a, **k)

    for name in ("eval", "exec"):
        monkeypatch.setattr(builtins, name, lambda *a, **k: pytest.fail(f"{name} was called"))
    monkeypatch.setattr(builtins, "compile", only_ast)
    assert evaluate("12 * 15") == 180 and seen


@pytest.mark.parametrize("value,spoken", [(180, "180"), (1000000, "1,000,000"), (3.5, "3.5"), (0.1 + 0.2, "0.3"),
                                          (6.0, "6"), (-4, "-4"), (1 / 3, "0.333333"), (-0.0000001, "0")])
def test_speak_number(value, spoken):
    assert speak_number(value) == spoken


async def test_calculate_through_the_registry(tmp_path):
    reg, _ = make(tmp_path)
    r = await reg.run("calculate", {"expression": "12 * 15"}, ctx())
    assert (r.code, r.speech) == ("ok", "12 times 15 is 180.")
    r = await reg.run("calculate", {"expression": "9**9**9"}, ctx())
    assert r.code == "too_large" and "too large" in r.speech
    r = await reg.run("calculate", {"expression": "1/0"}, ctx())
    assert (r.code, r.speech) == ("division_by_zero", "I can't divide by zero.")


@pytest.mark.parametrize("expr,speech", [
    ("12 * 15", "12 times 15 is 180."), ("17+25", "17 plus 25 is 42."), ("1000 - 1", "1,000 minus 1 is 999."),
    ("144 / 12", "144 divided by 12 is 12."), ("7 % 3", "7 modulo 3 is 1."), ("7 // 2", "7 floor divided by 2 is 3."),
    ("2 ** 10", "2 to the power of 10 is 1,024."), ("3 **2", "3 squared is 9."), ("3**3", "3 cubed is 27."),
    ("2 ** 3 ** 2", "2 to the power of 3 squared is 512."), ("2 ** 2 ** 3", "2 to the power of 2 cubed is 256."),
    ("-4 + 10", "minus 4 plus 10 is 6."), ("7 - -3", "7 minus minus 3 is 10."), ("+3 * 2", "3 times 2 is 6."),
    ("(2 + 3) * 4", "open bracket 2 plus 3 close bracket times 4 is 20."), ("(5) - 3", "open bracket 5 close bracket minus 3 is 2."),
    ("2 * -(3)", "2 times minus open bracket 3 close bracket is -6."),
    ("1.50 * .5", "1.5 times 0.5 is 0.75."), ("0.0000125 * 8", "0.0000125 times 8 is 0.0001."), ("5. + 1", "5 plus 1 is 6."),
    ("1234567 + 0", "1,234,567 plus 0 is 1,234,567."), ("1 / 3", "1 divided by 3 is 0.333333."),
    ("5", "That's 5."), ("-5", "That's -5."), ("(5)", "That's 5."),                 # nothing to repeat
])
async def test_the_answer_repeats_the_question(tmp_path, expr, speech):
    """Run 9: a misheard number is noticed, because the sum is said back with the answer."""
    reg, _ = make(tmp_path)
    r = await reg.run("calculate", {"expression": expr}, ctx())
    assert (r.code, r.speech) == ("ok", speech)


def test_a_question_too_long_to_repeat_is_answered_alone():
    ones = lambda n: "+".join(["1"] * n)                                                             # noqa: E731
    n = 1
    while len(" plus ".join(["1"] * (n + 1))) <= tools_local.MAX_ECHO_CHARS:
        n += 1
    assert tools_local.speak_calculation(ones(n), n) == " plus ".join(["1"] * n) + f" is {n}."
    assert tools_local.speak_calculation(ones(n + 1), n + 1) == f"That's {n + 1}."


async def test_the_spoken_sum_is_bounded_and_holds_only_numbers_and_fixed_words(tmp_path):
    reg, _ = make(tmp_path)
    r = random.Random(95)
    allowed = {"that's", "plus", "minus", "times", "divided", "by", "floor", "modulo", "to", "the", "power", "of", "squared",
               "cubed", "open", "close", "bracket", "is"}
    numbers = ["1", "2", "3", "37", "4.5", "1000", ".5", "0.001"]
    answered = 0
    for _ in range(3000):
        expr = r.choice(["", "-", "("]) + r.choice(numbers)
        for _ in range(r.randint(0, 12)):
            expr += r.choice([" ", ""]) + r.choice(["+", "-", "*", "/", "//", "%", "**", ") + (", "*-", "- ("]) + r.choice(numbers)
        expr += ")" * max(0, expr.count("(") - expr.count(")"))
        res = await reg.run("calculate", {"expression": expr}, ctx())
        if res.code != "ok":
            continue
        answered += 1
        assert len(res.speech) <= tools_local.MAX_ECHO_CHARS + 30, expr
        for w in res.speech.rstrip(".").split():
            assert w.lower() in allowed or re.fullmatch(r"-?[0-9][0-9,]*(\.[0-9]+)?", w), (expr, w)
        assert res.speech.endswith(f"{speak_number(evaluate(expr))}."), expr
    assert answered > 1000


@pytest.mark.parametrize("heard,speech", [
    ("What is seventeen times twenty-three?", "17 times 23 is 391."), ("what is 3 squared", "3 squared is 9."),
    ("how much is 1,000 minus 1", "1,000 minus 1 is 999."), ("Convert five kilometers to miles.", "5 kilometres is about 3.11 miles."),
    ("how many feet are in one mile", "1 mile is 5,280 feet."), ("convert minus forty celsius to fahrenheit",
                                                              "-40 degrees Celsius is -40 degrees Fahrenheit."),
])
async def test_what_was_heard_is_said_back(tmp_path, heard, speech):
    reg, _ = make(tmp_path)
    r = await Orchestrator(reg).handle(heard, ctx())
    assert (r.kind, r.speech) == ("tool", speech)


async def test_audit_holds_a_digest_never_the_expression(tmp_path):
    reg, _ = make(tmp_path)
    await reg.run("calculate", {"expression": "31337 * 4242"}, ctx())
    await reg.run("convert_units", {"value": "27182", "from_unit": "mile", "to_unit": "kilometre"}, ctx())
    raw = "".join(f.read_text() for f in (tmp_path / "audit").glob("*"))
    assert "31337" not in raw and "4242" not in raw and "27182" not in raw and "times" not in raw
    assert [r["tool"] for r in audit_lines(tmp_path)] == ["calculate", "convert_units"]


# ------------------------------------------------------------------ convert_units
@pytest.mark.parametrize("value,a,b,expected", [
    (5, "mile", "kilometre", 8.04672), (1, "kilometre", "metre", 1000), (12, "inch", "foot", 1), (1, "foot", "inch", 12),
    (100, "celsius", "fahrenheit", 212), (32, "fahrenheit", "celsius", 0), (0, "kelvin", "celsius", -273.15),
    (-40, "celsius", "fahrenheit", -40), (1, "kilogram", "pound", 2.20462262), (14, "pound", "stone", 1),
    (1, "us_gallon", "litre", 3.785411784), (1, "imperial_gallon", "litre", 4.54609), (100, "kilometre_per_hour",
                                                                                    "mile_per_hour", 62.1371192),
    (1, "knot", "kilometre_per_hour", 1.852), (1000, "millilitre", "litre", 1), (1, "tonne", "kilogram", 1000),
])
def test_convert_table(value, a, b, expected):
    assert convert(value, a, b) == pytest.approx(expected, rel=1e-6, abs=1e-9)


@pytest.mark.parametrize("value,a,b,reason", [(5, "mile", "kilogram", "incompatible_units"),
                                              (1, "celsius", "metre", "incompatible_units"),
                                              (-300, "celsius", "kelvin", "below_absolute_zero"),
                                              (-1, "kelvin", "celsius", "below_absolute_zero"),
                                              (-500, "fahrenheit", "celsius", "below_absolute_zero"),
                                              (1e13, "mile", "metre", "too_large")])
def test_convert_refusals(value, a, b, reason):
    with pytest.raises(CalcError) as e:
        convert(value, a, b)
    assert e.value.reason == reason


@pytest.mark.parametrize("args,speech", [
    ({"value": "5", "from_unit": "mile", "to_unit": "kilometre"}, "5 miles is about 8.05 kilometres."),
    ({"value": "1", "from_unit": "kilometre", "to_unit": "metre"}, "1 kilometre is 1,000 metres."),
    ({"value": "100", "from_unit": "celsius", "to_unit": "fahrenheit"}, "100 degrees Celsius is 212 degrees Fahrenheit."),
    ({"value": "2.5", "from_unit": "kilogram", "to_unit": "pound"}, "2.5 kilograms is about 5.51 pounds."),
    ({"value": "12", "from_unit": "inch", "to_unit": "foot"}, "12 inches is 1 foot."),
    ({"value": "5", "from_unit": "mile", "to_unit": "kilogram"}, "I can't convert miles to kilograms."),
])
async def test_convert_units_speech(tmp_path, args, speech):
    reg, _ = make(tmp_path)
    r = await reg.run("convert_units", args, ctx())
    assert r.speech == speech


@pytest.mark.parametrize("value", ["5", "1", "-40", "0.5", "999999999999.999999", "123456"])
async def test_a_conversion_repeats_the_number_and_the_unit(tmp_path, value):
    """Every unit: the sentence starts with the number and the unit that were heard, and stays short."""
    reg, _ = make(tmp_path)
    for unit, (category, _f) in tools_local.UNITS.items():
        other = next(u for u, (c, _x) in tools_local.UNITS.items() if c == category and u != unit)
        r = await reg.run("convert_units", {"value": value, "from_unit": unit, "to_unit": other}, ctx())
        if r.code == "below_absolute_zero":
            continue
        one = value == "1"
        assert r.code == "ok" and len(r.speech) <= 120
        assert r.speech.startswith(f"{speak_number(float(value))} {tools_local.SPOKEN_UNIT[unit][0 if one else 1]} is "), r.speech


# ------------------------------------------------------------------ routing (rules first)
R = RuleRouter()


@pytest.mark.parametrize("text,expr", [
    ("what is 12 times 15", "12 * 15"), ("What's 12 x 15?", "12 * 15"), ("Hey JARVIS, what is 144 divided by 12?",
                                                                         "144 / 12"),
    ("calculate 2 to the power of 10", "2 ** 10"), ("what is 3 squared", "3 **2"), ("how much is 1,000 minus 1", "1000 - 1"),
    ("compute (2 + 3) * 4", "(2 + 3) * 4"), ("work out 17 plus 25 please", "17 + 25"), ("what is 7 mod 3", "7 % 3"),
    ("what is 2^8", "2 ** 8"), ("what is 10 over 4", "10 / 4"), ("what is 5 multiplied by 6", "5 * 6"),
])
def test_router_calculate_phrases(text, expr):
    i = R.route(text)
    assert (i.kind, i.name) == ("tool", "calculate")
    assert i.args["expression"].replace(" ", "") == expr.replace(" ", "")


@pytest.mark.parametrize("text,args", [
    ("convert 5 miles to kilometres", ("5", "mile", "kilometre")),
    ("Convert 5 miles to km, please.", ("5", "mile", "kilometre")),
    ("what is 100 degrees fahrenheit in celsius", ("100", "fahrenheit", "celsius")),
    ("how many feet are in 3 metres", ("3", "metre", "foot")),
    ("how many kilograms is in 10 pounds", ("10", "pound", "kilogram")),
    ("2.5 kg in pounds", ("2.5", "kilogram", "pound")), ("change 60 mph to km/h", ("60", "mile_per_hour", "kilometre_per_hour")),
    ("convert -40 celsius to fahrenheit", ("-40", "celsius", "fahrenheit")), ("what's 2 cups in ml", ("2", "cup", "millilitre")),
    ("convert 1,500 metres to miles", ("1500", "metre", "mile")),
])
def test_router_convert_phrases(text, args):
    i = R.route(text)
    assert (i.kind, i.name) == ("tool", "convert_units")
    assert (i.args["value"], i.args["from_unit"], i.args["to_unit"]) == args


@pytest.mark.parametrize("text", ["what's the date and time", "What is the time and date?", "date and time",
                                  "what time zone am I in", "what's my time zone", "which timezone is this",
                                  "Hey JARVIS, tell me the date and time"])
def test_router_datetime_phrases(text):
    assert (R.route(text).kind, R.route(text).name) == ("tool", "get_datetime")


@pytest.mark.parametrize("text,tool", [("what time is it", "get_time"), ("what's the date", "get_date"),
                                       ("what is today", "get_date")])
def test_existing_time_and_date_rules_are_unchanged(text, tool):
    assert R.route(text).name == tool


@pytest.mark.parametrize("text", [
    "what is 1984", "what is the meaning of life", "what is 5", "tell me about the year 2000",
    "what is __import__('os').system('ls')", "calculate my taxes", "convert this file to pdf",
    "what is 5 miles", "how many miles to the moon", "I ran 5 miles today", "what is 12 times my age",
    "convert 5 parsecs to metres", "what's 3 in the morning", "remember that 2 plus 2 is 4",
])
def test_router_leaves_other_text_to_chat_or_control(text):
    i = R.route(text)
    assert i.name not in ("calculate", "convert_units", "get_datetime"), (text, i)


async def test_routed_calculation_end_to_end_through_the_orchestrator(tmp_path):
    reg, _ = make(tmp_path)
    o = Orchestrator(reg)
    r = await o.handle("what is 12 times 15", ctx())
    assert (r.kind, r.speech) == ("tool", "12 times 15 is 180.")
    r = await o.handle("convert 5 miles to kilometres", ctx())
    assert (r.kind, r.speech) == ("tool", "5 miles is about 8.05 kilometres.")
    r = await o.handle("what is 9 to the power of 9 to the power of 9", ctx())
    assert r.kind == "refused" and r.code == "too_large"


async def test_disabled_by_config_is_refused(tmp_path):
    reg, _ = make(tmp_path, enabled=["get_time"])
    r = await reg.run("calculate", {"expression": "1+1"}, ctx())
    assert r.code == "tool_not_enabled"


async def test_taint_rule_unchanged_tier_0_after_a_document_read(tmp_path):
    """Tier 0 tools need no confirmation even after a document read (taint applies to Tier >= 2 only)."""
    reg, _ = make(tmp_path)
    o = Orchestrator(reg)
    from backend.agent.orchestrator import Step
    r = await o.run_plan([Step("calculate", {"expression": "2+2"})], ctx(), tainted=True)
    assert (r.kind, r.speech) == ("tool", "2 plus 2 is 4.")


@pytest.mark.parametrize("src", ["x", "1 << 2", "1 >> 2", "1 | 2", "1 & 2", "1 ^ 2", "~1", "not 1", "f(1)", "a.b",
                                 "'s'", "b'x'", "True", "None", "1j", "[1]", "(1, 2)", "{1: 2}", "1 if 1 else 2",
                                 "1 < 2", "1 @ 2", "lambda: 1", "(x := 1)"])
def test_the_walker_itself_refuses_everything_but_arithmetic(src):
    """Defence in depth: the AST walker refuses non-arithmetic even if the character filter were bypassed."""
    with pytest.raises(CalcError) as e:
        tools_local._walk(ast.parse(src, mode="eval").body)
    assert e.value.reason == "not_arithmetic"


@pytest.mark.parametrize("expr", ["1 ** 65", "(-1) ** 100", "0 ** 1000", "1 ** 999999999"])
def test_exponent_bound_applies_to_every_base(expr):
    with pytest.raises(CalcError) as e:
        evaluate(expr)
    assert e.value.reason == "too_large"


def test_audit_memory_is_bounded_and_the_file_keeps_every_line(tmp_path):
    audit = AuditLog(str(tmp_path / "audit"))
    for i in range(MEMORY_MAX + 5):
        audit.record(request_id=f"r{i}", tool="get_time", tier=0, args={}, result_code="ok", duration_ms=1)
    assert len(audit.memory) == MEMORY_MAX and audit.memory[-1]["request_id"] == f"r{MEMORY_MAX + 4}"
    assert len((tmp_path / "audit" / FILE_NAME).read_text().splitlines()) == MEMORY_MAX + 5
