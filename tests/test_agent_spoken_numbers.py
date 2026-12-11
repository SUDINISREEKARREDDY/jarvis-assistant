"""Run 8 (W4 finding): numbers written as words reach ``calculate`` and ``convert_units``; nothing else changes."""
from __future__ import annotations

import random
import re
import time

import pytest

from backend.agent.router import RuleRouter, spoken_numbers

R = RuleRouter()
ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
        "eighteen nineteen").split()
TENS = "- - twenty thirty forty fifty sixty seventy eighty ninety".split()


def words(n: int, r: random.Random) -> str:
    """An independent number-to-words writer with the variations speech recognisers use."""
    gap = r.choice(["-", " "])
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + (gap + ONES[n % 10] if n % 10 else "")
    for size, name in ((10 ** 6, "million"), (1000, "thousand"), (100, "hundred")):
        if n >= size:
            head = "a" if n // size == 1 and r.random() < 0.3 else words(n // size, r)
            rest = n % size
            return f"{head} {name}" + (r.choice([" ", " and "]) + words(rest, r) if rest else "")
    raise AssertionError


def test_numbers_round_trip():
    r = random.Random(84)
    for n in [*range(0, 1200), *(r.randrange(10 ** r.randint(3, 9)) for _ in range(3000))]:
        w = words(n, r)
        assert spoken_numbers(w) == str(n), w
        assert spoken_numbers(w.title().replace("And", "and")) == str(n)


@pytest.mark.parametrize("text,digits", [
    ("three point one four", "3.14"), ("zero point five", "0.5"), ("twenty - three", "20 - 3"),
    ("twenty-three times two", "23 times 2"), ("one hundred and five plus a thousand", "105 plus 1000"),
])
def test_phrases(text, digits):
    assert spoken_numbers(text) == digits


@pytest.mark.parametrize("text", [
    "seventeen twenty two", "two and three", "five six", "twenty eleven", "hundred", "one hundred hundred", "thousand two thousand",
    "someone", "often", "tenant", "a point", "one thousand one million", "ninety ten", "zero five", "five hundred hundred",
])
def test_anything_that_is_not_one_number_stays_as_it_is(text):
    assert spoken_numbers(text) == text


@pytest.mark.parametrize("text,tool,args", [
    ("What is seventeen times twenty-three?", "calculate", {"expression": "17 * 23"}),
    ("what is one hundred and five divided by five", "calculate", {"expression": "105 / 5"}),
    ("Calculate two to the power of ten.", "calculate", {"expression": "2 ** 10"}),
    ("what's three point five plus one", "calculate", {"expression": "3.5 + 1"}),
    ("Convert five kilometers to miles.", "convert_units", {"value": "5", "from_unit": "kilometre", "to_unit": "mile"}),
    ("Convert seventy degrees Fahrenheit to Celsius.", "convert_units",
     {"value": "70", "from_unit": "fahrenheit", "to_unit": "celsius"}),
    ("how many feet are in one mile", "convert_units", {"value": "1", "from_unit": "mile", "to_unit": "foot"}),
    ("convert minus forty celsius to fahrenheit", "convert_units",
     {"value": "-40", "from_unit": "celsius", "to_unit": "fahrenheit"}),
    ("convert minus 5 celsius to fahrenheit", "convert_units",
     {"value": "-5", "from_unit": "celsius", "to_unit": "fahrenheit"}),
])
def test_spoken_sums_and_conversions(text, tool, args):
    i = R.route(text)
    assert (i.kind, i.name, i.args) == ("tool", tool, args)


@pytest.mark.parametrize("text", [
    "what is twelve times my age", "give me three tips for a job interview", "what is one", "tell me one two three",
    "what is seventeen twenty two times three", "convert five dollars to euros", "one plus one is two, right",
    "open one safari", "what is five times __import__('os')", "read one notes.txt", "what is the number seven plus bus",
])
def test_other_sentences_stay_chat(text):
    assert R.route(text).kind == "chat"


def test_other_tools_never_see_converted_text():
    i = R.route("search the JARVIS-Files folder for twenty one pilots")
    assert i.name == "search_approved_folder" and i.args["query"] == "twenty one pilots"


def test_only_the_two_arithmetic_tools_are_tried_again(monkeypatch):
    """Even a future rule of another tool that needs digits must not match converted text."""
    from backend.agent import router
    monkeypatch.setattr(router, "TOOL_RULES", [(re.compile(r"delete \d+ files"), "search_approved_folder", lambda m: {}),
                                               *router.TOOL_RULES])
    assert R.route("delete 3 files").kind == "tool" and R.route("delete three files").kind == "chat"


def test_long_input_is_fast():
    for text in ("one " * 250, "a hundred and " * 70, "twenty-" * 140, "nine million " * 75 + "x", "five point " + "one " * 240):
        t = time.perf_counter()
        R.route(text)
        assert time.perf_counter() - t < 0.5
