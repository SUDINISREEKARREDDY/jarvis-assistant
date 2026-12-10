"""Run 6 S2: SpeakerSink with an INJECTED fake output stream — no device, no audio library, nothing played.

Covers the permission refusal, the shared lazy library loader, resampling to the device rate, the bounded queue
(play waits for room, never grows past the cap), flush (barge-in) dropping queued audio at once, wait_drained,
close() stopping output within 200 ms (MEASURED with the fake) and no audio kept after close."""
from __future__ import annotations

import sys
import threading
import time

import numpy as np
import pytest

from voice.audio_io import MicrophoneNotAllowed, MicSource, SpeakerSink


class FakeOutStream:
    def __init__(self):
        self.started = self.stopped = self.aborted = self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def abort(self):
        self.aborted = True

    def close(self):
        self.closed = True


class FakeOutOpener:
    """Stands in for the output device. ``pull(frames)`` plays one block, as the audio thread would."""

    def __init__(self, rate=24000, channels=1):
        self.rate, self.channels = rate, channels
        self.stream = FakeOutStream()
        self.callback = None
        self.calls = 0

    def __call__(self, callback):
        self.calls += 1
        self.callback = callback
        return self.stream, self.rate, self.channels

    def pull(self, frames=480):
        out = np.full((frames, self.channels), 9.0, dtype=np.float32)        # garbage that must be overwritten
        self.callback(out, frames)
        return out


def speaker(**kw):
    op = FakeOutOpener(**{k: kw.pop(k) for k in ("rate", "channels") if k in kw})
    s = SpeakerSink(allow_audio=True, opener=op, **kw)
    s.open()
    return s, op


def test_refuses_without_the_live_permission():
    for allowed in (False, None, 1, "1"):
        with pytest.raises(MicrophoneNotAllowed):
            SpeakerSink(allow_audio=allowed)


def test_shares_the_single_lazy_library_loader_with_the_microphone():
    assert SpeakerSink.LIBRARY == MicSource.LIBRARY == "sounddevice"
    assert SpeakerSink._library is MicSource._library
    s = SpeakerSink(allow_audio=True)                     # the default opener: the library is blocked in tests
    with pytest.raises(ImportError):
        s.open()
    assert "sounddevice" not in sys.modules and not s.is_open


def test_open_starts_the_injected_stream_once():
    s, op = speaker()
    assert s.is_open and op.stream.started and op.calls == 1
    s.open()
    assert op.calls == 1
    s.close()


def test_plays_queued_audio_resampled_to_the_device_rate_then_silence():
    s, op = speaker(rate=48000, channels=2)
    s.play(np.full(2400, 0.5, dtype=np.float32), 24000)       # 100 ms at 24 kHz → 4800 samples at 48 kHz
    assert s.pending_seconds == pytest.approx(0.1, abs=1e-3)
    played = np.concatenate([op.pull(960) for _ in range(6)])
    assert played.shape == (5760, 2)
    assert np.allclose(played[:4800], 0.5) and np.all(played[4800:] == 0.0)
    assert s.pending_seconds == 0.0
    s.close()


def test_silence_when_empty_and_never_raises_on_odd_blocks():
    s, op = speaker()
    assert np.all(op.pull(7) == 0.0)
    s.play(np.full(10, 0.3, dtype=np.float32), 24000)
    out = op.pull(25)
    assert np.allclose(out[:10], 0.3) and np.all(out[10:] == 0.0) and s.underruns == 1
    s.close()


def test_queue_is_bounded_and_play_waits_for_room():
    s, op = speaker(max_seconds=1.0, play_timeout_s=2.0)
    s.play(np.full(24000, 0.1, dtype=np.float32), 24000)        # fills the 1 s queue
    done = threading.Event()

    def more():
        s.play(np.full(4800, 0.2, dtype=np.float32), 24000)
        done.set()

    t = threading.Thread(target=more)
    t.start()
    time.sleep(0.15)
    assert not done.is_set() and s.pending_seconds == pytest.approx(1.0)      # waiting, queue not grown
    op.pull(4800)                                                              # the device plays 200 ms
    assert done.wait(1.0)
    t.join()
    assert s.pending_seconds == pytest.approx(1.0) and s.dropped == 0
    s.close()


