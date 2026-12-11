"""Run 8 W3 (found by the soak): a failing speech engine or speaker never ends the daemon or leaves it stuck."""
from __future__ import annotations

import logging

import pytest

from daemon_fakes import silence, speech, wake_frames
from test_daemon import Rig
from voice.daemon import LATENCIES_MAX
from voice.state import HISTORY_MAX, State

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def failing(times=1, then=None):
    left = [times]

    def f(*a, **k):
        if left[0] > 0:
            left[0] -= 1
            raise RuntimeError("engine failed: what is PELICAN")
        return then(*a, **k)
    return f


async def later(r, seconds=12.0):
    await r.feed(silence(seconds))
    await r.settle()


async def test_a_transcription_error_is_not_caught_and_the_daemon_goes_on(caplog):
    r = Rig()
    await r.enable()
    real = r.stt.transcribe
    r.stt.transcribe = failing(1, real)
    with caplog.at_level(logging.DEBUG, logger="jarvis.voice"):
        await r.feed(wake_frames() + silence(0.3) + speech(1.0) + silence(1.0))      # must not raise
    assert r.state == State.STANDBY and r.d.counters["not_caught"] == 1 and r.client.names() == []
    assert "RuntimeError" in caplog.text and "PELICAN" not in caplog.text
    await r.say("what is two plus two")
    await r.settle()
    assert r.tts.spoken[-1] == "OK." and r.d.counters["turns"] == 1


@pytest.mark.parametrize("part", ["synth", "play"])
@pytest.mark.parametrize("times", [1, 99])
async def test_a_speech_output_error_ends_the_reply_and_returns_to_standby(part, times, caplog):
    r = Rig()
    await r.enable()
    await r.feed(wake_frames() + silence(0.3))                                       # the chime still works
    target = r.tts if part == "synth" else r.sink
    setattr(target, part, failing(times, getattr(target, part)))
    r.client.reply("One. ", "Two. ", "Three.")
    r.stt.push("what is two plus two")
    with caplog.at_level(logging.DEBUG, logger="jarvis.voice"):
        await r.feed(speech(1.0) + silence(1.0))
        await r.settle()
        assert r.state == State.ERROR and r.d.counters["errors"] == 1
        await later(r)
    assert r.state == State.STANDBY and "PELICAN" not in caplog.text
    assert r.client.names()[-1] == "cancel"                                          # an unheard reply is not kept


async def test_a_failure_while_asking_to_save_is_a_no():
    r = Rig()
    await r.enable()
    await r.say("what is two plus two")
    await r.settle()
    r.tts.synth = failing(99)
    await r.say("goodbye", wake=False)
    await r.settle()
    assert r.client.decisions() == [False] and r.d.session_id is None
    await later(r)
    assert r.state == State.STANDBY


async def test_a_failing_speaker_never_blocks_stop_or_the_save_decision():
    r = Rig()
    await r.enable()
    await r.say("what is two plus two")
    await r.settle()
    await r.say("goodbye", wake=False)
    await r.settle()
    assert r.state == State.AWAITING_CONFIRMATION
    r.tts.synth = failing(99)                                                        # "Saved." cannot be spoken
    await r.say("yes", wake=False)
    await r.settle()
    assert r.client.decisions() == [True] and r.state == State.STANDBY
    await r.d.control("stop_listening", "ui")
    assert r.state == State.MUTED


async def test_a_chime_that_cannot_be_played_does_not_stop_listening():
    r = Rig()
    await r.enable()
    r.sink.play = failing(1, r.sink.play)
    await r.say("what is two plus two")
    await r.settle()
    assert r.tts.spoken[-1] == "OK." and r.d.counters["turns"] == 1


async def test_diagnostic_lists_stay_bounded_however_long_the_daemon_runs():
    r = Rig()
    await r.enable()
    r.d.latencies.extend({"end_of_speech_to_first_audio_s": -1.0} for _ in range(LATENCIES_MAX))
    for _ in range(HISTORY_MAX):
        await r.d.control("stop_listening", "ui")
        await r.d.control("resume", "ui")
    assert len(r.d.sm.history) == HISTORY_MAX and r.d.sm.history[-1].target == State.STANDBY
    await r.say("what is two plus two")
    await r.settle()
    assert len(r.d.latencies) == LATENCIES_MAX and r.d.latencies[-1]["end_of_speech_to_first_audio_s"] >= 0
