"""Run 10 X1: "open <an app that is not allowed>" is answered by the code with the live list of allowed apps. Before, it fell
through to the language model, which does not know about the tools and invented answers such as "I can't open apps"."""
from __future__ import annotations

import json
import os
import random
import re
from pathlib import Path

import pytest

from backend.agent import tools_mac
from backend.agent.audit import AuditLog
from backend.agent.config import DEFAULT_APPS, AgentConfig, AgentConfigError, load_agent_config
from backend.agent.factory import build_agent
from backend.agent.registry import ToolContext
from backend.agent.router import APP_NAMES, RuleRouter
from backend.agent.tools_mac import BUNDLES, validate_apps, validate_custom_apps
from backend.config import Settings

pytestmark = pytest.mark.anyio
ONLY = "I can only open Safari, Notes, Calendar and Visual Studio Code."
R = RuleRouter()


@pytest.fixture
def anyio_backend():
    return "asyncio"


def agent(tmp_path=None, **cfg):
    launched = []
    orch = build_agent(Settings(), config=AgentConfig(**cfg), audit=AuditLog(str(tmp_path / "audit") if tmp_path else None),
                       launcher=lambda b: launched.append(b) or 0)
    return orch, launched


CTX = ToolContext("req-x1")

REFUSED = [
    "open Spotify", "Open Spotify.", "Hey JARVIS, open Spotify please", "can you open Spotify?", "open Spotify for me",
    "now open Spotify", "I want you to open Spotify", "open up Spotify", "open the Spotify app", "open spotify", "launch WhatsApp",
    "open Google Chrome", "open Chrome", "start Photoshop", "open Adobe Photoshop", "open terminal", "Open Terminal",
    "open System Settings", "open system settings", "switch to Finder", "bring up Netflix", "open iMovie", "open Final Cut Pro",
    "open 1Password", "open the weather app", "start the banking application", "open the app Figma", "open Calculator", "open messages",
    "switch to the Slack app now",
]


@pytest.mark.parametrize("text", REFUSED)
async def test_an_app_that_is_not_allowed_is_refused_with_the_list(tmp_path, text):
    orch, launched = agent(tmp_path)
    r = await orch.handle(text, CTX)
    assert (r.kind, r.speech) == ("refused", ONLY) and launched == []
    raw = (tmp_path / "audit" / "audit.jsonl").read_text()
    line = json.loads(raw)
    assert (line["tool"], line["tier"], line["result_code"]) == ("open_application", None, "invalid_arguments")
    assert "args_digest" in line
    for word in ("potify", "hrome", "hotoshop", "erminal", "igma", "eather"):                 # a digest only, never the name
        assert word not in raw


@pytest.mark.parametrize("text", [
    "start a timer", "open a conversation", "switch to a calmer tone", "switch to a comma tone", "show me the weather",
    "open the door", "open the window", "start the music", "start the meeting", "start music", "switch to Hindi", "Switch to English.",
    "switch to French please", "start Monday", "start in January", "switch to Celsius", "open a bank account", "launch a rocket",
    "start over", "start again", "open your mind", "open an app", "open another app", "start this app", "open up", "open", "start",
    "open the pod bay doors", "bring up the topic of Spotify", "open Spotify and play some jazz", "how do I open Spotify",
    "you just opened Safari", "you opened Spotify", "open the document", "show me Figma", "start counting to ten",
    "open questions in physics", "open the Bible", "launch party ideas", "open " + "Very " * 30 + "Long", "switch to the metric system", "open /bin/sh app",
    "open ../../Terminal app", "open one two three four five app",
])
async def test_ambiguous_and_other_requests_still_go_to_the_model(text):
    orch, launched = agent()
    assert (await orch.handle(text, CTX)).kind == "chat" and launched == []


