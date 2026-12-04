"""Shared text validation (moved unchanged from P0's ``ChatRequest``).

``clean_text`` strips the value and rejects text that is blank (only
whitespace or invisible format characters), contains C0 control characters
(other than tab, newline and carriage return) or DEL, or is not valid UTF-8
(lone surrogates). ``single_line=True`` additionally rejects tab, newline and
carriage return, for titles and memories.
"""
from __future__ import annotations

import re
import unicodedata

# C0 control characters except tab, newline and carriage return, plus DEL.
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LINE_BREAK_RE = re.compile(r"[\t\n\r]")


def clean_text(value: str, *, field: str = "message", single_line: bool = False) -> str:
    value = value.strip()
    # Blank = nothing but whitespace and invisible format characters (zero-width
    # space, BOM, joiners...). Those are kept inside real text (emoji use ZWJ).
    if all(ch.isspace() or unicodedata.category(ch) == "Cf" for ch in value):
        raise ValueError(f"{field} must not be empty")
    if CONTROL_CHARS_RE.search(value):
        raise ValueError(f"{field} contains control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field} contains invalid unicode") from None
    if single_line and _LINE_BREAK_RE.search(value):
        raise ValueError(f"{field} must be a single line")
    return value
