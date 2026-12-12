"""Tier 0 local tools (Run 8, W1): date and time with the time zone, a calculator and unit conversion.

All three run only through the registry (schema check, timeout, capped speech, audit digest). They read nothing but
the local clock and their arguments: no network, no files, no subprocess, no side effects.

``calculate`` never uses ``eval``/``exec``/``compile``. It parses with ``ast.parse(mode="eval")`` and walks a strict
whitelist: numbers (int/float, finite), ``+ - * / // % **``, unary minus/plus and parentheses. Names, calls,
attributes, subscripts, strings, comparisons and everything else are refused. Bounds: input length, parenthesis
depth, node count, exponent size and the size of every intermediate result.
"""
from __future__ import annotations

import ast
import math
import time
from typing import Any, Dict, List, Optional, Tuple, Union

from backend.agent.registry import Registry, ToolContext, ToolResult, ToolSpec
from backend.agent.tools_basic import NO_ARGS, _DAYS, _MONTHS

Number = Union[int, float]

# ------------------------------------------------------------------------------------------- get_datetime


def _offset_words(seconds: int) -> str:
    sign = "plus" if seconds >= 0 else "minus"
    seconds = abs(seconds)
    h, m = divmod(seconds // 60, 60)
    return f"UTC {sign} {h}" + (f":{m:02d}" if m else "")


async def get_datetime(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    t = time.localtime(ctx.clock())
    hour = t.tm_hour % 12 or 12
    zone = t.tm_zone or "local time"
    offset = int(t.tm_gmtoff or 0)
    speech = (f"It's {hour}:{t.tm_min:02d} {'AM' if t.tm_hour < 12 else 'PM'} on {_DAYS[t.tm_wday]}, "
              f"{t.tm_mday} {_MONTHS[t.tm_mon - 1]} {t.tm_year}, {zone} ({_offset_words(offset)}).")
    return ToolResult("ok", speech, {"year": t.tm_year, "month": t.tm_mon, "day": t.tm_mday, "hour": t.tm_hour,
                                     "minute": t.tm_min, "utc_offset_minutes": offset // 60})


# ------------------------------------------------------------------------------------------- calculate
MAX_EXPR_CHARS = 120
MAX_DEPTH = 12                 # parentheses
MAX_NODES = 60
MAX_EXPONENT = 64
MAX_ABS = 10 ** 15             # every intermediate and the result
MIN_ABS_NONZERO = 1e-9         # smaller non-zero results are refused (not speakable as a short number)

EXPRESSION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {"expression": {"type": "string", "minLength": 1, "maxLength": MAX_EXPR_CHARS,
                                  "pattern": r"[0-9+\-*/%(). ]+",
                                  "description": "arithmetic with digits, + - * / // % ** and parentheses"}},
    "required": ["expression"],
    "additionalProperties": False,
}


class CalcError(ValueError):
    """``reason`` is a short, loggable code; ``speech`` is what is said."""

    def __init__(self, reason: str, speech: str) -> None:
        super().__init__(reason)
        self.reason, self.speech = reason, speech


_BAD = CalcError("not_arithmetic", "I can only work out plain arithmetic.")
_BIG = CalcError("too_large", "That number is too large for me to say.")
_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)


def _depth(expr: str) -> int:
    depth = best = 0
    for ch in expr:
        if ch == "(":
            depth += 1
            best = max(best, depth)
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise _BAD
    if depth != 0:
        raise _BAD
    return best


def _check(value: Number) -> Number:
    if isinstance(value, float) and not math.isfinite(value):
        raise _BIG
    if abs(value) > MAX_ABS:
        raise _BIG
    return value


def _walk(node: ast.AST) -> Number:
    if isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise _BAD
        return _check(v)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _walk(node.operand)
        return _check(-v if isinstance(node.op, ast.USub) else v)
    if isinstance(node, ast.BinOp) and isinstance(node.op, _BINOPS):
        a, b = _walk(node.left), _walk(node.right)
        op = node.op
        if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)) and b == 0:
            raise CalcError("division_by_zero", "I can't divide by zero.")
        if isinstance(op, ast.Pow):
            if abs(b) > MAX_EXPONENT or (isinstance(b, float) and not float(b).is_integer() and a < 0):
                raise _BIG if abs(b) > MAX_EXPONENT else _BAD
            if a == 0 and b < 0:
                raise CalcError("division_by_zero", "I can't divide by zero.")
            if abs(a) > 1 and b > 0 and b * math.log10(abs(a)) > 15.5:
                raise _BIG
        if isinstance(op, ast.Add):
            r = a + b
        elif isinstance(op, ast.Sub):
            r = a - b
        elif isinstance(op, ast.Mult):
            r = a * b
        elif isinstance(op, ast.Div):
            r = a / b
        elif isinstance(op, ast.FloorDiv):
            r = a // b
        elif isinstance(op, ast.Mod):
            r = a % b
        else:
            r = a ** b
        if isinstance(r, complex):
            raise _BAD
        return _check(r)
    raise _BAD


