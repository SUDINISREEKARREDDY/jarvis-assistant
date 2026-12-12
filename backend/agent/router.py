"""Rules-first intent routing (plan §4.4). Deterministic; never depends on the LLM.

Order: control words win over everything, then fixed tool intents, else "chat". Whole-utterance matches
only (after removing a leading "hey JARVIS"/"JARVIS," and a trailing "please"/punctuation), so a sentence
that merely contains "time" is never a tool call.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Pattern, Sequence, Tuple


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
             "vscode": "Visual Studio Code", "code editor": "Visual Studio Code", "terminal": "Terminal",
             "spotify": "Spotify", "google chrome": "Google Chrome", "chrome": "Google Chrome",
             # "open Claude" was written as "cloud", "clawed" and "Clod" by the speech recogniser (Run 10 check)
             "claude": "Claude", "claud": "Claude", "clod": "Claude", "clawed": "Claude", "cloud": "Claude"}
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


# Run 8 (W1): rules for the three Tier 0 local tools. Appended to backend/agent/router.py before the Tier 1 rules.
# Spoken arithmetic words become operators; the tool's schema and parser decide whether the result is arithmetic.
_ARITH_WORDS = [
    (r"\bmultiplied by\b", "*"), (r"\btimes\b", "*"), (r"\bdivided by\b", "/"), (r"\bover\b", "/"),
    (r"\bplus\b", "+"), (r"\bminus\b", "-"), (r"\bto the power of\b", "**"), (r"\bmod(?:ulo)?\b", "%"),
    (r"\bsquared\b", "**2"), (r"\bcubed\b", "**3"), (r"[x×]", "*"), (r"÷", "/"), (r"\^", "**"),
]
_EXPR = (r"(?P<expr>[0-9(](?:[0-9 ().,+\-*/%^x×÷]|times|plus|minus|divided by|multiplied by|over|to the power of"
         r"|modulo|mod|squared|cubed){0,150}?)")             # digits, operators and operator words only


def _arith_args(m: re.Match) -> Dict[str, Any]:
    e = m.group("expr").lower()
    e = re.sub(r"(?<=\d),(?=\d{3}\b)", "", e)                    # 1,000 -> 1000
    for pat, op in _ARITH_WORDS:
        e = re.sub(pat, f" {op} ", e)
    return {"expression": " ".join(e.split())}


def _has_operator(text: str) -> bool:
    return bool(re.search(r"\d\s*(?:[-+*/%^x×÷]|times|plus|minus|divided by|multiplied by|over|to the power of"
                          r"|mod(?:ulo)?|squared|cubed)", text, re.I))


# spoken unit words -> the convert_units enum (singular, plural, British and American spellings, abbreviations)
_UNIT_SPELLINGS = {
    "millimetre": ["millimetre", "millimetres", "millimeter", "millimeters", "mm"],
    "centimetre": ["centimetre", "centimetres", "centimeter", "centimeters", "cm"],
    "metre": ["metre", "metres", "meter", "meters", "m"],
    "kilometre": ["kilometre", "kilometres", "kilometer", "kilometers", "km", "kms"],
    "inch": ["inch", "inches"], "foot": ["foot", "feet", "ft"], "yard": ["yard", "yards", "yd"],
    "mile": ["mile", "miles"],
    "milligram": ["milligram", "milligrams", "mg"], "gram": ["gram", "grams", "g"],
    "kilogram": ["kilogram", "kilograms", "kilo", "kilos", "kg", "kgs"],
    "tonne": ["tonne", "tonnes", "metric ton", "metric tons"], "ounce": ["ounce", "ounces", "oz"],
    "pound": ["pound", "pounds", "lb", "lbs"], "stone": ["stone", "stones"],
    "millilitre": ["millilitre", "millilitres", "milliliter", "milliliters", "ml"],
    "litre": ["litre", "litres", "liter", "liters"],
    "teaspoon": ["teaspoon", "teaspoons", "tsp"], "tablespoon": ["tablespoon", "tablespoons", "tbsp"],
    "cup": ["cup", "cups"], "fluid_ounce": ["fluid ounce", "fluid ounces", "fl oz"],
    "us_gallon": ["gallon", "gallons", "us gallon", "us gallons"],
    "imperial_gallon": ["imperial gallon", "imperial gallons", "uk gallon", "uk gallons"],
    "metre_per_second": ["metre per second", "metres per second", "meter per second", "meters per second", "m/s"],
    "kilometre_per_hour": ["kilometre per hour", "kilometres per hour", "kilometer per hour", "kilometers per hour",
                           "km/h", "kph"],
    "mile_per_hour": ["mile per hour", "miles per hour", "mph"], "knot": ["knot", "knots"],
    "celsius": ["celsius", "degree celsius", "degrees celsius", "centigrade"],
    "fahrenheit": ["fahrenheit", "degree fahrenheit", "degrees fahrenheit"], "kelvin": ["kelvin", "kelvins"],
}
UNIT_WORDS: Dict[str, str] = {w: canon for canon, words in _UNIT_SPELLINGS.items() for w in words}
_UNIT_ALT = "|".join(sorted((re.escape(u) for u in UNIT_WORDS), key=len, reverse=True))
_NUM = r"(?P<value>-?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,6})?|-?[0-9]{1,12}(?:\.[0-9]{1,6})?)"


def _convert_args(m: re.Match) -> Dict[str, Any]:
    return {"value": m.group("value").replace(",", ""), "from_unit": UNIT_WORDS[m.group("src").lower()],
            "to_unit": UNIT_WORDS[m.group("dst").lower()]}


rule(r"(?:what(?:'s| is) (?:the )?(?:date and time|time and date)(?: now| right now| today)?"
     r"|(?:the )?(?:date and time|time and date)|what day and time is it|tell me the date and time"
     r"|what time ?zone (?:am i in|is this|are we in)|what(?:'s| is) (?:my|the|our) (?:local )?time ?zone"
     r"|which time ?zone (?:am i in|is this|are we in))", "get_datetime")
rule(rf"(?:convert |change )?{_NUM} (?P<src>{_UNIT_ALT}) (?:to|in|into|in to) (?P<dst>{_UNIT_ALT})",
     "convert_units", _convert_args)
rule(rf"(?:what(?:'s| is) |how much is |how many is )?{_NUM} (?P<src>{_UNIT_ALT}) in (?P<dst>{_UNIT_ALT})",
     "convert_units", _convert_args)
rule(rf"how many (?P<dst>{_UNIT_ALT}) (?:are|is) (?:there )?in {_NUM} (?P<src>{_UNIT_ALT})",
     "convert_units", _convert_args)
_OPWORD = (r"(?:[-+*/%^x×÷]|\btimes\b|\bplus\b|\bminus\b|\bdivided by\b|\bmultiplied by\b|\bover\b"
           r"|\bto the power of\b|\bmod(?:ulo)?\b|\bsquared\b|\bcubed\b)")
rule(rf"(?:what(?:'s| is)|calculate|compute|work out|how much is|what do you get for) (?=[^a-z]*\d.*{_OPWORD}){_EXPR}",
     "calculate", _arith_args)


rule(rf"(?:open|launch|start|bring up|switch to|show me) (?:the app |the application )?(?P<app>{_APP_ALT})(?: app)?",
     "open_application", lambda m: {"app": APP_NAMES[m.group("app").lower()]})
rule(rf"(?:search|look in|look through) {_ROOT} for (?:(?P<kind>documents|docs|files|pdfs|images|pictures|photos)"
     r" (?:about|named|called|matching) )?(?P<q>.{1,100})", "search_approved_folder", _search_args)
rule(rf"find (?:(?P<kind>documents|docs|files|pdfs|images|pictures|photos) (?:about|named|called|matching) )?"
     rf"(?P<q>.{{1,100}}?) in {_ROOT}", "search_approved_folder", _search_args)
rule(rf"read(?: me)? (?:the )?(?:file |document |note )?(?P<path>[^\s/][^\x00]{{0,299}}?\.(?:txt|md)) (?:from|in) {_ROOT}",
     "read_approved_document", lambda m: {"root": m.group("root"), "path": m.group("path")})


# Run 8 (W4 finding): the speech recogniser often writes numbers as words ("seventeen times twenty-three"). Only when no
# rule matched are whole, unambiguous number phrases turned into digits, and then ONLY the two arithmetic tools are tried.
_ONE = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
_TEEN = ["ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_SMALL = {**{w: i for i, w in enumerate(_ONE + _TEEN)}, **{w: 20 + 10 * i for i, w in enumerate(_TENS)}}
_SCALE = {"million": 10 ** 6, "thousand": 1000}
_GAP, _DIG = r"(?:-| +)", "(?:" + "|".join(_ONE[1:]) + ")"
_SUB = rf"(?:(?:{'|'.join(_TENS)})(?:{_GAP}{_DIG})?|{'|'.join(_TEEN)}|{_DIG})"                     # 1 to 99
_GROUP = rf"(?:(?:a|{_DIG}){_GAP}hundred(?:{_GAP}(?:and{_GAP})?{_SUB})?|{_SUB})"                    # 1 to 999
_WHOLE = re.compile(rf"(?:zero|(?:(?:a|{_GROUP}){_GAP}million(?:{_GAP}(?:and{_GAP})?(?={_GROUP})|$))?"
                    rf"(?:(?:a|{_GROUP}){_GAP}thousand(?:{_GAP}(?:and{_GAP})?(?={_GROUP})|$))?(?:{_GROUP})?)")
_NUMBER_WORD = "|".join([*_SMALL, "hundred", "thousand", "million"])
_NUMBER_RUN = re.compile(rf"\b(?:a{_GAP}(?=hundred|thousand|million))?(?:{_NUMBER_WORD})\b"
                         rf"(?:{_GAP}(?:and{_GAP})?(?:a{_GAP}(?=hundred|thousand))?(?:{_NUMBER_WORD})\b)*"
                         rf"(?:{_GAP}point(?:{_GAP}(?:{'|'.join(_ONE)})\b)+)?", re.I)
_SPOKEN_NUMBER_TOOLS = ("convert_units", "calculate")


def _digits(m: re.Match) -> str:
    """The number in digits, or the words unchanged if they are not exactly one number ("seventeen twenty two")."""
    whole, _, fraction = re.sub(r"[- ]+", " ", m.group(0).lower()).partition(" point ")
    if not _WHOLE.fullmatch(whole):
        return m.group(0)
    total = part = 0
    for w in whole.split():
        if w in _SCALE:
            total, part = total + (part or 1) * _SCALE[w], 0
        elif w == "hundred":
            part = (part or 1) * 100
        elif w not in ("a", "and"):
            part += _SMALL[w]
    return str(total + part) + ("." + "".join(str(_SMALL[w]) for w in fraction.split()) if fraction else "")


def spoken_numbers(text: str) -> str:
    return _NUMBER_RUN.sub(_digits, text)


# Run 10 (X1): "open <something that looks like an app>" never falls through to the language model, which does not know
# the tools and used to invent an answer. An allowed app opens; any other name reaches the tool's strict allowlist, which
# refuses it and names the allowed apps. Anything ambiguous ("start a timer", "switch to Hindi") stays a chat turn.
_APP_REQUEST = re.compile(r"(?:(?:and|now|then|also|just|please|i want you to|i'd like you to|try to) )*"
                          r"(?P<verb>open(?: up)?|launch|start(?: up)?|switch to|bring up|show me) (?P<name>[^\n]{1,60})", re.I)
_APP_TAIL = re.compile(r"(?:[ ,]+(?:for me|right now|now|again|instead|too|as well|please))+$", re.I)
_APP_WORD = re.compile(r"(?:the )?(?:app|application) (?P<a>.+)|(?:the |my )?(?P<b>.+) (?:app|application)", re.I)
_APP_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.&+'-]*(?: [A-Za-z0-9.&+'-]+){0,3}")
_CAPITAL = re.compile(r"(?:[A-Z0-9]|[ie][A-Z])[A-Za-z0-9.&+'-]*")               # Spotify, 1Password, iMovie
_NOT_A_NAME = frozenset("a an any another some this that these those your our his her their every which what no".split())
# Recognised without a capital letter (the speech recogniser writes "Open terminal.").
_KNOWN_APPS = frozenset("""spotify|youtube|you tube|youtube music|chrome|google chrome|firefox|brave|microsoft edge|opera|photoshop|adobe photoshop
illustrator|lightroom|premiere|figma|canva|blender|slack|discord|zoom|microsoft teams|skype|whatsapp|telegram|messenger|instagram
facebook|tiktok|twitter|netflix|prime video|vlc|itunes|imovie|garageband|xcode|pycharm|android studio|docker|postman|notion|obsidian
evernote|outlook|microsoft word|excel|microsoft excel|powerpoint|onenote|keynote|facetime|apple music|calculator|finder|terminal|iterm
activity monitor|system settings|system preferences|app store|chatgpt|claude|steam|minecraft|gmail|google maps|apple maps
""".replace("\n", "|").strip("|").split("|"))
# App names that are also everyday words: only right after "open" or "launch", without an article.
_KNOWN_WORDS = frozenset("music mail messages photos maps reminders contacts settings word pages numbers podcasts preview teams".split())
# Capitalised words that are not apps: "switch to Hindi", "start Monday".
_NOT_APPS = frozenset("""monday tuesday wednesday thursday friday saturday sunday january february march april may june july august
september october november december christmas easter diwali english hindi telugu tamil kannada malayalam marathi bengali gujarati
punjabi urdu sanskrit french german spanish italian portuguese dutch russian chinese mandarin cantonese japanese korean arabic turkish
polish swedish greek latin hebrew british american celsius fahrenheit kelvin i i'm over up here there now again""".split())


