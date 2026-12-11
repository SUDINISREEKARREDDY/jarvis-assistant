"""Runs the evidence behind ``docs/SECURITY_EVIDENCE.md`` (Run 8, W2). Development tool, not used by JARVIS.

    .venv/bin/python -m tools.security_evidence            # check that every reference exists, run every mapped test
    .venv/bin/python -m tools.security_evidence --check    # references only
    options: --voice-python PATH (default ~/Desktop/JARVIS-Development/voice-env/bin/python)

The document is the source of truth: each table row names the enforcing code (``file::symbol``) and the tests
(``file::test``) in backticks. Exit status 0 only if every reference exists and every mapped test passed."""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Sequence

REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "SECURITY_EVIDENCE.md"
_ROW = re.compile(r"^\| ([CD]\d+) \| ")
_REF = re.compile(r"`([\w./-]+\.(?:py|jsx?|sh))(?:::([^`]+))?`")


class Ref(NamedTuple):
    path: str
    name: Optional[str]


class Rule(NamedTuple):
    id: str
    title: str
    code: List[Ref]
    tests: List[Ref]


def parse(text: str) -> List[Rule]:
    rules = []
    for line in text.splitlines():
        if _ROW.match(line):
            cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
            rules.append(Rule(cells[0], cells[1], [Ref(*m) for m in _REF.findall(cells[2])],
                              [Ref(*m) for m in _REF.findall(cells[3])]))
    return [Rule(r.id, r.title, [Ref(p, n or None) for p, n in r.code], [Ref(p, n or None) for p, n in r.tests])
            for r in rules]


def _symbols(path: Path) -> set:
    out = set()
    for n in ast.walk(ast.parse(path.read_text())):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, ast.Assign):
            out.update(t.id for t in n.targets if isinstance(t, ast.Name))
    return out


def problems(rules: Sequence[Rule]) -> List[str]:
    """Every reference that does not exist, and every rule without code or tests."""
    out = []
    for r in rules:
        if not r.code or not r.tests:
            out.append(f"{r.id}: no enforcing code or no test listed")
        for ref in r.code + r.tests:
            p = REPO / ref.path
            if not p.is_file():
                out.append(f"{r.id}: {ref.path} does not exist")
            elif ref.name and p.suffix == ".py" and ref.name not in _symbols(p):
                out.append(f"{r.id}: {ref.path} has no {ref.name}")
            elif ref.name and p.suffix != ".py" and f'"{ref.name}"' not in p.read_text():
                out.append(f"{r.id}: {ref.path} has no test {ref.name!r}")
        for t in r.tests:
            if not re.search(r"(^|/)(test_[\w]+\.py|[\w]+\.test\.jsx?)$", t.path):
                out.append(f"{r.id}: {t.path} is not a test file")
    return out


def commands(rules: Sequence[Rule], voice_python: str) -> Dict[str, List[str]]:
    ids: Dict[str, set] = {"backend": set(), "voice": set(), "frontend": set()}
    for r in rules:
        for t in r.tests:
            kind = t.path.split("/")[0]
            if kind == "frontend":
                ids["frontend"].add((t.path.removeprefix("frontend/"), t.name))
            else:
                ids["voice" if kind == "voice" else "backend"].add(t.path + (f"::{t.name}" if t.name else ""))
    pytest = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", "not integration"]
    names = "|".join(sorted(re.escape(n) for _, n in ids["frontend"]))
    return {"backend": [sys.executable, *pytest, *sorted(ids["backend"])],
            "voice": [voice_python, *pytest, *sorted(ids["voice"])],
            "frontend": ["npx", "vitest", "run", *sorted({f for f, _ in ids["frontend"]}), "-t", f"({names})$"]}


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m tools.security_evidence")
    p.add_argument("--check", action="store_true")
    p.add_argument("--voice-python", default=str(Path.home() / "Desktop/JARVIS-Development/voice-env/bin/python"))
    a = p.parse_args(argv)
    rules = parse(DOC.read_text())
    bad = problems(rules)
    tests = {t for r in rules for t in r.tests}
    print(f"rules={len(rules)} mapped tests={len(tests)} broken references={len(bad)}")
    for b in bad:
        print(" -", b)
    if bad or a.check:
        return 1 if bad else 0
    failed = 0
    for suite, cmd in commands(rules, a.voice_python).items():
        r = subprocess.run(cmd, cwd=REPO / "frontend" if suite == "frontend" else REPO, capture_output=True, text=True)
        tail = [re.sub(r"\x1b\[[0-9;]*m", "", x).strip() for x in r.stdout.splitlines()
                if re.search(r"\b(passed|failed|error)\b", x)]
        print(f"{suite}: exit={r.returncode} {tail[-1] if tail else r.stderr[-300:]}")
        failed += r.returncode != 0
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
