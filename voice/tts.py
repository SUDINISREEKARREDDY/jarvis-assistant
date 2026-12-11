"""Text to speech (decisions D3, D9; plan §3.4, §4.2).

* ``split_sentences`` / ``SentenceSplitter``: our own sentence splitter, because kokoro-onnx's
  stream returned one chunk per reply (Phase 0). The streaming splitter turns LLM text deltas
  into whole sentences as soon as each one is complete, so speech starts after the first sentence.
* ``speakable``: removes Markdown and code fences and never lets the wake phrase reach the speaker
  (plan §4.2: the spoken name is replaced, so JARVIS cannot wake itself).
* ``KokoroTTS``: Kokoro-82M int8 via kokoro-onnx, voice ``af_heart`` (Apache-2.0). Output stays in RAM.
* ``SayTTS``: macOS ``say`` fallback. ``say`` can only hand audio back through a file, so it writes the
  synthesised reply (never microphone audio) to a private temporary file (directory 0700) that is read
  back and deleted at once, also on failure. Text goes in on stdin, not argv. No shell.
Piper is not used (decision D3: GPL-3.0, and it mispronounced "Jarvis").
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np

log = logging.getLogger("jarvis.voice.tts")
logging.getLogger("kokoro_onnx").setLevel(logging.WARNING)     # it logs phonemes at DEBUG: never

MAX_SENTENCE_CHARS = 300
_ABBREV = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e", "no", "approx",
           "fig", "inc", "ltd", "co", "u.s", "u.k", "a.m", "p.m", "jan", "feb", "mar", "apr", "jun", "jul",
           "aug", "sep", "sept", "oct", "nov", "dec", "mt", "min", "max", "est"}
_END = re.compile(r"([.!?…]+)([\"')\]]*)(\s+|$)")
_WAKE_PHRASE = re.compile(r"\b(?:hey|hi|ok|okay)[,\s]+jarvis\b[,!.]?\s*", re.IGNORECASE)
_NAME = re.compile(r"\bj\.?\s?a\.?\s?r\.?\s?v\.?\s?i\.?\s?s\b\.?", re.IGNORECASE)
NAME_REPLACEMENT = "your assistant"


def speakable(text: str) -> str:
    """Text fit for speech: no Markdown/code, no wake phrase, no spoken 'Jarvis'."""
    t = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)          # code blocks are not read aloud
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"\*\*|__|(?<!\w)[*_](?!\s)|(?<!\s)[*_](?!\w)", "", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", t, flags=re.MULTILINE)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)              # [label](url) -> label
    t = _WAKE_PHRASE.sub("", t)
    t = _NAME.sub(NAME_REPLACEMENT, t)
    return " ".join(t.split())


def _is_abbrev(prefix: str) -> bool:
    m = re.search(r"([A-Za-z.]+)$", prefix)
    if not m:
        return False
    w = m.group(1).lower().rstrip(".")
    return w in _ABBREV or (len(w) == 1 and w.isalpha() and w not in "ia")   # initials: "J. Smith"


def _cut_long(s: str) -> List[str]:
    out = []
    while len(s) > MAX_SENTENCE_CHARS:
        cut = max(s.rfind(", ", 0, MAX_SENTENCE_CHARS), s.rfind("; ", 0, MAX_SENTENCE_CHARS))
        if cut < MAX_SENTENCE_CHARS // 3:
            cut = s.rfind(" ", 0, MAX_SENTENCE_CHARS)
        if cut <= 0:
            cut = MAX_SENTENCE_CHARS
        out.append(s[:cut + 1].strip())
        s = s[cut + 1:].strip()
    if s:
        out.append(s)
    return out


def _split_complete(buf: str) -> Tuple[List[str], str]:
    """Complete sentences at the start of ``buf`` and the unfinished rest."""
    out: List[str] = []
    start = 0
    for m in _END.finditer(buf):
        end = m.end()
        if m.group(3) == "":                      # punctuation at the very end: maybe more is coming
            break
        piece = buf[start:m.start(1)]
        if m.group(1) == "." and _is_abbrev(piece):
            continue
        sent = buf[start:end].strip()
        if sent:
            out.extend(_cut_long(sent))
        start = end
    return out, buf[start:]


def split_sentences(text: str) -> List[str]:
    """All sentences of a finished text, speech-ready, in order. Line breaks end a sentence."""
    t = re.sub(r"```.*?```", "\n", text, flags=re.DOTALL)        # code blocks are never read aloud
    out: List[str] = []
    for line in t.split("\n"):
        line = speakable(line)
        if not line:
            continue
        done, rest = _split_complete(line + " ")
        rest = rest.strip()
        if rest:
            done.extend(_cut_long(rest))
        out.extend(done)
    return [s for s in out if re.search(r"[A-Za-z0-9]", s)]


class SentenceSplitter:
    """Streaming: ``feed(delta)`` returns the sentences completed by this delta; ``flush()`` the rest.
    Newlines (paragraph or list breaks) also end a sentence."""

    def __init__(self) -> None:
        self._buf = ""
        self._in_code = False                     # inside a ``` fence: nothing is spoken

    def feed(self, delta: str) -> List[str]:
        self._buf += delta
        out: List[str] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip().startswith("```"):
                self._in_code = not self._in_code
                continue
            if not self._in_code:
                out.extend(split_sentences(line))
        if self._in_code or self._buf.lstrip().startswith("`"):
            return out                            # wait for the end of the fence / line
        sents, rest = _split_complete(self._buf)
        self._buf = rest
        for s in sents:
            out.extend(split_sentences(s))
        if len(self._buf) > 2 * MAX_SENTENCE_CHARS:            # no punctuation for a long time
            parts = _cut_long(self._buf)
            self._buf = parts.pop() if parts else ""
            for s in parts:
                out.extend(split_sentences(s))
        return out

    def flush(self) -> List[str]:
        rest, self._buf = self._buf, ""
        if self._in_code or rest.strip().startswith("```"):
            self._in_code = False
            return []
        return split_sentences(rest) if rest.strip() else []


RETRY_SPEEDS = (1.0, 0.85, 0.75, 0.65)


class KokoroTTS:
    name = "kokoro-82m-int8"

    def __init__(self, kokoro_dir: str | Path, voice: str = "af_heart", speed: float = 1.0) -> None:
        from kokoro_onnx import Kokoro                                # lazy

        d = Path(kokoro_dir)
        model, voices = d / "kokoro-v1.0.int8.onnx", d / "voices-v1.0.bin"
        if not model.is_file() or not voices.is_file():
            raise FileNotFoundError("Kokoro model files missing")
        self._k = Kokoro(str(model), str(voices))
        self.voice, self.speed = voice, speed

    def synth(self, sentence: str) -> Tuple[np.ndarray, int]:
        """Run 8: for some voices the int8 model returns only NaN for one-word sentences ("Yes."), which kokoro-onnx
        turns into a ValueError. Speaking slower avoids it. (Adding a pause such as "..." also did, but the voice
        then said extra words, so the text is never changed.)"""
        for factor in RETRY_SPEEDS:
            try:
                audio, sr = self._k.create(sentence, voice=self.voice, speed=self.speed * factor, lang="en-us")
            except ValueError:
                continue
            audio = np.asarray(audio, dtype=np.float32)
            if audio.size and np.isfinite(audio).all():
                return audio, int(sr)
        raise RuntimeError("no usable audio from kokoro")        # never the sentence


class SayTTS:
    name = "macos-say"
    SAY = "/usr/bin/say"
    RATE = 22050

    def __init__(self, voice: str = "Samantha", timeout_s: float = 30.0) -> None:
        if not os.path.exists(self.SAY):
            raise FileNotFoundError("macOS say not found")
        self.voice, self.timeout_s = voice, timeout_s

    def synth(self, sentence: str) -> Tuple[np.ndarray, int]:
        from voice.audio_io import read_wav

        d = tempfile.mkdtemp(prefix="jarvis-say-")                  # mode 0700
        path = os.path.join(d, "s.wav")
        try:
            subprocess.run([self.SAY, "-v", self.voice, "-o", path, "--file-format=WAVE",
                            f"--data-format=LEI16@{self.RATE}"],
                           input=sentence.encode("utf-8"), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=self.timeout_s, check=True, shell=False)
            pcm, sr = read_wav(path)
            return pcm.astype(np.float32) / 32768.0, sr
        finally:
            shutil.rmtree(d, ignore_errors=True)                      # the temp audio never stays


def make_tts(cfg):
    """The configured TTS engine; Kokoro falls back to ``say`` if it cannot load."""
    if cfg.tts_engine == "kokoro":
        try:
            return KokoroTTS(cfg.models / "kokoro", voice=cfg.tts_voice)
        except (ImportError, FileNotFoundError, MemoryError, OSError, ValueError, RuntimeError) as e:
            log.warning("kokoro unavailable (%s); falling back to say", type(e).__name__)
    return SayTTS(cfg.say_voice)


def timed_synth(engine, sentence: str) -> Tuple[np.ndarray, int, float]:
    t0 = time.perf_counter()
    pcm, sr = engine.synth(sentence)
    return pcm, sr, time.perf_counter() - t0


__all__ = ["KokoroTTS", "NAME_REPLACEMENT", "SayTTS", "SentenceSplitter", "make_tts", "speakable",
           "split_sentences", "timed_synth"]