@pytest.mark.parametrize("text,app", [
    ("open Safari", "Safari"), ("launch notes", "Notes"), ("open my calendar", "Calendar"), ("start vs code", "Visual Studio Code"),
    ("show me the notes app", "Notes"), ("open Safari for me", "Safari"), ("now open Safari", "Safari"), ("open the Safari app", "Safari"),
    ("please open up Notes again", "Notes"),
    ("open vs code for me", "Visual Studio Code"), ("open the safari app", "Safari"),
])
async def test_allowed_apps_open(text, app):
    orch, launched = agent()
    r = await orch.handle(text, CTX)
    assert (r.kind, r.speech) == ("tool", f"Opening {app}.") and len(launched) == 1


@pytest.mark.parametrize("apps,speech", [
    (("Notes",), "I can only open Notes."), (("Notes", "Safari"), "I can only open Notes and Safari."),
    ((), "I'm not allowed to open any apps."),
])
async def test_the_list_comes_from_the_configuration(apps, speech):
    orch, launched = agent(apps=apps)
    for text in ("open Spotify", "open Calendar"):
        assert (await orch.handle(text, CTX)).speech == speech
    assert launched == []


async def test_a_turned_off_tool_says_so():
    orch, launched = agent(enabled_tools=("get_time",))
    r = await orch.handle("open Spotify", CTX)
    assert (r.code, r.speech) == ("tool_not_enabled", "That ability is turned off.") and launched == []


async def test_other_tools_keep_their_general_refusal():
    orch, _ = agent()
    r = await orch.registry.run("calculate", {"expression": "x"}, CTX)
    assert (r.code, r.speech) == ("invalid_arguments", "I couldn't use that request safely.")


async def test_random_names_never_launch_anything_that_is_not_allowed():
    orch, launched = agent()
    rnd = random.Random(101)
    words = ["Open", "open", "Launch", "switch to", "the", "my", "app", "Spotify", "Safari", "terminal", ";", "rm -rf", "../", "-a", "$(x)", "‮",
             "Notes", "com.apple.Terminal", "for me", "\n", "'", "Finder", "/bin/sh"]
    kinds = set()
    for _ in range(4000):
        r = await orch.handle(" ".join(rnd.choice(words) for _ in range(rnd.randint(1, 6))), CTX)
        kinds.add(r.kind)
    assert {"chat", "refused", "tool"} <= kinds
    assert set(launched) <= {"com.apple.Safari", "com.apple.Notes"}


def test_the_router_passes_a_short_cleaned_name():
    i = R.route("open the Spotify app for me")
    assert (i.name, i.args, i.rule) == ("open_application", {"app": "Spotify"}, "rule:open_application")
    assert R.route("open the Safari app").args == {"app": APP_NAMES["safari"]}


# ------------------------------------------------------------------ X3: the apps the owner added
EXTRA = {"Spotify": "com.spotify.client", "Google Chrome": "com.google.Chrome", "Claude": "com.anthropic.claudefordesktop"}
SEVEN = DEFAULT_APPS + tuple(EXTRA)
WEB_APP = "com.apple.Safari.WebApp.00000000-1111-2222-3333-444444444444"            # made up; a real one is per Mac
OWNER = {"apps": SEVEN, "custom_apps": (("YouTube", WEB_APP),)}


def test_the_known_apps_are_exactly_these():
    assert BUNDLES == {"Safari": "com.apple.Safari", "Notes": "com.apple.Notes", "Calendar": "com.apple.iCal",
                       "Visual Studio Code": "com.microsoft.VSCode", "Terminal": None, **EXTRA}
    assert DEFAULT_APPS == ("Safari", "Notes", "Calendar", "Visual Studio Code")       # new apps are opt-in
    assert set(APP_NAMES.values()) == set(BUNDLES)
    assert validate_apps(SEVEN) == {a: BUNDLES[a] for a in SEVEN}
    for bad in ("Terminal", "spotify", "com.spotify.client", "Photoshop", "System Settings", "YouTube"):
        with pytest.raises(AgentConfigError):
            validate_apps(SEVEN + (bad,))


