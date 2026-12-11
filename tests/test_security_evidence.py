"""Run 8 W2: ``docs/SECURITY_EVIDENCE.md`` may not drift: every file, function and test it names must exist, all twelve
directive rules are there, and the unverifiable SEC rules are still listed as unverified."""
from __future__ import annotations

from tools import security_evidence as ev

TEXT = ev.DOC.read_text()
RULES = ev.parse(TEXT)


def test_every_reference_exists():
    assert ev.problems(RULES) == []


def test_all_rules_are_present_once():
    ids = [r.id for r in RULES]
    assert ids == [f"D{i}" for i in range(1, 13)] + [f"C{i}" for i in range(1, 17)]


def test_unverified_rules_are_stated():
    assert "could not be verified" in TEXT and "SEC-01 … SEC-22" in TEXT


def test_the_checker_reports_broken_references():
    row = ("| D1 | x | `backend/main.py::nope` | `tests/gone.py::test_x`<br>`tests/test_agent.py::test_gone`"
           "<br>`frontend/src/__tests__/app.test.jsx::no such title` | |")
    found = ev.problems(ev.parse(row))
    assert len(found) == 5, found                  # four broken names, and gone.py is not a test file
    assert ev.problems(ev.parse("| D2 | x | - | - | |")) == ["D2: no enforcing code or no test listed"]


def test_commands_cover_every_suite():
    cmd = ev.commands(RULES, "voice-python")
    assert set(cmd) == {"backend", "voice", "frontend"} and cmd["voice"][0] == "voice-python"
    assert all(len(c) > 5 for c in cmd.values()) and "not integration" in cmd["backend"]
