"""Audio input and output abstraction (plan §4.1).

Sources yield 16 kHz mono int16 frames; sinks take float32 PCM at any rate.

* ``FileSource`` / ``ArraySource``: read a WAV file (stdlib ``wave``, read mode
  only) or an in-memory array. Used by tests and the file demo.
* ``MicSource``: the live microphone. **Never opened so far.** Its stream opener
  is injected (tests use a fake); the default opener imports the audio library
  lazily (nothing here imports a microphone library at import time), the library
  is not installed in the default voice-env, and it refuses unless
  ``VoiceConfig.allow_microphone`` is True. ``close()`` really closes the stream.
* ``NullSink`` / ``MemorySink``: output to nowhere / to RAM (tests). Nothing in
  this module writes audio to disk; there is no file sink in the daemon.
* ``SpeakerSink`` (Run 6): the live speaker, mirroring ``MicSource``: injected
  stream opener, the same single lazy import of the audio library, refuses unless
  the live session's permission flag is set, a bounded in-RAM output queue,
  ``flush()`` drops queued audio at once (barge-in), ``close()`` stops output
  within 200 ms and forgets the queue. Never opened by the engineer.
"""
from __future__ import annotations

import abc
import threading
import time
import wave
from collections import deque
from typing import Deque, List, Optional, Tuple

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


class _LazyAudioLibrary:
    """The ONE place that loads the audio library (``MicSource`` and ``SpeakerSink`` share it): lazily, only from a
    default opener, which only runs after the live session's permission check. Tests inject fake openers."""

    LIBRARY = "sounddevice"           # PortAudio binding; only in voice/requirements-voice-live.txt (live session)

    def _library(self):                                         # pragma: no cover - needs the live session
        import importlib

        return importlib.import_module(self.LIBRARY)            # lazy: only here, only when allowed


class MicSource(_LazyAudioLibrary, AudioSource):
    """Live microphone input. Never opened in Runs 4–5 (the live session needs the Product Owner present).

    * Opening requires ``allow_microphone=True`` (set only by ``JARVIS_VOICE_ALLOW_MICROPHONE=1``).
    * The stream opener is injected: ``opener(callback) -> (stream, samplerate, channels)`` where ``stream`` has
      ``start()``, ``stop()`` and ``close()``, and ``callback(indata)`` receives (frames × channels) float32 or
      int16 blocks on the audio thread. Tests use a fake opener; the default one imports the audio library
      lazily (never at module import time) and opens the default input device at its native rate.
    * Each block is mixed to mono, resampled to 16 kHz, converted to int16 and cut into 80 ms frames, which go
      into a bounded queue in RAM. When the queue is full the NEW frame is dropped (counted in ``dropped``);
      the queue never grows. Nothing is written to disk.
    * ``close()`` stops and closes the stream, wakes a blocked ``read()`` at once (it returns None), and clears
      every buffer: no audio is retained after close. Blocks arriving after close are ignored.
    """

    POLL_S = 0.05

    def __init__(self, *, allow_microphone: bool, queue_frames: int = 64, opener=None) -> None:
        if allow_microphone is not True:
            raise MicrophoneNotAllowed("microphone use is not enabled (JARVIS_VOICE_ALLOW_MICROPHONE)")
        import queue
        import threading

        self._queue_frames = queue_frames
        self._opener = opener if opener is not None else self._default_opener
        self._stream = None
        self._q: "queue.Queue" = queue.Queue(maxsize=queue_frames)
        self._lock = threading.Lock()
        self._pending = np.zeros(0, dtype=np.int16)
        self._rate = SAMPLE_RATE
        self._closed = True
        self.dropped = 0

    def _default_opener(self, callback):                        # pragma: no cover - needs the live session
        sd = self._library()
        dev = sd.query_devices(kind="input")
        rate = int(dev["default_samplerate"])
        stream = sd.InputStream(samplerate=rate, channels=1, dtype="float32", blocksize=int(rate * 0.02),
                                callback=lambda indata, frames, time_info, status: callback(indata))
        return stream, rate, 1

    def open(self) -> None:
        if self._stream is not None:
            return
        stream, rate, _channels = self._opener(self._on_block)
        self._rate = int(rate)
        self._closed = False
        self._stream = stream
        stream.start()

    def _on_block(self, indata) -> None:
        """Audio thread: mono → 16 kHz → int16 → 80 ms frames → bounded queue."""
        if self._closed:
            return
        x = np.asarray(indata)
        x = x.astype(np.float32) / 32768.0 if x.dtype == np.int16 else x.astype(np.float32)
        if x.ndim == 2:
            x = x.mean(axis=1)
        pcm = to_int16(resample_linear(x, self._rate, SAMPLE_RATE))
        with self._lock:
            if self._closed:
                return
            buf = np.concatenate([self._pending, pcm])
            n = buf.size // FRAME_SAMPLES
            for i in range(n):
                try:
                    self._q.put_nowait(buf[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES].copy())
                except Exception:                                 # queue.Full: drop the new frame
                    self.dropped += 1
            self._pending = buf[n * FRAME_SAMPLES:].copy()

    def read(self, n: int = FRAME_SAMPLES) -> Optional[np.ndarray]:
        import queue

        while not self._closed:
            try:
                item = self._q.get(timeout=self.POLL_S)
            except queue.Empty:
                continue
            if item is None:                                       # close() sentinel
                return None
            return item
        return None

    def close(self) -> None:
        """Really closes the input stream (the macOS mic indicator turns off) and forgets all audio."""
        import queue

        with self._lock:
            self._closed = True
            self._pending = np.zeros(0, dtype=np.int16)
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            try:
                self._q.put_nowait(None)                           # wake a blocked read()
            except queue.Full:                                     # pragma: no cover - just emptied
                pass
        s, self._stream = self._stream, None
        if s is not None:
            try:
                s.stop()
            finally:
                s.close()

    @property
    def queued(self) -> int:
        return sum(1 for _ in list(self._q.queue) if _ is not None)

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


