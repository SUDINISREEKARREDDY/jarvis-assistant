"""Run 8 W4: one-word replies with voices for which the int8 Kokoro model returns NaN audio."""
from __future__ import annotations

import numpy as np
import pytest

from voice.tts import RETRY_SPEEDS, KokoroTTS

GOOD = np.full(2400, 0.1, dtype=np.float32)


class FakeKokoro:
    """Each answer is an array, or an exception to raise."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def create(self, text, *, voice, speed, lang):
        self.calls.append((text, voice, round(speed, 3), lang))
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a, 24000


def tts(*answers):
    t = KokoroTTS.__new__(KokoroTTS)
    t._k, t.voice, t.speed = FakeKokoro(*answers), "af_alloy", 1.0
    return t


def test_a_normal_sentence_is_synthesised_once_and_unchanged():
    t = tts(GOOD)
    pcm, sr = t.synth("Yes.")
    assert sr == 24000 and pcm.dtype == np.float32 and np.array_equal(pcm, GOOD)
    assert t._k.calls == [("Yes.", "af_alloy", 1.0, "en-us")]


@pytest.mark.parametrize("bad", [ValueError("zero-size array"), np.full(100, np.nan, dtype=np.float32),
                                 np.array([0.1, np.nan, np.inf], dtype=np.float32), np.zeros(0, dtype=np.float32)])
def test_unusable_audio_is_tried_again_slower_with_the_same_words(bad):
    t = tts(bad, GOOD)
    assert np.array_equal(t.synth("Yes.")[0], GOOD)
    t2 = tts(bad, bad, bad, GOOD)
    assert np.array_equal(t2.synth("Yes.")[0], GOOD)
    assert {c[0] for c in t._k.calls + t2._k.calls} == {"Yes."}
    assert [c[2] for c in t2._k.calls] == list(RETRY_SPEEDS) and sorted(RETRY_SPEEDS, reverse=True) == list(RETRY_SPEEDS)


def test_if_nothing_works_the_error_does_not_hold_the_sentence():
    t = tts(*[ValueError("x")] * len(RETRY_SPEEDS))
    with pytest.raises(RuntimeError) as e:
        t.synth("PELICAN")
    assert "PELICAN" not in str(e.value) and len(t._k.calls) == len(RETRY_SPEEDS)


def test_other_errors_are_not_hidden():
    with pytest.raises(OSError):
        tts(OSError("disk")).synth("Yes.")