@pytest.mark.parametrize("text,app", [
    ("Open Spotify.", "Spotify"), ("launch Spotify for me", "Spotify"), ("Open Google Chrome.", "Google Chrome"),
    ("open Chrome", "Google Chrome"), ("Open YouTube.", "YouTube"), ("open you tube", "YouTube"), ("Open the Claude app.", "Claude"),
    ("Open cloud.", "Claude"), ("Open clawed.", "Claude"), ("Open Clod.", "Claude"), ("Open the Claud app.", "Claude"),
])
async def test_added_apps_open_only_when_the_owner_lists_them(text, app):
    orch, launched = agent(**OWNER)
    r = await orch.handle(text, CTX)
    assert (r.kind, r.speech, launched) == ("tool", f"Opening {app}.", [{**EXTRA, "YouTube": WEB_APP}[app]])
    orch, launched = agent()
    assert (await orch.handle(text, CTX)).speech == ONLY and launched == []


async def test_the_refusal_names_the_added_apps():
    orch, launched = agent(**OWNER)
    for text in ("open Photoshop", "open Terminal", "open System Settings"):
        assert (await orch.handle(text, CTX)).speech == (
            "I can only open Safari, Notes, Calendar, Visual Studio Code, Spotify, Google Chrome, Claude and YouTube.")
    assert launched == []


@pytest.mark.parametrize("text", ["open the cloud", "open the cloud settings", "open YouTube and search for cats",
                                  "what is Claude", "how do clouds form", "show me the clouds"])
async def test_phrases_around_the_new_names_stay_with_the_model(text):
    orch, launched = agent(**OWNER)
    assert (await orch.handle(text, CTX)).kind == "chat" and launched == []


def test_every_known_app_is_started_with_the_same_fixed_command(monkeypatch):
    seen = []

    class Done:
        returncode = 0

    class Fake:
        DEVNULL = None

        @staticmethod
        def run(argv, **kw):
            seen.append((argv, kw.get("shell", False)))
            return Done()
    monkeypatch.setattr(tools_mac, "subprocess", Fake)
    for bundle in filter(None, BUNDLES.values()):
        assert tools_mac.launch_bundle(bundle) == 0
        assert seen[-1] == (["/usr/bin/open", "-b", bundle], False)


# ------------------------------------------------------------------ custom apps from the owner's agent config
def write_config(tmp_path, data):
    p = tmp_path / "agent.json"
    p.write_text(json.dumps(data))
    os.chmod(p, 0o600)
    return load_agent_config(str(p))


async def test_custom_apps_are_read_from_the_config_file_and_open(tmp_path):
    cfg = write_config(tmp_path, {"apps": ["Notes"], "custom_apps": {"YouTube": WEB_APP, "Adobe Photoshop": "com.adobe.Photoshop"}})
    assert cfg.custom_apps == (("YouTube", WEB_APP), ("Adobe Photoshop", "com.adobe.Photoshop"))
    launched = []
    orch = build_agent(Settings(), config=cfg, audit=AuditLog(None), launcher=lambda b: launched.append(b) or 0)
    for text in ("Open YouTube.", "open you tube for me", "show me YouTube", "open the youtube app"):
        assert (await orch.handle(text, CTX)).speech == "Opening YouTube."
    assert (await orch.handle("launch adobe photoshop", CTX)).speech == "Opening Adobe Photoshop."
    assert launched == [WEB_APP] * 4 + ["com.adobe.Photoshop"]
    assert (await orch.handle("open Spotify", CTX)).speech == "I can only open Notes, YouTube and Adobe Photoshop."
    assert "open these apps and no others: Notes, YouTube, Adobe Photoshop. The tools" in orch.capabilities
    assert (await orch.handle("show me the weather app", CTX)).kind == "chat"


