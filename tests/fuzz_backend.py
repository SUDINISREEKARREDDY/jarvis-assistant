"""Seeded random cases for the backend side (Run 8, W3). Standard library only; not collected as tests.

``test_fuzz_backend.py`` runs short versions; ``soak/`` the long ones. A failure names the case's own seed."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import time
from typing import Any, Dict, List

from backend.agent import schema as js
from backend.agent.audit import AuditLog
from backend.agent.config import AgentConfig
from backend.agent.factory import build_agent
from backend.agent.registry import ToolRefused
from backend.agent.router import CONTROL, TOOL_RULES, UNIT_WORDS, RuleRouter, control_normalise
from backend.agent.tools_local import CalcError, evaluate, speak_number
from backend.config import Settings
from backend.ollama_service import _ThinkFilter, strip_reasoning

# ------------------------------------------------------------------ _ThinkFilter (E6 + E7)
SECRET = "§"                                          # marks text inside a closed reasoning block
PIECES = ["a", "b.", " ", "  ", "\n", "Hi", "İ", "ß", "\U0001f600", "<", "</", "<t", "</t", "<th", "think", "think>", ">",
          "<b>", "</b>", "< think>", "<thin", "</thinking>", " ", "1 < 2"]
OPENS, CLOSES = ["<think>", "<THINK>", "<Think>"], ["</think>", "</THINK>", "</Think>"]


def _text(r: random.Random, n: int = 6) -> str:
    s = "".join(r.choice(PIECES) for _ in range(r.randint(0, n)))
    return re.sub(r"</?think>", "", s, flags=re.I)          # plain text: tags are added only by the grammar


def _split(r: random.Random, s: str) -> List[str]:
    out, i = [], 0
    while i < len(s):
        n = r.choice([1, 1, 2, 3, 5, 9, 40])
        out.append(s[i:i + n])
        i += n
    return out


def live_view(chunks: List[str], passthrough: bool):
    f = _ThinkFilter(passthrough=passthrough)
    fed = [f.feed(c) for c in chunks]
    return "".join(fed), "".join(f.flush_chunks())


def late_stray_close(text: str, listed: bool) -> bool:
    """A ``</think>`` without its opening tag AFTER answer text: the one shape where the live view may differ (the text
    was already shown) and the final reply decides; documented in ``_ThinkFilter``."""
    if not listed:
        first = re.search(r"</think>", text, re.I)
        text = text[first.end():] if first else ""
    inside, shown = False, False
    for tok in re.split(r"(</?think>)", text, flags=re.I):
        low = tok.lower()
        if inside:
            inside = low != "</think>"
        elif low == "<think>":
            inside = True
        elif low == "</think>":
            if shown:
                return True
        else:
            shown = shown or bool(tok.strip())
    return False


def fuzz_think_filter(seed: int, cases: int) -> Dict[str, int]:
    """The joined live text does not depend on the chunk boundaries; it equals ``strip_reasoning`` for every reply shape
    the filter promises that for; text inside a closed reasoning block never appears; an unlisted model shows nothing
    before the first ``</think>``."""
    seen = {"listed": 0, "unlisted": 0, "equal_to_final": 0, "wild": 0, "late_stray": 0}
    for i in range(cases):
        case = f"{seed}:{i}"
        r = random.Random(case)

        def block() -> str:
            inner = re.sub(r"</think>", "", _text(r), flags=re.I)
            return r.choice(OPENS) + SECRET + inner + SECRET + r.choice(CLOSES)
        listed = r.random() < 0.6
        wild = r.random() < 0.35
        if wild:                                            # anything, tags anywhere
            text = "".join(r.choice([_text(r, 3), r.choice(OPENS), r.choice(CLOSES), block()]) for _ in range(r.randint(0, 7)))
        else:                                               # [reasoning </think>] answer with complete blocks
            head = "" if listed else r.choice(["", SECRET + _text(r) + r.choice(CLOSES), block()])
            body = "".join(r.choice([_text(r), block()]) for _ in range(r.randint(0, 5)))
            if not listed and head == "":
                body = _text(r)                             # no tag at all: released at the end (block in mid-text: below)
            text = head + body
            # pieces that form a NEW tag when joined, or after a block is cut out, are not a promised shape
            rest = re.sub(r"<think>.*?</think>", "", body, flags=re.I | re.S)
            wild = bool(re.search(r"</?think>", rest, re.I)) or len(re.findall(r"</?think>", body, re.I)) != 2 * body.count(SECRET) // 2
        final = strip_reasoning(text)
        one, one_tail = live_view(list(text), listed)
        many, many_tail = live_view(_split(r, text), listed)
        whole, whole_tail = live_view([text] if text else [], listed)
        if late_stray_close(text, listed):
            assert wild, case
            seen["late_stray"] += 1
        else:
            assert one + one_tail == many + many_tail == whole + whole_tail, (case, text, one + one_tail, many + many_tail)
        if not wild:
            assert one + one_tail == final, (case, text, one + one_tail, final)
            assert SECRET not in one + one_tail, (case, text)
            seen["equal_to_final"] += 1
        else:
            seen["wild"] += 1
        if not listed:
            first = re.search(r"</think>", text, re.I)
            upto = text[:first.end() - 1] if first else text
            assert live_view(_split(r, upto), False)[0] == "", (case, text)
        seen["listed" if listed else "unlisted"] += 1
    return seen


# ------------------------------------------------------------------ router and registry
APPS = ["safari", "notes", "terminal", "vs code", "finder", "my calendar"]
FILLERS = ["what time is it", "what's the date", "what is", "convert", "open", "search my files folder for", "read notes.txt from",
           "calculate", "tell me", "please", "hey jarvis", "status", "help", "to", "in", "how many", "are in", "folder", "times",
           "plus", "squared", "divided by", "the", "my", "remember that", "stop", "goodbye", "(", ")", "**", "9**9**9", "1e999",
           "nan", "inf", "__import__('os')", "../../etc/passwd", "/etc/passwd", "~/.ssh", "٣", "½", "\x00", "‮", ",", "-", "."]


def utterance(r: random.Random) -> str:
    k = r.random()
    if k < 0.2:
        return " ".join(str(r.choice([r.randint(0, 10 ** r.randint(1, 14)), round(r.random() * 100, 3)])) + " " +
                        r.choice(["+", "-", "*", "/", "**", "%", "times", "plus", "over", "x", "^"]) for _ in range(r.randint(1, 8))
                        ) .join([r.choice(["what is ", "calculate ", ""]), str(r.randint(0, 99))])
    if k < 0.4:
        a, b = r.choice(list(UNIT_WORDS)), r.choice(list(UNIT_WORDS))
        return r.choice([f"convert {r.randint(-50, 10**6)} {a} to {b}", f"how many {a} are in {r.random() * 10:.2f} {b}",
                         f"what is {r.randint(0, 9)},{r.randint(0, 999):03d} {a} in {b}"])
    if k < 0.5:
        return r.choice([f"open {r.choice(APPS)}", f"search the Files folder for {r.choice(FILLERS)}",
                         f"read {r.choice(['a.txt', '../a.txt', 'x/y.md', '.hidden.txt'])} from the Files folder"])
    if k < 0.9:
        return " ".join(r.choice(FILLERS + APPS + [str(r.randint(0, 999))]) for _ in range(r.randint(0, 25)))[:1000]
    unit = r.choice(["1 ", "1+", "(", "a ", "what is ", "1 miles ", "9,999", " ", "please ", "jarvis ", "0.", "x"])
    return (r.choice(["", "what is ", "find ", "read ", "search "]) + unit * 1000)[:1000]          # pathological repeats


def fuzz_router(seed: int, cases: int, slow_ms: float = 250.0) -> Dict[str, int]:
    """Routing never raises and is fast; control words win; a routed call names a real tool and the registry either
    accepts its arguments or refuses them with a code, never another exception."""
    reg = build_agent(Settings(), config=AgentConfig(), audit=AuditLog(), launcher=lambda b: 0).registry
    rules, names = RuleRouter(), {t for _, t, _ in TOOL_RULES}
    seen: Dict[str, int] = {}
    worst = 0.0
    for i in range(cases):
        case = f"{seed}:{i}"
        t = utterance(random.Random(case))
        t0 = time.perf_counter()
        it = rules.route(t)
        worst = max(worst, (time.perf_counter() - t0) * 1000)
        if any(control_normalise(t) in p for p in CONTROL.values()):
            assert it.kind == "control", (case, t)
        key = it.name if it.kind == "tool" else it.kind
        if it.kind == "tool":
            assert it.name in names, case
            try:
                _, clean = reg.check(it.name, it.args)
                assert clean == it.args and clean is not it.args, case
                if it.name == "calculate":
                    try:
                        assert speak_number(evaluate(clean["expression"])), case
                    except CalcError:
                        key = "calculate_refused"
            except ToolRefused as e:
                assert e.code == "invalid_arguments", (case, e.code)
                key = "refused"
        seen[key] = seen.get(key, 0) + 1
    assert worst < slow_ms, f"slowest route {worst:.1f} ms"
    seen["slowest_route_us"] = int(worst * 1000)
    return seen


# ------------------------------------------------------------------ the schema validator
def _value(r: random.Random, depth: int = 0) -> Any:
    k = r.randrange(11 if depth < 2 else 8)
    return [None, True, False, r.randint(-10, 10), 10 ** 40, r.choice([0.5, math.nan, math.inf, -0.0]),
            r.choice(["", "a", "abc", "x" * 1001, "a\x00b", "é", "A1", "5", "abc\n"]), b"bytes",
            lambda: {"a": _value(r, depth + 1)}, lambda: [_value(r, depth + 1)], lambda: (1, 2)][k]


def _plain(v: Any) -> Any:
    return v() if callable(v) else v


def _schema(r: random.Random) -> Dict[str, Any]:
    props = {}
    for n in r.sample(["a", "b", "c", "d_1"], r.randint(0, 4)):
        t = r.choice(["string", "integer", "boolean"])
        p: Dict[str, Any] = {"type": t}
        if t == "string":
            p["maxLength"] = r.choice([0, 1, 3, 1000])
            if r.random() < 0.3:
                p["minLength"] = r.randint(0, 2)
            if r.random() < 0.3:
                p["pattern"] = r.choice(["[a-z]+", "[A-Z][0-9]", ".*"])
            if r.random() < 0.3:
                p["enum"] = ["a", "abc"]
        elif t == "integer" and r.random() < 0.6:
            p.update(minimum=-5, maximum=5)
        props[n] = p
    return {"type": "object", "additionalProperties": False, "properties": props,
            "required": r.sample(sorted(props), r.randint(0, len(props)))}


def _allowed(p: Dict[str, Any], v: Any) -> bool:                # written independently of schema.validate
    if p["type"] == "boolean":
        return v is True or v is False
    if p["type"] == "integer":
        return type(v) is int and p.get("minimum", v) <= v <= p.get("maximum", v)
    return (type(v) is str and "\x00" not in v and p.get("minLength", 0) <= len(v) <= min(1000, p["maxLength"])
            and ("enum" not in p or v in p["enum"]) and ("pattern" not in p or re.fullmatch(p["pattern"], v) is not None))


def fuzz_schema(seed: int, cases: int) -> Dict[str, int]:
    """``validate`` accepts exactly what the schema allows (checked by a second implementation) and copies it."""
    seen = {"accepted": 0, "refused": 0, "bad_schema": 0}
    for i in range(cases):
        case = f"{seed}:{i}"
        r = random.Random(case)
        sch = _schema(r)
        js.check_schema(sch)
        names = list(sch["properties"])
        args: Any = {n: _plain(_value(r)) if r.random() < 0.5 else {"string": "abc", "integer": 3, "boolean": True}[
            sch["properties"][n]["type"]] for n in names if r.random() < 0.9}
        if r.random() < 0.1:
            args[r.choice(["zz", "__class__", "", 5])] = 1
        if r.random() < 0.05:
            args = _plain(_value(r))
        ok = (isinstance(args, dict) and set(args) <= set(names) and set(sch["required"]) <= set(args)
              and all(_allowed(sch["properties"][k], v) for k, v in args.items()))
        try:
            got = js.validate(sch, args)
            assert ok and got == args and got is not args, (case, sch, args)
            seen["accepted"] += 1
        except js.ArgumentError as e:
            assert not ok, (case, sch, args, e.reason)
            assert "x" * 50 not in e.reason and "\x00" not in e.reason, case
            seen["refused"] += 1
        bad = json.loads(json.dumps(sch))                       # one change that must never be registered
        change = r.randrange(5)
        if change == 0:
            bad["additionalProperties"] = r.choice([True, None, "false"])
        elif change == 1:
            bad["anyOf"] = []
        elif change == 2:
            bad["required"] = ["missing"]
        elif change == 3:
            bad["properties"]["e"] = r.choice([{"type": "array"}, {"type": "string"}, {"type": "number"}, "string"])
        else:
            bad["properties"]["Bad-Name"] = {"type": "boolean"}
        try:
            js.check_schema(bad)
        except js.SchemaError:
            seen["bad_schema"] += 1
        else:
            raise AssertionError((case, bad))
    return seen


def fuzz_calculator(seed: int, cases: int) -> Dict[str, int]:
    """``evaluate`` returns a bounded finite number or raises CalcError, whatever the text."""
    seen = {"number": 0, "refused": 0}
    for i in range(cases):
        case = f"{seed}:{i}"
        r = random.Random(case)
        if r.random() < 0.8:
            e = "".join(r.choice(["1", "2", "9", "64", "0", "3.5", "+", "-", "*", "/", "//", "%", "**", "(", ")", " "])
                        for _ in range(r.randint(1, 14)))
        else:
            e = "".join(chr(r.choice([r.randint(0, 126), r.randint(0x600, 0x700), 0xff11])) for _ in range(r.randint(0, 130)))
        try:
            v = evaluate(e)
            assert isinstance(v, (int, float)) and math.isfinite(v) and abs(v) <= 10 ** 15, (case, e, v)
            assert speak_number(v), case
            seen["number"] += 1
        except CalcError:
            seen["refused"] += 1
    return seen


def quiet(fn, *a):
    """Run without log output (the long runs would keep every record in pytest)."""
    logging.disable(logging.CRITICAL)
    try:
        return fn(*a)
    finally:
        logging.disable(logging.NOTSET)
