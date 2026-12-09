"""Wake word: openWakeWord ``hey_jarvis_v0.1`` (decision D1, plan §3.1).

* Threshold 0.5 by default; the state machine raises it to 0.8 while speaking in
  half-duplex mode.
* A wake event only opens a listening window. It never triggers an action by itself:
  the detector returns a score and nothing else.
* Fixed 80 ms frames (1280 samples at 16 kHz, int16). The model files are read from the
  models folder (never downloaded at run time). The pretrained model is CC BY-NC-SA 4.0
  (non-commercial; decision D2) and is never committed.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np

FRAME = 1280
MODEL_FILES = ("melspectrogram.onnx", "embedding_model.onnx", "hey_jarvis_v0.1.onnx")


class WakeDetector:
    """Common interface: ``process(frame) -> score``; ``reset()``."""

    def process(self, frame: np.ndarray) -> float:  # pragma: no cover - interface
        raise NotImplementedError

    def reset(self) -> None:  # pragma: no cover - interface
        pass


class OpenWakeWordDetector(WakeDetector):
    def __init__(self, oww_dir: str | Path) -> None:
        from openwakeword.model import Model                    # lazy

        d = Path(oww_dir)
        for f in MODEL_FILES:
            if not (d / f).is_file():
                raise FileNotFoundError(f"wake-word model file missing: {f}")
        self._m = Model(wakeword_models=[str(d / "hey_jarvis_v0.1.onnx")], inference_framework="onnx",
                        melspec_model_path=str(d / "melspectrogram.onnx"),
                        embedding_model_path=str(d / "embedding_model.onnx"))
        self._key = next(iter(self._m.models.keys()))
        self._pending = np.zeros(0, dtype=np.int16)

    def process(self, frame: np.ndarray) -> float:
        """Score for one 80 ms int16 frame (other lengths are buffered into 80 ms frames; the
        highest score of the completed frames is returned)."""
        x = np.concatenate([self._pending, np.asarray(frame, dtype=np.int16).ravel()])
        best = 0.0
        n = x.size // FRAME
        for i in range(n):
            best = max(best, float(self._m.predict(x[i * FRAME:(i + 1) * FRAME])[self._key]))
        self._pending = x[n * FRAME:]
        return best

    def reset(self) -> None:
        self._m.reset()
        self._pending = np.zeros(0, dtype=np.int16)


def detect_in_clip(detector: WakeDetector, pcm16: np.ndarray, threshold: float,
                   pad_s: float = 1.0, sample_rate: int = 16000) -> Optional[float]:
    """Whether the wake phrase fires anywhere in a clip (padded with silence, detector reset first).
    Returns the peak score if it fired, else None. Used by the file tests."""
    pad = np.zeros(int(pad_s * sample_rate), dtype=np.int16)
    x = np.concatenate([pad, np.asarray(pcm16, dtype=np.int16), pad])
    detector.reset()
    peak = 0.0
    for i in range(0, x.size - FRAME + 1, FRAME):
        peak = max(peak, detector.process(x[i:i + FRAME]))
    return peak if peak >= threshold else None


__all__ = ["FRAME", "MODEL_FILES", "OpenWakeWordDetector", "WakeDetector", "detect_in_clip"]