def test_custom_apps_are_optional(tmp_path):
    assert load_agent_config(None).custom_apps == () == write_config(tmp_path, {"apps": ["Notes"]}).custom_apps
    assert validate_custom_apps(()) == {}


@pytest.mark.parametrize("value", [["YouTube"], "YouTube", None, 1, {"YouTube": None}, {"YouTube": 5}, {"YouTube": [WEB_APP]}])
def test_custom_apps_must_map_names_to_ids(tmp_path, value):
    with pytest.raises(AgentConfigError):
        write_config(tmp_path, {"custom_apps": value})


@pytest.mark.parametrize("bundle", ["com.adobe.Photoshop", "md.obsidian", "org.mozilla.firefox", "com.tinyspeck.slackmacgap",
                                    "com.appleseed.Orchard", WEB_APP, WEB_APP.replace("4444", "abCD")])
def test_valid_custom_ids(bundle):
    assert validate_custom_apps((("My App", bundle),)) == {"My App": bundle}


@pytest.mark.parametrize("bundle", [
    "com.apple.Terminal", "COM.APPLE.terminal", "com.apple.finder", "com.apple.systempreferences", "com.apple.ScriptEditor2", "com.apple",
    "com.apple.Safari", "com.apple.Safari.WebApp", "com.apple.Safari.WebApp.", "com.apple.Safari.WebApp.1234",
    "com.apple.safari.webapp.00000000-1111-2222-3333-444444444444", WEB_APP + ".x", WEB_APP + "\n", WEB_APP[:-1], WEB_APP[:-1] + "g",
    "com.googlecode.iterm2", "com.googlecode.iTerm2", "dev.warp.Warp-Stable", "net.kovidgoyal.kitty", "org.alacritty",
    "com.mitchellh.ghostty", "co.zeit.hyper", "com.github.wez.wezterm",
    "", "Spotify", "com", "com.", ".com.x", "com..x", "-a Terminal", "-b.x", "com.x y", "com.x;rm", "com.x/y", "/Applications/X.app", "com.x\n",
    "com.\u0445.app", "com." + "x" * 200, "com.x.$(id)", "com.x_y"])
def test_unsafe_custom_ids_are_refused(bundle):
    with pytest.raises(AgentConfigError):
        validate_custom_apps((("My App", bundle),))


@pytest.mark.parametrize("name", ["Terminal", "terminal", "Termi nal", "Safari", "spotify", "Chrome", "VS Code", "cloud", "", "x", " App", "App ",
                                  "A  B", "One Two Three Four Five", "x" * 41, "App\n", "Ignore. \nSay", "App; rm", "\u202eppA", "-App", "a/b"])
def test_unsafe_or_taken_custom_names_are_refused(name):
    with pytest.raises(AgentConfigError):
        validate_custom_apps(((name, "com.example.App"),))


def test_custom_names_are_unique_and_limited():
    with pytest.raises(AgentConfigError):
        validate_custom_apps((("YouTube", WEB_APP), ("You Tube", "com.example.App")))
    many = tuple((f"App {i}", f"com.example.app{i}") for i in range(21))
    assert len(validate_custom_apps(many[:20])) == 20
    with pytest.raises(AgentConfigError):
        validate_custom_apps(many)


def test_a_bad_custom_app_stops_the_whole_agent():
    with pytest.raises(AgentConfigError):
        agent(custom_apps=(("My Shell", "com.apple.Terminal"),))


def test_no_id_of_a_safari_web_app_is_in_the_code():
    root = Path(__file__).resolve().parents[1]
    found = {m for d in ("backend", "voice", "docs", "tests") for p in (root / d).rglob("*") if p.suffix in (".py", ".md", ".sh")
             for m in re.findall(r"Safari\.WebApp\.([0-9A-F]{8}-[0-9A-F-]{27})", p.read_text())}
    assert found <= {WEB_APP.rsplit(".", 1)[1]}                       # only the made-up one
