"""High-confidence secret detection and redaction (design §9).

* ``scan`` returns findings (rule name + positions only; never the matched text).
* ``redact`` replaces each merged finding with ``[REDACTED:<rule>]`` and returns
  a ``RedactedText``; only redacted text can be saved (see repositories).
* Every pattern is bounded where repetition could compound, uses ``[ \\t]{0,16}``
  rather than ``\\s*``, and key-character runs are unbounded or end with a
  negative lookahead so a long token is never cut off with its tail exposed.
* Input is limited to MAX_SCAN_CHARS characters.

Detection is heuristic: secrets in formats these rules don't know are not caught.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, List, Optional, Pattern, Tuple

from backend.limits import MAX_SCAN_CHARS

PLACEHOLDER = "[REDACTED:{rule}]"


class ScanInputTooLarge(ValueError):
    def __init__(self) -> None:
        super().__init__("input is too large to scan")       # carries no content


class RedactedText(str):
    """A string that has been through redact(). Only redact() constructs it."""
    __slots__ = ()


@dataclass(frozen=True)
class Finding:
    rule: str
    start: int
    end: int


_PK_HEADER = re.compile(r"-----BEGIN (?:[A-Z0-9]{1,16} ){0,4}PRIVATE KEY(?: BLOCK)?-----")
_PK_END = re.compile(r"-----END (?:[A-Z0-9]{1,16} ){0,4}PRIVATE KEY(?: BLOCK)?-----")

_CARD_PREFIXES = ("4", "34", "37", "6011", "65") + tuple(str(p) for p in range(51, 56)) \
    + tuple(str(p) for p in range(644, 650)) + tuple(str(p) for p in range(2221, 2721))


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        n = ord(ch) - 48
        if alt:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
        alt = not alt
    return total % 10 == 0


def _card_ok(m: "re.Match[str]") -> bool:
    digits = re.sub(r"[ -]", "", m.group(0))
    return 13 <= len(digits) <= 19 and digits.startswith(_CARD_PREFIXES) and _luhn(digits)


def _value_has_digit_or_symbol(m: "re.Match[str]") -> bool:
    return any(not ch.isalpha() for ch in m.group(1))


# (rule, pattern, group to replace, extra check)
_RULES: Tuple[Tuple[str, Pattern[str], int, Optional[Callable[["re.Match[str]"], bool]]], ...] = (
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0, None),
    ("aws_secret_key", re.compile(
        r"(?i)\baws_secret_access_key\b[ \t]{0,16}[:=][ \t]{0,16}[\"']?([A-Za-z0-9/+]{40})"
        r"(?![A-Za-z0-9/+])"), 1, None),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}"), 0, None),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"), 0, None),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{32,}"), 0, None),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,}"), 0, None),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), 0, None),
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]{20,}"), 0, None),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"), 0, None),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{24,}"), 0, None),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), 0, None),
    ("bearer_token", re.compile(r"(?i)\bbearer[ \t]{1,16}([A-Za-z0-9._~+/-]{20,}=*)"), 1, None),
    ("url_credentials", re.compile(
        r"\b[A-Za-z][A-Za-z0-9+.-]{1,20}://([^\s/:@]{1,256}:[^\s/@]{1,256})@"), 1, None),
    ("payment_card", re.compile(r"(?<![0-9])(?:[0-9][ -]?){12,18}[0-9](?![0-9])"), 0, _card_ok),
    ("credential_assignment", re.compile(
        r"(?i)\b(?:password|passwd|passphrase|pwd|api[_ -]?key|secret[_ -]?key|access[_ -]?token"
        r"|auth[_ -]?token|client[_ -]?secret)\b[ \t]{0,16}(?:is[ \t]{1,16}|[:=][ \t]{0,16})"
        r"[\"']?([^\s\"']{6,256})"), 1, _value_has_digit_or_symbol),
)

RULE_NAMES: Tuple[str, ...] = ("private_key",) + tuple(r[0] for r in _RULES)
_ORDER = {name: i for i, name in enumerate(RULE_NAMES)}


def _private_keys(text: str) -> List[Finding]:
    out: List[Finding] = []
    pos = 0
    while (h := _PK_HEADER.search(text, pos)) is not None:
        e = _PK_END.search(text, h.end())
        if e is None:
            out.append(Finding("private_key", h.start(), len(text)))   # conservative: to the end
            break
        out.append(Finding("private_key", h.start(), e.end()))
        pos = e.end()
    return out


def _merge(findings: List[Finding]) -> List[Finding]:
    findings.sort(key=lambda f: (f.start, _ORDER[f.rule]))
    merged: List[Finding] = []
    for f in findings:
        if merged and f.start < merged[-1].end:                  # overlap: union, keep first name
            last = merged[-1]
            if f.end > last.end:
                merged[-1] = Finding(last.rule, last.start, f.end)
        else:
            merged.append(f)
    return merged


def scan(text: str) -> List[Finding]:
    if len(text) > MAX_SCAN_CHARS:
        raise ScanInputTooLarge()
    found = _private_keys(text)
    for rule, rx, group, check in _RULES:
        for m in rx.finditer(text):
            if check is not None and not check(m):
                continue
            s, e = m.span(group)
            if e > s:
                found.append(Finding(rule, s, e))
    return _merge(found)


def redact(text: str) -> Tuple[RedactedText, List[str]]:
    findings = scan(text)
    parts: List[str] = []
    last = 0
    for f in findings:
        parts.append(text[last:f.start])
        parts.append(PLACEHOLDER.format(rule=f.rule))
        last = f.end
    parts.append(text[last:])
    return RedactedText("".join(parts)), [f.rule for f in findings]


def prompt_safe(text: str) -> Tuple[str, bool]:
    """Redaction for outgoing prompts (stored history and memories)."""
    red, rules = redact(text)
    return str(red), bool(rules)


def first_rule(text: str) -> Optional[str]:
    """Name of the first rule that matches, or None (for rejecting memories/titles)."""
    findings = scan(text)
    return findings[0].rule if findings else None
