"""What the language model is told about the tools, in voice mode only (Run 10, X2).

The model answers everything no rule matched, but it knew nothing of the tools and invented answers ("I can't open apps").
Two short texts are added to the system prompt of a voice turn, never to a transcript:

* ``capability_text``: what JARVIS can do by voice, built from the enabled tools and the live configuration.
* ``ActionNotes``: what the tools did in the last few minutes ("opened Safari"). Fixed words and allowlisted app names
  only, never what the user said, a file name or a document. At most 3, in memory, forgotten after 5 minutes.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Callable, Deque, List, Optional, Sequence, Tuple

NOTE_TTL_S = 300.0
MAX_NOTES = 3


def capability_text(enabled: Sequence[str], apps: Sequence[str], folders: Sequence[str]) -> str:
    on = set(enabled)
    can: List[str] = []
    if on & {"get_time", "get_date", "get_datetime"}:
        can.append("tell the date and time")
    if "calculate" in on:
        can.append("do sums")
    if "convert_units" in on:
        can.append("convert units")
    if "open_application" in on and apps:
        can.append("open these apps and no others: " + ", ".join(apps))
    files = [w for tool, w in (("search_approved_folder", "search for files"), ("read_approved_document", "read text files"))
             if tool in on]
    if files and folders:
        can.append(f"{' and '.join(files)} in the approved folder{'s' if len(folders) > 1 else ''} {', '.join(folders)}")
    listed = "; ".join(can) if can else "nothing besides conversation"
    return ("\n\nBy voice, JARVIS's built-in tools can do this: " + listed + ". The tools act before you are asked; you only "
            "write words and cannot use them. Never say that you opened, changed, sent or looked up anything, never deny an "
            "ability in this list, and never claim one that is not in it. If the user asks for an action outside this list, say "
            "briefly that you can't do that and name what JARVIS can do. Answer ordinary questions normally.")


def _note(tool: str, code: str, app: Optional[str]) -> Optional[str]:
    if tool == "open_application":
        if code == "ok" and app:
            return f"opened {app}"
        if code == "invalid_arguments":
            return "refused to open an app that is not in the list"
        return "tried to open an app, but it did not work"
    if tool == "search_approved_folder" and code == "ok":
        return "searched the approved folder"
    if tool == "read_approved_document" and code == "ok":
        return "found the document the user asked for"
    return None


class ActionNotes:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._notes: Deque[Tuple[float, str]] = deque(maxlen=MAX_NOTES)

    def add(self, tool: str, code: str, app: Optional[str] = None) -> None:
        text = _note(tool, code, app)
        if text:
            self._notes.append((self._clock(), text))

    def text(self) -> str:
        now = self._clock()
        recent = [t for at, t in self._notes if now - at < NOTE_TTL_S]
        if not recent:
            return ""
        return ("\n\nIn the last few minutes JARVIS's tools did this, oldest first: " + "; ".join(recent) + ". This is true; "
                "if the user mentions it, confirm it.")


def voice_extra(state) -> str:
    """The addition to a voice turn's system prompt, from the app's live state. Empty when voice is switched off: then no
    tool can run by voice. If the agent could not start, the text says that there are no abilities besides conversation."""
    if not state.settings.voice_enabled:
        return ""
    agent, notes = getattr(state, "voice_agent", None), getattr(state, "voice_notes", None)
    text = agent.capabilities if agent is not None else capability_text((), (), ())
    return text + (notes.text() if notes is not None else "")
