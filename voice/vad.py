"""Voice activity detection and endpointing (plan §3.2, §4.3).

* ``SileroVAD``: Silero VAD v6 ONNX run directly with onnxruntime (no torch), 512-sample
  chunks at 16 kHz with the model's 64-sample context. Loaded lazily from the models folder.
* ``Endpointer``: pure logic over per-chunk speech probabilities. Speech starts at a
  probability ≥ threshold; it ends after ``silence_ms`` (default 700 ms) below
  ``threshold - 0.15`` (hysteresis). The 30 s cap is enforced by the utterance buffer
  and the state machine.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

import numpy as np

SAMPLE_RATE = 16000
CHUNK = 512                       # 32 ms
CONTEXT = 64


class SileroVAD:
    def __init__(self, model_path: str | Path) -> None:
        import onnxruntime as ort                     # lazy

        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        so.log_severity_level = 3
        self._sess = ort.InferenceSession(str(model_path), sess_options=so,
                                          providers=["CPUExecutionProvider"])
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self._pending = np.zeros(0, dtype=np.float32)
        self.reset()

    def reset(self) -> None:
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._ctx = np.zeros(CONTEXT, dtype=np.float32)
        self._pending = np.zeros(0, dtype=np.float32)

    def chunk_prob(self, chunk: np.ndarray) -> float:
        """Speech probability of one 512-sample float32 chunk."""
        inp = np.concatenate([self._ctx, chunk.astype(np.float32)])[None, :]
        out, self._state = self._sess.run(None, {"input": inp, "state": self._state, "sr": self._sr})
        self._ctx = chunk[-CONTEXT:].astype(np.float32)
        return float(out[0][0])

    def process(self, pcm16: np.ndarray) -> List[float]:
        """Feed int16 samples of any length; returns one probability per completed 512-sample chunk."""
        x = np.concatenate([self._pending, np.asarray(pcm16, dtype=np.int16).astype(np.float32) / 32768.0])
        n = x.size // CHUNK
        probs = [self.chunk_prob(x[i * CHUNK:(i + 1) * CHUNK]) for i in range(n)]
        self._pending = x[n * CHUNK:]
        return probs


class Endpointer:
    """Turns chunk probabilities into ``speech_start`` / ``speech_end`` events."""

    def __init__(self, *, threshold: float = 0.5, silence_ms: int = 700, chunk_ms: float = 32.0,
                 min_speech_ms: float = 96.0) -> None:
        self.threshold = threshold
        self.low = max(0.01, threshold - 0.15)
        self.silence_chunks = max(1, int(round(silence_ms / chunk_ms)))
        self.min_speech_chunks = max(1, int(round(min_speech_ms / chunk_ms)))
        self.reset()

    def reset(self) -> None:
        self.in_speech = False
        self._speech_run = 0
        self._silence_run = 0
        self.speech_chunks = 0

    def feed(self, prob: float) -> Optional[str]:
        if not self.in_speech:
            self._speech_run = self._speech_run + 1 if prob >= self.threshold else 0
            if self._speech_run >= self.min_speech_chunks:
                self.in_speech = True
                self._silence_run = 0
                self.speech_chunks = self._speech_run
                return "speech_start"
            return None
        self.speech_chunks += 1
        if prob < self.low:
            self._silence_run += 1
            if self._silence_run >= self.silence_chunks:
                self.in_speech = False
                self._speech_run = 0
                return "speech_end"
        else:
            self._silence_run = 0
        return None


__all__ = ["CHUNK", "Endpointer", "SileroVAD"]
