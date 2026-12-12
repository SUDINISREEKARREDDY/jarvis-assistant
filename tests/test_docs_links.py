"""Run 9 V4: every relative link in the documentation points to a file, and every #anchor to a heading."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")), *sorted((ROOT / "voice").glob("*.md"))]
LINK = re.compile(r"\]\(([^()\s]+)\)")


def _prose(page: Path) -> str:
    return re.sub(r"(?ms)^ *```.*?^ *```", "", page.read_text(encoding="utf-8"))


def _anchors(page: Path) -> set:
    """GitHub's heading anchors: lower case, punctuation removed, spaces to hyphens."""
    heads = re.findall(r"(?m)^#{1,6} +(.+?)\s*$", _prose(page))
    return {re.sub(r"[^\w\- ]", "", re.sub(r"\]\([^)]*\)", "", h).lower()).replace(" ", "-") for h in heads}


def broken_links(pages) -> list:
    bad = []
    for page in pages:
        for target in LINK.findall(re.sub(r"`[^`\n]*`", "", _prose(page))):
            if re.match(r"[a-z]+:", target):
                continue
            path, _, anchor = target.partition("#")
            dest = (page.parent / path).resolve() if path else page
            if not dest.exists():
                bad.append(f"{page.name}: {target} (no such file)")
            elif anchor and anchor not in _anchors(dest):
                bad.append(f"{page.name}: {target} (no such heading)")
    return bad


def test_every_relative_link_resolves():
    assert len(PAGES) > 10 and broken_links(PAGES) == []


def test_the_check_finds_broken_links(tmp_path):
    (tmp_path / "a.md").write_text("# One two\n[ok](a.md#one-two) [x](gone.md) [y](#nope) [web](https://example.com/x)\n")
    assert broken_links([tmp_path / "a.md"]) == ["a.md: gone.md (no such file)", "a.md: #nope (no such heading)"]
