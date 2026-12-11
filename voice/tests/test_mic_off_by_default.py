"""Run 8 W2: the microphone (and the speaker) stay off without ``JARVIS_VOICE_ALLOW_MICROPHONE``; evidence for
``docs/SECURITY_EVIDENCE.md``. Nothing here opens a device: the openers are fakes and the libraries are blocked."""
from __future__ import annotations

import ast

import pytest

from conftest import VOICE
from voice.audio_io import MicrophoneNotAllowed, MicSource, SpeakerSink
from voice.config import VoiceConfigError, load_config

FLAG = "JARVIS_VOICE_ALLOW_MICROPHONE"


@pytest.mark.parametrize("env", [{}, {FLAG: ""}, {FLAG: " "}, {FLAG: "0"}, {FLAG: "false"}, {FLAG: "no"}, {FLAG: "off"}])
def test_the_flag_is_off_unless_it_is_set_to_yes(env):
    assert load_config(env).allow_microphone is False


@pytest.mark.parametrize("raw", ["2", "maybe", "1 1", "enabled", "y", "None"])
def test_an_unclear_flag_stops_the_daemon_instead_of_opening_the_microphone(raw):
    with pytest.raises(VoiceConfigError):
        load_config({FLAG: raw})


@pytest.mark.parametrize("value", [False, None, 0, 1, "1", "true", [True]])
def test_devices_refuse_anything_but_the_boolean_true(value):
    opened = []

    def opener(*a, **k):
        opened.append(1)
        raise AssertionError("a device was opened")
    with pytest.raises(MicrophoneNotAllowed):
        MicSource(allow_microphone=value, opener=opener)
    with pytest.raises(MicrophoneNotAllowed):
        SpeakerSink(allow_audio=value, opener=opener)
    assert opened == []


def test_devices_are_created_only_by_the_two_live_entry_points_from_the_flag():
    found = []
    for p in sorted(VOICE.rglob("*.py")):
        if "tests" in p.parts:
            continue
        for fn in ast.walk(ast.parse(p.read_text())):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("MicSource", "SpeakerSink"):
                    kw = {k.arg: ast.unparse(k.value) for k in n.keywords}
                    found.append((p.name, fn.name, n.func.id, kw))
    flag = "cfg.allow_microphone"
    assert sorted(found, key=str) == sorted([
        ("daemon.py", "main", "MicSource", {"allow_microphone": flag}),
        ("daemon.py", "main", "SpeakerSink", {"allow_audio": flag}),
        ("live_eval.py", "main", "MicSource", {"allow_microphone": flag})], key=str)
