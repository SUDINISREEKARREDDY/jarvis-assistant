"""Bounded in-memory audio buffers (plan §4.1).

* ``RingBuffer``: fixed capacity; writing past it overwrites the oldest samples.
  Used as the pre-roll (2 s × 16 kHz int16 = 64 KB).
* ``UtteranceBuffer``: append-only up to a hard cap (30 s); samples beyond the
  cap are dropped and ``truncated`` is set so JARVIS can say so.

Both live in RAM only and ``clear()`` zeroes the memory before releasing it.
Nothing here can write to disk.
"""
from __future__ import annotations

import numpy as np

SAMPLE_RATE = 16000


class RingBuffer:
    def __init__(self, capacity: int, dtype=np.int16) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._buf = np.zeros(capacity, dtype=dtype)
        self._cap = capacity
        self._start = 0          # index of the oldest sample
        self._len = 0

    @property
    def capacity(self) -> int:
        return self._cap

    def __len__(self) -> int:
        return self._len

    @property
    def nbytes(self) -> int:
        return self._buf.nbytes

    def write(self, samples: np.ndarray) -> None:
        x = np.asarray(samples, dtype=self._buf.dtype).ravel()
        if x.size >= self._cap:                      # only the newest `capacity` samples survive
            self._buf[:] = x[-self._cap:]
            self._start, self._len = 0, self._cap
            return
        end = (self._start + self._len) % self._cap
        first = min(x.size, self._cap - end)
        self._buf[end:end + first] = x[:first]
        self._buf[:x.size - first] = x[first:]
        overflow = max(0, self._len + x.size - self._cap)
        self._len = min(self._cap, self._len + x.size)
        self._start = (self._start + overflow) % self._cap

    def read(self, n: int | None = None) -> np.ndarray:
        """A copy of the newest ``n`` samples (all if None), oldest first."""
        n = self._len if n is None else max(0, min(n, self._len))
        idx = (self._start + self._len - n + np.arange(n)) % self._cap
        return self._buf[idx].copy()

    def clear(self) -> None:
        self._buf.fill(0)                            # zero, do not just forget
        self._start = self._len = 0


class UtteranceBuffer:
    def __init__(self, max_seconds: float, sample_rate: int = SAMPLE_RATE, dtype=np.int16) -> None:
        self._cap = int(max_seconds * sample_rate)
        if self._cap <= 0:
            raise ValueError("max_seconds must be positive")
        self._buf = np.zeros(self._cap, dtype=dtype)
        self._len = 0
        self.truncated = False

    @property
    def capacity(self) -> int:
        return self._cap

    def __len__(self) -> int:
        return self._len

    @property
    def full(self) -> bool:
        return self._len >= self._cap

    def append(self, samples: np.ndarray) -> int:
        """Append up to the cap; returns how many samples were kept."""
        x = np.asarray(samples, dtype=self._buf.dtype).ravel()
        room = self._cap - self._len
        keep = min(room, x.size)
        if keep < x.size:
            self.truncated = True
        self._buf[self._len:self._len + keep] = x[:keep]
        self._len += keep
        return keep

    def view(self) -> np.ndarray:
        return self._buf[:self._len].copy()

    def clear(self) -> None:
        self._buf[:self._len] = 0
        self._len = 0
        self.truncated = False