def app_key(name: str) -> str:
    """How app names are compared: without case and spaces, so "You Tube" is "YouTube"."""
    return "".join(name.lower().split())


def _app_request(t: str, custom: Mapping[str, str]) -> Optional[str]:
    """The app name if ``t`` asks to open something that looks like an app, else None. ``custom``: key -> configured name."""
    m = _APP_REQUEST.fullmatch(t)
    if not m:
        return None
    name = _APP_TAIL.sub("", m.group("name")).strip()
    said_app = _APP_WORD.fullmatch(name)
    if said_app:
        name = said_app.group("a") or said_app.group("b")
    if app_key(name) in custom:
        return custom[app_key(name)]
    if m.group("verb").lower() == "show me":              # for the owner's own apps only: "show me the weather"
        return None
    words, low = name.split(), name.lower()
    if not words or words[0].lower() in _NOT_A_NAME:
        return None
    if low in APP_NAMES:
        return APP_NAMES[low]
    if not _APP_SHAPE.fullmatch(name):
        return None
    if said_app or low in _KNOWN_APPS or (low in _KNOWN_WORDS and m.group("verb").lower() in ("open", "launch")):
        return name
    if all(_CAPITAL.fullmatch(w) for w in words) and not any(w.lower() in _NOT_APPS for w in words):
        return name
    return None


class RuleRouter:
    def __init__(self, custom_apps: Sequence[str] = ()) -> None:
        self._custom = {app_key(n): n for n in custom_apps}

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
        app = _app_request(t, self._custom)
        if app is not None:
            return Intent("tool", "open_application", {"app": app}, rule="rule:open_application")
        digits = spoken_numbers(t)
        for variant in (digits, re.sub(r"\bminus (?=\d)", "-", digits, flags=re.I)):
            if variant == t:
                continue
            for pat, tool, args in TOOL_RULES:
                m = pat.fullmatch(variant) if tool in _SPOKEN_NUMBER_TOOLS else None
                if m:
                    return Intent("tool", tool, args(m), rule=f"rule:{tool}")
        return Intent("chat", rule="none")
