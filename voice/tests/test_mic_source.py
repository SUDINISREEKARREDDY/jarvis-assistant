"""Run 5 R4: MicSource with an INJECTED fake stream opener — no device, no audio library, no permission prompt.

Covers frame sizing, mono mixing, resampling to 16 kHz int16, overflow (bounded queue, new frames dropped),
Stop closing the stream and waking a blocked reader within 200 ms (MEASURED with the fake), and no audio kept
after close."""
from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from voice.audio_io import FRAME_SAMPLES, SAMPLE_RATE, MicSource


class FakeStream:
    def __init__(self):
        self.started = self.stopped = self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


class FakeOpener:
    def __init__(self, rate=48000, channels=2):
        self.rate, self.channels = rate, channels
        self.stream = FakeStream()
        self.callback = None
        self.calls = 0

    def __call__(self, callback):
        self.calls += 1
        self.callback = callback
        return self.stream, self.rate, self.channels

    def push(self, block):
        self.callback(block)


def mic(**kw):
    op = FakeOpener(**{k: kw.pop(k) for k in ("rate", "channels") if k in kw})
    m = MicSource(allow_microphone=True, opener=op, **kw)
    m.open()
    return m, op


def blocks(seconds, rate=48000, channels=2, block_s=0.02, fn=None, dtype=np.float32):
    n = int(rate * block_s)
    total = int(rate * seconds)
    t = np.arange(total) / rate
    mono = fn(t) if fn is not None else np.full(total, 0.25)
    data = np.repeat(mono[:, None], channels, axis=1).astype(np.float32)
    if dtype == np.int16:
        data = (data * 32767).astype(np.int16)
    return [data[i:i + n] for i in range(0, total, n)]


def drain(m):
    out = []
    while m.queued:
        out.append(m.read())
    return out


def test_open_starts_the_injected_stream_once():
    m, op = mic()
    assert m.is_open and op.stream.started and op.calls == 1
    m.open()
    assert op.calls == 1
    m.close()


def test_frames_are_80ms_16khz_mono_int16():
    m, op = mic(rate=48000, channels=2)
    for b in blocks(1.0):
        op.push(b)
    frames = drain(m)
    assert len(frames) == SAMPLE_RATE // FRAME_SAMPLES                   # 12 whole frames from 1 s
    assert all(f.dtype == np.int16 and f.shape == (FRAME_SAMPLES,) for f in frames)
    assert abs(int(frames[3][100]) - int(0.25 * 32767)) <= 2
    m.close()


def test_resampling_keeps_the_pitch():
    m, op = mic(rate=44100, channels=1)
    for b in blocks(1.0, rate=44100, channels=1, fn=lambda t: 0.5 * np.sin(2 * np.pi * 440 * t)):
        op.push(b)
    x = np.concatenate(drain(m)).astype(np.float32)
    spectrum = np.abs(np.fft.rfft(x))
    peak_hz = np.argmax(spectrum) * SAMPLE_RATE / x.size
    assert abs(peak_hz - 440) < 5
    m.close()


def test_stereo_is_mixed_to_mono_and_int16_input_works():
    m, op = mic(rate=16000, channels=2)
    block = np.zeros((FRAME_SAMPLES, 2), dtype=np.float32)
    block[:, 0], block[:, 1] = 0.5, -0.5
    op.push(block)
    assert np.abs(m.read()).max() == 0
    op.push((np.full((FRAME_SAMPLES, 2), 0.5) * 32767).astype(np.int16))
    assert abs(int(m.read()[0]) - 16383) <= 2
    m.close()


def test_overflow_drops_new_frames_and_never_grows():
    m, op = mic(rate=16000, channels=1, queue_frames=4)
    for i in range(10):
        op.push(np.full((FRAME_SAMPLES, 1), (i + 1) / 100, dtype=np.float32))
    assert m.queued == 4 and m.dropped == 6
    firsts = [int(f[0]) for f in drain(m)]
    assert all(abs(f - (k + 1) * 327.67) <= 1 for k, f in enumerate(firsts)), firsts   # the OLDEST four kept
    m.close()


def test_stop_closes_the_stream_and_wakes_a_blocked_reader_within_200ms():
    m, op = mic()
    got = {}

    def reader():
        got["frame"] = m.read()                                    # blocks: no audio arrives
        got["t"] = time.perf_counter()

    th = threading.Thread(target=reader)
    th.start()
    time.sleep(0.1)
    t0 = time.perf_counter()
    m.close()
    th.join(1.0)
    elapsed = got["t"] - t0
    assert not th.is_alive() and got["frame"] is None and elapsed < 0.2, elapsed
    assert op.stream.stopped and op.stream.closed and not m.is_open


def test_no_audio_is_retained_after_close():
    m, op = mic(rate=16000, channels=1)
    for b in blocks(0.5, rate=16000, channels=1):
        op.push(b)
    op.push(np.ones((100, 1), dtype=np.float32))                   # leaves a partial frame pending
    assert m.queued > 0 and m._pending.size > 0
    m.close()
    assert m.queued == 0 and m._pending.size == 0 and m.read() is None
    op.push(np.ones((FRAME_SAMPLES * 3, 1), dtype=np.float32))     # a late block after close is ignored
    assert m.queued == 0 and m._pending.size == 0


def test_an_opener_failure_leaves_nothing_open():
    def broken(callback):
        raise OSError("no input device")
    m = MicSource(allow_microphone=True, opener=broken)
    with pytest.raises(OSError):
        m.open()
    assert not m.is_open and m.read() is None
    m.close()
