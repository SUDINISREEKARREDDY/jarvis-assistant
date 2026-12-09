"""Spoken control commands, decided by fixed rules and never by the LLM (plan §4.3, §4.4).

Control words win over everything else. The rules match the WHOLE utterance (after
removing a leading "Hey JARVIS" / "JARVIS" and punctuation), so a sentence that only
contains a control word is an ordinary request.

* ``stop_listening`` → hard Stop (the input stream is closed; resume only by UI/hotkey).
* ``stop_speaking``  → barge-in: stop the reply and cancel the turn.
* ``end_conversation`` → end → the save question. "save this conversation" in the
  middle of a conversation also only starts this flow; it never saves by itself.
* ``remember_refused`` → memories are never created by voice.
There is deliberately no spoken "resume"/"start listening" command.
"""
from __future__ import annotations

import re
from enum import Enum
from typing import Optional


class Command(str, Enum):
    STOP_LISTENING = "stop_listening"
    STOP_SPEAKING = "stop_speaking"
    END_CONVERSATION = "end_conversation"
    REMEMBER_REFUSED = "remember_refused"


_WAKE_PREFIX = re.compile(r"^(?:hey\s+|ok\s+|okay\s+)?jarvis\b\s*", re.IGNORECASE)
_WAKE_SUFFIX = re.compile(r"\s*\bjarvis$", re.IGNORECASE)

_RULES = {
    Command.STOP_LISTENING: {"stop listening", "mute", "mute yourself", "stop listening please"},
    Command.STOP_SPEAKING: {"stop", "stop talking", "cancel", "never mind", "nevermind", "be quiet",
                            "quiet", "shut up", "that's enough", "thats enough"},
    Command.END_CONVERSATION: {"goodbye", "bye", "end conversation", "end the conversation",
                               "end this conversation", "that's all", "thats all",
                               "save this conversation", "save the conversation", "finish conversation"},
}

REMEMBER_REPLY = "I can't add memories by voice yet; you can add it in the dashboard."


def normalise(text: str) -> str:
    t = text.strip().lower().replace("’", "'")
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    t = " ".join(t.split())
    t = _WAKE_PREFIX.sub("", t)
    t = _WAKE_SUFFIX.sub("", t)
    return t.strip()


def classify(text: str) -> Optional[Command]:
    t = normalise(text)
    if not t:
        return None
    for cmd, phrases in _RULES.items():
        if t in phrases:
            return cmd
    if t.startswith("remember that ") or t.startswith("remember ") and len(t.split()) > 1:
        return Command.REMEMBER_REFUSED
    return None


__all__ = ["Command", "REMEMBER_REPLY", "classify", "normalise"]
