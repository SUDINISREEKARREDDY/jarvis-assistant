"""Audio input and output abstraction (plan §4.1).

Sources yield 16 kHz mono int16 frames; sinks take float32 PCM at any rate.

* ``FileSource`` / ``ArraySource``: read a WAV file (stdlib ``wave``, read mode
  only) or an in-memory array. Used by tests and the file demo.
* ``MicSource``: the live microphone. **Never used in Run 4.** Its audio library
  is imported lazily inside ``open()`` (nothing here imports a microphone
  library at import time), it is not installed in voice-env, and it refuses to
  open unless ``VoiceConfig.allow_microphone`` is True, which only the Product
  Owner's approved live evaluation sets. ``close()`` really closes the stream.
* ``NullSink`` / ``MemorySink``: output to nowhere / to RAM (tests). Nothing in
  this module writes audio to disk; there is no file sink in the daemon.
"""
from __future__ import annotations

import abc
import wave
from typing import List, Optional, Tuple

import numpy as np

SAMPLE_RATE = 16000
FRAME_SAMPLES = 1280                    # 80 ms: openWakeWord's frame


class MicrophoneNotAllowed(RuntimeError):
    """Raised when a microphone is requested without explicit permission."""


def to_float32(pcm16: np.ndarray) -> np.ndarray:
    return (np.asarray(pcm16, dtype=np.int16).astype(np.float32) / 32768.0)


def to_int16(x: np.ndarray) -> np.ndarray:
    return (np.clip(np.asarray(x, dtype=np.float32), -1.0, 1.0) * 32767.0).astype(np.int16)


def resample_linear(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    """Plain linear resampling (good enough for tests and level metering)."""
    x = np.asarray(x, dtype=np.float32)
    if sr_in == sr_out or x.size == 0:
        return x.copy()
    n_out = int(round(x.size * sr_out / sr_in))
    t_out = np.arange(n_out) * (sr_in / sr_out)
    return np.interp(t_out, np.arange(x.size), x).astype(np.float32)


# --------------------------------------------------------------------------- sources
class AudioSource(abc.ABC):
    sample_rate = SAMPLE_RATE

    @abc.abstractmethod
    def read(self, n: int = FRAME_SAMPLES) -> Optional[np.ndarray]:
        """Up to ``n`` int16 samples, or None when the source is exhausted or closed."""

    def close(self) -> None:  # pragma: no cover - trivial default
        pass

    @property
    def is_open(self) -> bool:
        return True

    def frames(self, n: int = FRAME_SAMPLES):
        while True:
            x = self.read(n)
            if x is None:
                return
            yield x


class ArraySource(AudioSource):
    def __init__(self, samples: np.ndarray) -> None:
        x = np.asarray(samples)
        if x.dtype != np.int16:
            x = to_int16(x)
        self._x = x.ravel()
        self._pos = 0
        self._open = True

    def read(self, n: int = FRAME_SAMPLES) -> Optional[np.ndarray]:
        if not self._open or self._pos >= self._x.size:
            return None
        out = self._x[self._pos:self._pos + n]
        self._pos += out.size
        if out.size < n:                              # pad the last frame with silence
            out = np.concatenate([out, np.zeros(n - out.size, dtype=np.int16)])
        return out

    def close(self) -> None:
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open


def read_wav(path: str) -> Tuple[np.ndarray, int]:
    """Read a mono or stereo 16-bit WAV (stdlib ``wave`` in read mode). Returns int16 mono, rate."""
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("only 16-bit PCM WAV files are supported")
        rate, ch = w.getframerate(), w.getnchannels()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1).astype(np.int16)
    return data.astype(np.int16), rate


class FileSource(ArraySource):
    """A WAV file as a source; resampled to 16 kHz if needed."""

    def __init__(self, path: str) -> None:
        pcm, rate = read_wav(path)
        if rate != SAMPLE_RATE:
            pcm = to_int16(resample_linear(to_float32(pcm), rate, SAMPLE_RATE))
        super().__init__(pcm)


class MicSource(AudioSource):
    """Live microphone input. NOT exercised in Run 4 (no microphone authorisation).

    Opening requires ``allow_microphone=True`` (set only by ``JARVIS_VOICE_ALLOW_MICROPHONE=1`` for the
    Product Owner's approved live evaluation). The audio library is imported here, lazily, never at module
    import time. Frames go into a bounded queue in RAM; nothing is written to disk."""

    LIBRARY = "sounddevice"           # PortAudio binding; deliberately NOT in requirements-voice.txt yet

    def __init__(self, *, allow_microphone: bool, queue_frames: int = 64) -> None:
        if allow_microphone is not True:
            raise MicrophoneNotAllowed("microphone use is not enabled (JARVIS_VOICE_ALLOW_MICROPHONE)")
        self._queue_frames = queue_frames
        self._stream = None
        self._q = None

    def open(self) -> None:                                   # pragma: no cover - never run in Run 4
        import importlib
        import queue

        sd = importlib.import_module(self.LIBRARY)            # lazy: only here, only when allowed
        self._q = queue.Queue(maxsize=self._queue_frames)

        def _cb(indata, frames, time_info, status):           # runs on the audio thread
            try:
                self._q.put_nowait(indata[:, 0].copy())
            except queue.Full:                                # drop rather than grow
                pass

        self._stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                      blocksize=FRAME_SAMPLES, callback=_cb)
        self._stream.start()

    def read(self, n: int = FRAME_SAMPLES) -> Optional[np.ndarray]:   # pragma: no cover
        if self._stream is None:
            return None
        return self._q.get(timeout=1.0)

    def close(self) -> None:
        """Really closes the input stream (the macOS mic indicator turns off), not just ignores it."""
        s, self._stream = self._stream, None
        if s is not None:                                     # pragma: no cover
            s.stop()
            s.close()
        self._q = None

    @property
    def is_open(self) -> bool:
        return self._stream is not None


# --------------------------------------------------------------------------- sinks
class AudioSink(abc.ABC):
    @abc.abstractmethod
    def play(self, pcm: np.ndarray, sample_rate: int) -> None:
        """Queue float32 PCM for output."""

    def flush(self) -> None:
        """Drop everything not yet played (barge-in)."""

    def close(self) -> None:
        pass


class NullSink(AudioSink):
    def __init__(self) -> None:
        self.samples_played = 0

    def play(self, pcm: np.ndarray, sample_rate: int) -> None:
        self.samples_played += int(np.asarray(pcm).size)


class MemorySink(AudioSink):
    """Keeps output in RAM (tests, file demo). ``clear()`` zeroes and drops it."""

    def __init__(self) -> None:
        self.chunks: List[Tuple[np.ndarray, int]] = []
        self.flushes = 0

    def play(self, pcm: np.ndarray, sample_rate: int) -> None:
        self.chunks.append((np.asarray(pcm, dtype=np.float32).copy(), int(sample_rate)))

    def flush(self) -> None:
        self.flushes += 1
        self.clear()

    def seconds(self) -> float:
        return sum(c.size / sr for c, sr in self.chunks)

    def joined(self, sample_rate: int) -> np.ndarray:
        parts = [resample_linear(c, sr, sample_rate) for c, sr in self.chunks]
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)

    def clear(self) -> None:
        for c, _ in self.chunks:
            c.fill(0.0)
        self.chunks.clear()
