"""Rules-first intent routing (plan §4.4). Deterministic; never depends on the LLM.

Order: control words win over everything, then fixed tool intents, else "chat". Whole-utterance matches
only (after removing a leading "hey JARVIS"/"JARVIS," and a trailing "please"/punctuation), so a sentence
that merely contains "time" is never a tool call.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Pattern, Tuple


@dataclass(frozen=True)
class Intent:
    kind: str                                   # "control" | "tool" | "chat"
    name: Optional[str] = None                  # control command or tool name
    args: Dict[str, Any] = field(default_factory=dict)
    rule: str = ""


_WAKE = re.compile(r"^(?:(?:hey|hi|ok|okay)\s+)?jarvis[\s,.!:;-]+", re.I)
_TAIL = re.compile(r"(?:[\s,]+(?:please|jarvis))*[\s.!?,]*$", re.I)


def normalise(text: str) -> str:
    t = text.replace("’", "'").replace("‘", "'").strip()
    t = _WAKE.sub("", t)
    t = _TAIL.sub("", t)
    t = re.sub(r"^(?:please|can you|could you|would you)\s+", "", t, flags=re.I)
    t = re.sub(r"^(?:tell me|let me know)\s+(?=what|the|today)", "tell me ", t, flags=re.I)
    return " ".join(t.split())                  # case kept: file and folder arguments need it; rules use re.I


# Control phrases: the SAME sets as the voice daemon's voice/commands.py (a test keeps them identical).
CONTROL: Dict[str, frozenset] = {
    "stop_listening": frozenset({"stop listening", "mute", "mute yourself", "stop listening please"}),
    "stop_speaking": frozenset({"stop", "stop talking", "cancel", "never mind", "nevermind", "be quiet", "quiet",
                                "shut up", "that's enough", "thats enough"}),
    "end_conversation": frozenset({"goodbye", "bye", "end conversation", "end the conversation",
                                   "end this conversation", "that's all", "thats all", "save this conversation",
                                   "save the conversation", "finish conversation"}),
}
_CTRL_WAKE_PREFIX = re.compile(r"^(?:hey\s+|ok\s+|okay\s+)?jarvis\b\s*", re.I)
_CTRL_WAKE_SUFFIX = re.compile(r"\s*\bjarvis$", re.I)


def control_normalise(text: str) -> str:
    """Exactly voice/commands.py normalise()."""
    t = text.strip().lower().replace("’", "'")
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    t = " ".join(t.split())
    t = _CTRL_WAKE_PREFIX.sub("", t)
    t = _CTRL_WAKE_SUFFIX.sub("", t)
    return t.strip()


TOOL_RULES: List[Tuple[Pattern[str], str, Callable[[re.Match], Dict[str, Any]]]] = []


def rule(pattern: str, tool: str, args: Callable[[re.Match], Dict[str, Any]] = lambda m: {}) -> None:
    TOOL_RULES.append((re.compile(pattern, re.I), tool, args))


# Spoken app names -> allowlist names. "Terminal" is recognised so that it is REFUSED (it is never allowlisted),
# instead of being handed to the chat model.
APP_NAMES = {"safari": "Safari", "notes": "Notes", "the notes app": "Notes", "calendar": "Calendar",
             "my calendar": "Calendar", "visual studio code": "Visual Studio Code", "vs code": "Visual Studio Code",
             "vscode": "Visual Studio Code", "code editor": "Visual Studio Code", "terminal": "Terminal"}
_APP_ALT = "|".join(sorted((re.escape(a) for a in APP_NAMES), key=len, reverse=True))
_ROOT = r"(?:the |my )?(?P<root>[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}?) folder"
_KIND = {"documents": "doc", "docs": "doc", "files": "any", "pdfs": "pdf", "images": "image", "pictures": "image",
         "photos": "image"}


def _search_args(m: re.Match) -> Dict[str, Any]:
    args: Dict[str, Any] = {"root": m.group("root"), "query": m.group("q").strip()}
    kind = (m.groupdict().get("kind") or "").lower()
    if kind:
        args["kind"] = _KIND[kind]
    return args


rule(r"(?:what(?:'s| is) the time(?: now| right now)?|what time is it(?: now| right now)?|tell me the time"
     r"|do you know (?:what time it is|the time)|(?:the )?(?:current )?time|what's the time now|got the time)",
     "get_time")
rule(r"(?:what(?:'s| is) (?:the date|today's date|the date today)|what day is (?:it|today)(?: today)?"
     r"|what(?:'s| is) today|tell me (?:the|today's) date|today's date|what date is it(?: today)?"
     r"|(?:the )?date|which day is it)", "get_date")
rule(r"(?:(?:jarvis |system )?status(?: report)?|are you (?:online|working|ok|okay|running)"
     r"|how are your systems|is everything (?:ok|okay|working))", "jarvis_status")
rule(r"(?:what can you do|help|what are your (?:skills|abilities|capabilities)|what tools do you have"
     r"|list (?:your )?(?:skills|abilities|tools|capabilities))", "list_capabilities")


rule(rf"(?:open|launch|start|bring up|switch to|show me) (?:the app |the application )?(?P<app>{_APP_ALT})(?: app)?",
     "open_application", lambda m: {"app": APP_NAMES[m.group("app").lower()]})
rule(rf"(?:search|look in|look through) {_ROOT} for (?:(?P<kind>documents|docs|files|pdfs|images|pictures|photos)"
     r" (?:about|named|called|matching) )?(?P<q>.{1,100})", "search_approved_folder", _search_args)
rule(rf"find (?:(?P<kind>documents|docs|files|pdfs|images|pictures|photos) (?:about|named|called|matching) )?"
     rf"(?P<q>.{{1,100}}?) in {_ROOT}", "search_approved_folder", _search_args)
rule(rf"read(?: me)? (?:the )?(?:file |document |note )?(?P<path>[^\s/][^\x00]{{0,299}}?\.(?:txt|md)) (?:from|in) {_ROOT}",
     "read_approved_document", lambda m: {"root": m.group("root"), "path": m.group("path")})


class RuleRouter:
    def route(self, text: str) -> Intent:
        c = control_normalise(text)
        for cmd, phrases in CONTROL.items():
            if c in phrases:
                return Intent("control", cmd, rule="control")
        if c.startswith("remember that ") or (c.startswith("remember ") and len(c.split()) > 1):
            return Intent("control", "remember_refused", rule="control")   # memories are never made by voice
        t = normalise(text)
        for pat, tool, args in TOOL_RULES:
            m = pat.fullmatch(t)
            if m:
                return Intent("tool", tool, args(m), rule=f"rule:{tool}")
        return Intent("chat", rule="none")