def test_a_stalled_device_drops_new_audio_after_the_timeout():
    s, op = speaker(max_seconds=1.0, play_timeout_s=0.1)
    s.play(np.full(24000, 0.1, dtype=np.float32), 24000)
    s.play(np.full(2400, 0.2, dtype=np.float32), 24000)         # no room within 0.1 s
    assert s.dropped == 1 and s.pending_seconds == pytest.approx(1.0)
    big = np.full(24000 * 3, 0.1, dtype=np.float32)
    s.flush()
    s.play(big, 24000)                                          # longer than the whole queue: cut to fit
    assert s.truncated == 1 and s.pending_seconds == pytest.approx(1.0)
    s.close()


def test_flush_drops_queued_audio_at_once_and_wakes_waiters():
    s, op = speaker(max_seconds=1.0, play_timeout_s=5.0)
    s.play(np.full(24000, 0.4, dtype=np.float32), 24000)
    res = {}

    def waiter():
        res["drained"] = s.wait_drained(5.0)

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.05)
    t0 = time.perf_counter()
    s.flush()
    t.join(1.0)
    assert not t.is_alive() and res["drained"] is False
    assert time.perf_counter() - t0 < 0.2
    assert s.pending_seconds == 0.0 and np.all(op.pull(480) == 0.0) and s.flushes == 1
    s.play(np.full(480, 0.4, dtype=np.float32), 24000)          # still usable after a flush
    assert np.allclose(op.pull(480), 0.4)
    s.close()


def test_wait_drained_returns_true_when_played_out():
    s, op = speaker()
    s.play(np.full(960, 0.2, dtype=np.float32), 24000)
    stop = threading.Event()

    def device():
        while not stop.is_set():
            op.pull(480)
            time.sleep(0.005)

    t = threading.Thread(target=device)
    t.start()
    try:
        assert s.wait_drained(2.0) is True
    finally:
        stop.set()
        t.join()
    s.close()


def test_close_stops_output_within_200_ms_and_keeps_no_audio():
    s, op = speaker()
    chunk = np.full(24000 * 5, 0.7, dtype=np.float32)
    s.play(chunk, 24000)
    loud_after_close = []
    closed_at = {}
    stop = threading.Event()

    def device():                                               # a real-time-ish audio thread: 20 ms blocks
        while not stop.is_set():
            out = op.pull(480)
            if "t" in closed_at and np.any(out != 0.0):
                loud_after_close.append(time.perf_counter() - closed_at["t"])
            time.sleep(0.02)

    t = threading.Thread(target=device)
    t.start()
    time.sleep(0.1)
    t0 = time.perf_counter()
    s.close()
    closed_at["t"] = time.perf_counter()
    elapsed = closed_at["t"] - t0
    time.sleep(0.1)
    stop.set()
    t.join()
    assert elapsed < SpeakerSink.CLOSE_DEADLINE_S                 # MEASURED with the fake stream
    assert loud_after_close == []                                 # silence from the moment close() returned
    assert op.stream.aborted and op.stream.closed and not s.is_open
    assert s.pending_seconds == 0.0
    s.play(np.full(480, 0.5, dtype=np.float32), 24000)          # after close: dropped, never queued
    assert s.pending_seconds == 0.0 and s.dropped == 1


def test_close_without_abort_uses_stop():
    class NoAbort(FakeOutStream):
        abort = None

    op = FakeOutOpener()
    op.stream = NoAbort()
    s = SpeakerSink(allow_audio=True, opener=op)
    s.open()
    s.close()
    assert op.stream.stopped and op.stream.closed


def test_max_seconds_is_validated():
    with pytest.raises(ValueError):
        SpeakerSink(allow_audio=True, max_seconds=0.5)