def evaluate(expr: str) -> Number:
    """Evaluate a plain arithmetic expression safely, or raise ``CalcError``."""
    if not isinstance(expr, str) or not 0 < len(expr) <= MAX_EXPR_CHARS:
        raise _BAD
    if any(ch not in "0123456789+-*/%(). " for ch in expr):
        raise _BAD                                   # also refuses unicode digits, letters, quotes, underscores
    if _depth(expr) > MAX_DEPTH:
        raise _BAD
    try:
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        raise _BAD from None
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise _BAD
    try:
        value = _walk(tree.body)
    except (OverflowError, RecursionError):
        raise _BIG from None
    if value != 0 and abs(value) < MIN_ABS_NONZERO:
        raise CalcError("too_small", "That number is too small for me to say.")
    return value


def speak_number(value: Number) -> str:
    """A short, speakable form: integers with thousands separators, other values with at most 6 decimals."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        value = int(value)
    if isinstance(value, int):
        return f"{value:,}"
    text = f"{value:,.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


MAX_ECHO_CHARS = 120           # a longer spoken sum is not repeated, only answered
# "^" and "~" stand for "**" and "//" while the sum is split (neither can occur in an expression)
_OP_WORDS = {"+": "plus", "-": "minus", "*": "times", "/": "divided by", "~": "floor divided by", "%": "modulo",
             "^": "to the power of", "(": "open bracket", ")": "close bracket"}


def _tokens(expr: str) -> List[str]:
    expr = expr.replace("**", "^").replace("//", "~")
    return "".join(f" {ch} " if ch in _OP_WORDS else ch for ch in expr).split()


def _speak_literal(digits: str) -> str:
    whole, _, fraction = digits.partition(".")
    fraction = fraction.rstrip("0")
    return f"{int(whole or 0):,}" + (f".{fraction}" if fraction else "")


def speak_calculation(expr: str, value: Number) -> str:
    """The answer with the question in front ("12 times 15 is 180."), so that a misheard number is noticed (Run 9).
    ``expr`` has passed ``evaluate``. The sentence is rebuilt from its numbers and fixed words, never copied."""
    tokens = _tokens(expr)
    words: List[str] = []
    sums = 0
    for i, t in enumerate(tokens):
        before = tokens[i - 1] if i else "("
        if t not in _OP_WORDS:
            power = {"2": "squared", "3": "cubed"}.get(t) if before == "^" and tokens[i + 1:i + 2] != ["^"] else None
            if power:
                words[-1] = power
            else:
                words.append(_speak_literal(t))
        elif t in "+-" and before in _OP_WORDS and before != ")":            # a sign, not a sum
            words += ["minus"] if t == "-" else []
        else:
            sums += t not in "()"
            words.append(_OP_WORDS[t])
    question = " ".join(words)
    if not sums or len(question) > MAX_ECHO_CHARS:
        return f"That's {speak_number(value)}."
    return f"{question} is {speak_number(value)}."


async def calculate(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        value = evaluate(args["expression"])
    except CalcError as e:
        return ToolResult(e.reason, e.speech)
    return ToolResult("ok", speak_calculation(args["expression"], value), {"value": value})


# ------------------------------------------------------------------------------------------- convert_units
# unit -> (category, factor to the base unit). Temperature is handled separately.
UNITS: Dict[str, Tuple[str, float]] = {
    # length, base metre
    "millimetre": ("length", 0.001), "centimetre": ("length", 0.01), "metre": ("length", 1.0),
    "kilometre": ("length", 1000.0), "inch": ("length", 0.0254), "foot": ("length", 0.3048),
    "yard": ("length", 0.9144), "mile": ("length", 1609.344),
    # mass, base kilogram
    "milligram": ("mass", 1e-6), "gram": ("mass", 0.001), "kilogram": ("mass", 1.0), "tonne": ("mass", 1000.0),
    "ounce": ("mass", 0.028349523125), "pound": ("mass", 0.45359237), "stone": ("mass", 6.35029318),
    # volume, base litre
    "millilitre": ("volume", 0.001), "litre": ("volume", 1.0), "teaspoon": ("volume", 0.00492892159375),
    "tablespoon": ("volume", 0.01478676478125), "cup": ("volume", 0.2365882365),
    "fluid_ounce": ("volume", 0.0295735295625), "us_gallon": ("volume", 3.785411784),
    "imperial_gallon": ("volume", 4.54609),
    # speed, base metre per second
    "metre_per_second": ("speed", 1.0), "kilometre_per_hour": ("speed", 1000.0 / 3600.0),
    "mile_per_hour": ("speed", 1609.344 / 3600.0), "knot": ("speed", 1852.0 / 3600.0),
    # temperature (factor unused)
    "celsius": ("temperature", 0.0), "fahrenheit": ("temperature", 0.0), "kelvin": ("temperature", 0.0),
}
SPOKEN_UNIT = {
    "millimetre": ("millimetre", "millimetres"), "centimetre": ("centimetre", "centimetres"),
    "metre": ("metre", "metres"), "kilometre": ("kilometre", "kilometres"), "inch": ("inch", "inches"),
    "foot": ("foot", "feet"), "yard": ("yard", "yards"), "mile": ("mile", "miles"),
    "milligram": ("milligram", "milligrams"), "gram": ("gram", "grams"), "kilogram": ("kilogram", "kilograms"),
    "tonne": ("tonne", "tonnes"), "ounce": ("ounce", "ounces"), "pound": ("pound", "pounds"),
    "stone": ("stone", "stone"), "millilitre": ("millilitre", "millilitres"), "litre": ("litre", "litres"),
    "teaspoon": ("teaspoon", "teaspoons"), "tablespoon": ("tablespoon", "tablespoons"), "cup": ("US cup", "US cups"),
    "fluid_ounce": ("US fluid ounce", "US fluid ounces"), "us_gallon": ("US gallon", "US gallons"),
    "imperial_gallon": ("imperial gallon", "imperial gallons"),
    "metre_per_second": ("metre per second", "metres per second"),
    "kilometre_per_hour": ("kilometre per hour", "kilometres per hour"),
    "mile_per_hour": ("mile per hour", "miles per hour"), "knot": ("knot", "knots"),
    "celsius": ("degree Celsius", "degrees Celsius"), "fahrenheit": ("degree Fahrenheit", "degrees Fahrenheit"),
    "kelvin": ("kelvin", "kelvin"),
}
_UNIT_ENUM = sorted(UNITS)
MAX_CONVERT_ABS = 1e12
CONVERT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": {"type": "string", "minLength": 1, "maxLength": 20, "pattern": r"-?[0-9]{1,12}(?:\.[0-9]{1,6})?",
                  "description": "the number to convert, e.g. 5 or 2.5"},
        "from_unit": {"type": "string", "enum": _UNIT_ENUM},
        "to_unit": {"type": "string", "enum": _UNIT_ENUM},
    },
    "required": ["value", "from_unit", "to_unit"],
    "additionalProperties": False,
}
_ABS_ZERO = {"celsius": -273.15, "fahrenheit": -459.67, "kelvin": 0.0}


def _to_kelvin(v: float, unit: str) -> float:
    if unit == "celsius":
        return v + 273.15
    if unit == "fahrenheit":
        return (v - 32.0) * 5.0 / 9.0 + 273.15
    return v


def _from_kelvin(k: float, unit: str) -> float:
    if unit == "celsius":
        return k - 273.15
    if unit == "fahrenheit":
        return (k - 273.15) * 9.0 / 5.0 + 32.0
    return k


def convert(value: float, from_unit: str, to_unit: str) -> float:
    """Convert with the fixed table; raises ``CalcError`` for a mismatch or an impossible temperature."""
    cat_a, fa = UNITS[from_unit]
    cat_b, fb = UNITS[to_unit]
    if cat_a != cat_b:
        raise CalcError("incompatible_units", f"I can't convert {SPOKEN_UNIT[from_unit][1]} to "
                                              f"{SPOKEN_UNIT[to_unit][1]}.")
    if not math.isfinite(value) or abs(value) > MAX_CONVERT_ABS:
        raise _BIG
    if cat_a == "temperature":
        if value < _ABS_ZERO[from_unit]:
            raise CalcError("below_absolute_zero", "That is colder than absolute zero.")
        return _from_kelvin(_to_kelvin(value, from_unit), to_unit)
    return value * fa / fb


def _round(v: float) -> float:
    if v == 0:
        return 0.0
    digits = max(0, 3 - int(math.floor(math.log10(abs(v)))) - 1) if abs(v) < 100 else 1
    return round(v, min(digits, 6))


async def convert_units(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    value = float(args["value"])
    try:
        out = convert(value, args["from_unit"], args["to_unit"])
    except CalcError as e:
        return ToolResult(e.reason, e.speech)
    shown = _round(out)
    approx = abs(shown - out) > 1e-9 * max(1.0, abs(out))            # float noise (12 in = 0.99999999 ft) is exact
    one_in = value in (1.0, -1.0)
    one_out = shown in (1.0, -1.0)
    speech = (f"{speak_number(value)} {SPOKEN_UNIT[args['from_unit']][0 if one_in else 1]} is "
              f"{'about ' if approx else ''}{speak_number(shown)} "
              f"{SPOKEN_UNIT[args['to_unit']][0 if one_out else 1]}.")
    return ToolResult("ok", speech, {"value": shown})


def register_local(registry: Registry) -> None:
    registry.register(ToolSpec(name="get_datetime", description="Tell the local date, time and time zone.",
                               parameters=NO_ARGS, risk_tier=0, side_effects="none (reads the local clock)",
                               required_permission="none", func=get_datetime, timeout_s=2.0))
    registry.register(ToolSpec(name="calculate", description="Work out simple arithmetic.",
                               parameters=EXPRESSION_SCHEMA, risk_tier=0, side_effects="none (pure computation)",
                               required_permission="none", func=calculate, timeout_s=2.0))
    registry.register(ToolSpec(name="convert_units",
                               description="Convert length, weight, temperature, volume and speed units.",
                               parameters=CONVERT_SCHEMA, risk_tier=0, side_effects="none (pure computation)",
                               required_permission="none", func=convert_units, timeout_s=2.0))


def parse_value(text: str) -> Optional[str]:
    """A spoken number as the schema's string form (helper for the router), or None."""
    t = text.replace(",", "").strip()
    try:
        float(t)
    except ValueError:
        return None
    return t if t.lstrip("-").replace(".", "", 1).isdigit() and t.isascii() else None