class SpeakerSink(_LazyAudioLibrary, AudioSink):
    """Live speaker output (Run 6). Mirrors ``MicSource``; never opened by the engineer.

    * Creating it requires ``allow_audio=True`` (the live session's ``JARVIS_VOICE_ALLOW_MICROPHONE=1``).
    * The stream opener is injected: ``opener(callback) -> (stream, samplerate, channels)``; ``stream`` has
      ``start()``, ``stop()``, ``close()`` and optionally ``abort()``; ``callback(outdata, frames)`` is called on the
      audio thread and must fill ``outdata`` (frames × channels float32). The default opener loads the audio
      library lazily (``_LazyAudioLibrary``) and opens the default output device at its native rate.
    * ``play()`` resamples to the device rate and appends to a bounded queue in RAM (``max_seconds``). When the
      queue is full, ``play()`` waits for room (the speaker drains it), and gives up after ``play_timeout_s``
      (the chunk is dropped and counted). A single chunk longer than the whole queue is cut to fit (counted).
    * ``flush()`` (barge-in, Stop) drops everything queued at once; the next audio block is silence.
    * ``wait_drained()`` blocks until the queue has played out, or until a flush/close.
    * ``close()`` drops the queue, makes the callback output silence at once, and aborts/stops and closes the
      stream; it returns within ``CLOSE_DEADLINE_S`` (200 ms) with a well-behaved stream. Nothing is written to disk.
    """

    CLOSE_DEADLINE_S = 0.2

    def __init__(self, *, allow_audio: bool, max_seconds: float = 30.0, play_timeout_s: float = 35.0,
                 opener=None) -> None:
        if allow_audio is not True:
            raise MicrophoneNotAllowed("audio output is not enabled (JARVIS_VOICE_ALLOW_MICROPHONE)")
        if not 1.0 <= max_seconds <= 120.0:
            raise ValueError("max_seconds must be between 1 and 120")
        self._opener = opener if opener is not None else self._default_opener
        self._max_seconds = float(max_seconds)
        self._play_timeout_s = float(play_timeout_s)
        self._cond = threading.Condition()
        self._chunks: Deque[np.ndarray] = deque()
        self._queued = 0
        self._max = 0
        self._gen = 0                                   # bumped by flush/close: wakes and voids waiters
        self._rate = 24000
        self._channels = 1
        self._stream = None
        self._closed = True
        self.dropped = 0                                # chunks dropped (queue full for too long, or after close)
        self.truncated = 0                              # chunks cut to the queue size
        self.flushes = 0
        self.underruns = 0                              # callbacks that had to pad with silence mid-chunk

    def _default_opener(self, callback):                        # pragma: no cover - needs the live session
        sd = self._library()
        dev = sd.query_devices(kind="output")
        rate = int(dev["default_samplerate"])
        stream = sd.OutputStream(samplerate=rate, channels=1, dtype="float32", blocksize=int(rate * 0.02),
                                 callback=lambda outdata, frames, time_info, status: callback(outdata, frames))
        return stream, rate, 1

    def open(self) -> None:
        if self._stream is not None:
            return
        stream, rate, channels = self._opener(self._on_out)
        with self._cond:
            self._rate, self._channels = int(rate), max(1, int(channels))
            self._max = int(self._max_seconds * self._rate)
            self._closed = False
            self._stream = stream
        stream.start()

    @property
    def sample_rate(self) -> int:
        return self._rate

    @property
    def is_open(self) -> bool:
        return self._stream is not None

    @property
    def pending_seconds(self) -> float:
        with self._cond:
            return self._queued / self._rate if self._rate else 0.0

    def play(self, pcm: np.ndarray, sample_rate: int) -> None:
        x = np.asarray(pcm, dtype=np.float32).ravel()
        if x.size == 0:
            return
        with self._cond:
            if self._closed:
                self.dropped += 1
                return
            rate, cap, gen = self._rate, self._max, self._gen
        y = resample_linear(x, int(sample_rate), rate)
        if y.size > cap:
            y = y[:cap]
            self.truncated += 1
        deadline = time.monotonic() + self._play_timeout_s
        with self._cond:
            while not self._closed and self._gen == gen and self._queued + y.size > self._max:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(min(left, 0.05))
            if self._closed or self._gen != gen or self._queued + y.size > self._max:
                y.fill(0.0)
                self.dropped += 1                       # flushed, closed or stalled meanwhile: never played
                return
            self._chunks.append(y)
            self._queued += y.size

    def _on_out(self, outdata, frames: int) -> None:
        """Audio thread: fill ``outdata`` from the queue, silence when empty or closed. Never raises."""
        out = np.zeros(int(frames), dtype=np.float32)
        with self._cond:
            if not self._closed:
                pos = 0
                while pos < out.size and self._chunks:
                    c = self._chunks[0]
                    n = min(c.size, out.size - pos)
                    out[pos:pos + n] = c[:n]
                    pos += n
                    if n == c.size:
                        self._chunks.popleft()
                    else:
                        self._chunks[0] = c[n:]
                    self._queued -= n
                if 0 < pos < out.size:
                    self.underruns += 1
                self._cond.notify_all()
        try:
            outdata[:] = out.reshape(-1, 1) if np.ndim(outdata) == 2 else out
        except Exception:                                                    # pragma: no cover - defensive
            pass

    def _drop_queue(self) -> None:
        for c in self._chunks:
            c.fill(0.0)
        self._chunks.clear()
        self._queued = 0
        self._gen += 1
        self._cond.notify_all()

    def flush(self) -> None:
        """Barge-in / Stop: drop everything not yet played, at once."""
        with self._cond:
            self.flushes += 1
            self._drop_queue()

    def wait_drained(self, timeout: float = 120.0) -> bool:
        """Block until the queue has played out (True), or a flush/close/timeout happened (False)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            gen = self._gen
            while self._queued > 0 and not self._closed and self._gen == gen:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.05))
            return self._queued == 0 and not self._closed and self._gen == gen

    def close(self) -> None:
        """Stop output now and forget the queue. The callback outputs silence from this moment on."""
        with self._cond:
            self._closed = True
            self._drop_queue()
        s, self._stream = self._stream, None
        if s is not None:
            try:
                stop = getattr(s, "abort", None) or s.stop     # abort: PortAudio drops its own buffers too
                stop()
            finally:
                s.close()
