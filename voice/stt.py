"""Speech to text (decision D8, plan §3.3).

* ``ParakeetSTT``: Parakeet TDT 0.6B v2 through parakeet-mlx (English; CC-BY-4.0 weights,
  attribution in ``voice/models.md``). Gives per-token confidence; empty output on silence.
* ``WhisperCppSTT``: whisper.cpp ``small.en`` through pywhispercpp (Metal); the low-memory
  fallback. Outputs ``[BLANK_AUDIO]`` on silence, which the filter removes.
* ``make_stt``: the configured engine, falling back to whisper.cpp if Parakeet cannot load.
* ``filter_transcript``: drops blank markers, punctuation-only output and known filler
  hallucinations ("you", "thank you") on low-energy audio or at low confidence.

STT only ever runs on VAD-bounded speech. Transcript text is returned to the caller and
never logged.
"""
from __future__ import annotations

import logging
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

log = logging.getLogger("jarvis.voice.stt")
SAMPLE_RATE = 16000

BLANK_MARKERS = re.compile(r"\[(?:blank_audio|silence|music|noise|inaudible)\]|\((?:blank|silence|music)\)",
                           re.IGNORECASE)
FILLERS = frozenset({"you", "thank you", "thanks", "thank you very much", "thanks for watching", "bye",
                     "uh", "um", "hmm", "mm", "oh", "so"})
LOW_ENERGY_DBFS = -40.0


@dataclass(frozen=True)
class Transcript:
    text: str
    confidence: Optional[float]
    engine: str
    seconds: float = 0.0

    @property
    def empty(self) -> bool:
        return not self.text


def rms_dbfs(pcm16: np.ndarray) -> float:
    x = np.asarray(pcm16, dtype=np.float32) / 32768.0
    if x.size == 0:
        return -120.0
    r = float(np.sqrt(np.mean(x * x)))
    return 20.0 * math.log10(r) if r > 0 else -120.0


def _words(text: str) -> str:
    return " ".join(re.sub(r"[^a-z' ]+", " ", text.lower()).split())


def filter_transcript(text: str, confidence: Optional[float], level_dbfs: float,
                      min_confidence: float = 0.5) -> str:
    """The text to use, or "" if the output is blank, punctuation-only or a likely hallucination."""
    t = BLANK_MARKERS.sub(" ", text or "")
    t = " ".join(t.split()).strip()
    if not re.search(r"[A-Za-z0-9]", t):
        return ""
    if _words(t) in FILLERS and (level_dbfs < LOW_ENERGY_DBFS
                                 or (confidence is not None and confidence < min_confidence)):
        return ""
    return t


class ParakeetSTT:
    """Parakeet TDT 0.6B v2 (MLX). MLX streams are per thread, so the model is loaded AND run on one
    dedicated worker thread; ``transcribe`` may be called from any thread (the daemon uses a thread pool)."""
    name = "parakeet-tdt-0.6b-v2"

    def __init__(self, model_dir: str | Path) -> None:
        d = Path(model_dir)
        if not (d / "config.json").is_file() or not (d / "model.safetensors").is_file():
            raise FileNotFoundError("Parakeet model files missing")
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-parakeet")
        try:
            self._worker.submit(self._load, d).result()
        except BaseException:
            self._worker.shutdown(wait=False)
            raise

    def _load(self, d: Path) -> None:                                # on the worker thread
        import mlx.core as mx                                       # lazy
        from parakeet_mlx import from_pretrained
        from parakeet_mlx.audio import get_logmel

        self._mx = mx
        self._get_logmel = get_logmel
        self._m = from_pretrained(str(d))

    def transcribe(self, pcm16: np.ndarray) -> Transcript:
        return self._worker.submit(self._transcribe, np.asarray(pcm16, dtype=np.int16)).result()

    def _transcribe(self, pcm16: np.ndarray) -> Transcript:          # on the worker thread
        t0 = time.perf_counter()
        x = pcm16.astype(np.float32) / 32768.0
        x = np.pad(x, (0, max(0, SAMPLE_RATE - x.size)))
        mel = self._get_logmel(self._mx.array(x), self._m.preprocessor_config)
        r = self._m.generate(mel)[0]
        conf = [t.confidence for s in getattr(r, "sentences", []) for t in s.tokens]
        c = float(np.exp(np.mean(np.log(np.asarray(conf) + 1e-10)))) if conf else None
        return Transcript(r.text.strip(), c, self.name, time.perf_counter() - t0)

    def close(self) -> None:
        self._worker.shutdown(wait=True)


class WhisperCppSTT:
    name = "whisper.cpp-small.en"

    def __init__(self, model_path: str | Path, threads: int = 4) -> None:
        from pywhispercpp.model import Model                         # lazy

        p = Path(model_path)
        if not p.is_file():
            raise FileNotFoundError("whisper.cpp model file missing")
        self._m = Model(str(p), n_threads=threads, print_progress=False, print_realtime=False,
                        redirect_whispercpp_logs_to=None)

    def transcribe(self, pcm16: np.ndarray) -> Transcript:
        t0 = time.perf_counter()
        x = np.asarray(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        x = np.pad(x, (0, max(0, SAMPLE_RATE - x.size)))
        segs = self._m.transcribe(x, language="en", no_context=True, extract_probability=True)
        text = " ".join(s.text for s in segs).strip()
        probs = [s.probability for s in segs if getattr(s, "probability", None) is not None]
        conf = float(np.mean(probs)) if probs else None
        return Transcript(text, conf, self.name, time.perf_counter() - t0)


def make_stt(cfg):
    """The configured STT engine; Parakeet falls back to whisper.cpp small.en if it cannot load."""
    small = cfg.models / "whispercpp" / "ggml-small.en.bin"
    if cfg.stt_engine == "parakeet":
        try:
            return ParakeetSTT(cfg.models / "parakeet-tdt-0.6b-v2")
        except (ImportError, FileNotFoundError, MemoryError, OSError, ValueError) as e:
            log.warning("parakeet unavailable (%s); falling back to whisper.cpp small.en", type(e).__name__)
    return WhisperCppSTT(small)


__all__ = ["FILLERS", "ParakeetSTT", "Transcript", "WhisperCppSTT", "filter_transcript", "make_stt",
           "rms_dbfs"]
