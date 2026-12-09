"""Phase 1b live evaluation harness (plan §6 Phase 1b). PREPARED IN RUN 4, NEVER RUN IN RUN 4.

Started only by the Product Owner from Terminal (``voice/run_voice.sh --live-eval``), after his explicit approval
and the macOS Microphone permission step described in ``voice/LIVE_EVAL.md``. It refuses unless
``JARVIS_VOICE_ALLOW_MICROPHONE=1`` is set AND the operator types ``YES`` at the prompt.

Protocol (plan §6 Phase 1b):
1. Wake: 50 spoken "Hey JARVIS" across 3 distances × 3 noise levels; each trial is a 4 s window.
2. False accepts: ordinary room audio (TV, conversation) for 60 minutes by default; wake events are counted with
   a 2 s refractory period.
3. Speech-to-text: 30 fixed commands read aloud; endpointed by the VAD (or, with ``--push-to-talk N``, a fixed
   N-second window after Enter); word error rate computed online.
The operator states the setup (``--setup headphones|speakers``); it is recorded with the results.

Everything is computed ONLINE from frames held in RAM: no audio is written, and no transcript text is kept or
printed — only counts (hits, events, word errors, timings) go to the screen and to the optional ``--out`` JSON.
The audio source is injected, so the whole harness is tested with file/array sources and fake engines; only
``main()`` constructs a ``MicSource``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from voice.audio_io import FRAME_SAMPLES, SAMPLE_RATE, AudioSource
from voice.vad import Endpointer

DISTANCES = ("arm's length (~0.5 m)", "across the desk (~1.5 m)", "across the room (~3 m)")
NOISE = ("quiet room", "music or TV at low volume", "music or TV at conversation volume")
# 50 trials over the 9 conditions (5 conditions × 6 + 4 × 5).
TRIALS_PER_CONDITION = (6, 6, 6, 6, 6, 5, 5, 5, 5)
WAKE_WINDOW_S = 4.0
REFRACTORY_S = 2.0
COMMAND_MAX_S = 10.0
COMMANDS = (
    "What is the weather like today",
    "Open the notes app",
    "Search my projects folder for the budget",
    "What time is it",
    "Remind me to call my mother tomorrow",
    "Read the plan from my work folder",
    "Stop listening",
    "Tell me a short joke",
    "What can you do",
    "Explain how a rainbow forms",
    "Open Safari",
    "What day is it today",
    "Summarise my last conversation",
    "How far away is the moon",
    "Find documents about taxes in my work folder",
    "Give me three ideas for dinner",
    "What is the capital of Australia",
    "Open my calendar",
    "Never mind",
    "Translate good morning into French",
    "Help me write a polite email to my landlord",
    "Are you online",
    "Launch Visual Studio Code",
    "Which planet is closest to the sun",
    "Goodbye Jarvis",
    "What is a good name for a black cat",
    "How do I boil an egg",
    "List your skills",
    "Why is the sky blue",
    "Save this conversation",
)
assert len(COMMANDS) == 30 and sum(TRIALS_PER_CONDITION) == 50


def normalise_words(s: str) -> List[str]:
    s = s.lower().replace("’", "'")
    s = re.sub(r"[^a-z0-9' ]", " ", s).replace("'", "")
    return s.split()


def word_errors(reference: str, hypothesis: str) -> Tuple[int, int]:
    """(edit distance in words, reference length). Only these two numbers ever leave this function."""
    a, b = normalise_words(reference), normalise_words(hypothesis)
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1], len(a)


@dataclass
class Results:
    wake_trials: int = 0
    wake_hits: int = 0
    wake_by_condition: Dict[str, List[int]] = field(default_factory=dict)   # condition -> [hits, trials]
    room_seconds: float = 0.0
    room_false_accepts: int = 0
    commands: int = 0
    command_errors: int = 0
    command_words: int = 0
    command_errors_each: List[int] = field(default_factory=list)
    no_speech: int = 0
    stt_ms: List[float] = field(default_factory=list)
    setup: str = "headphones"              # headphones | speakers (as stated by the operator; nothing is played)
    push_to_talk: bool = False

    def summary(self) -> Dict[str, object]:
        out: Dict[str, object] = asdict(self)
        out["wake_detection_rate"] = round(self.wake_hits / self.wake_trials, 4) if self.wake_trials else None
        out["false_accepts_per_hour"] = (round(self.room_false_accepts * 3600.0 / self.room_seconds, 2)
                                         if self.room_seconds else None)
        out["wer"] = round(self.command_errors / self.command_words, 4) if self.command_words else None
        out["stt_ms_median"] = round(statistics.median(self.stt_ms), 1) if self.stt_ms else None
        out["audio_stored"] = False
        out["transcripts_stored"] = False
        return out


class LiveEval:
    def __init__(self, source: AudioSource, wake, vad, stt, *, wake_threshold: float = 0.5,
                 vad_threshold: float = 0.5, endpoint_silence_ms: int = 700,
                 ask: Callable[[str], str] = input, say: Callable[[str], None] = print,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.source, self.wake, self.vad, self.stt = source, wake, vad, stt
        self.wake_threshold = wake_threshold
        self.endpointer = Endpointer(threshold=vad_threshold, silence_ms=endpoint_silence_ms)
        self.ask, self.say, self.clock = ask, say, clock
        self.results = Results()

    # Frames are counted, so time is audio time (real time with a microphone, instant with a file).
    @staticmethod
    def _frames_for(seconds: float) -> int:
        return max(1, int(round(seconds * SAMPLE_RATE / FRAME_SAMPLES)))

    def _read(self) -> Optional[np.ndarray]:
        return self.source.read(FRAME_SAMPLES)

    def wake_trial(self, window_s: float = WAKE_WINDOW_S) -> bool:
        self.wake.reset()
        hit = False
        for _ in range(self._frames_for(window_s)):
            frame = self._read()
            if frame is None:
                break
            if not hit and self.wake.process(frame) >= self.wake_threshold:
                hit = True                      # keep reading to the end of the window: equal-length trials
        return hit

    def room(self, seconds: float) -> Tuple[int, float]:
        self.wake.reset()
        events, frames, refractory = 0, 0, 0
        n = self._frames_for(seconds)
        refractory_frames = self._frames_for(REFRACTORY_S)
        while frames < n:
            frame = self._read()
            if frame is None:
                break
            frames += 1
            score = self.wake.process(frame)
            if refractory:
                refractory -= 1
                continue
            if score >= self.wake_threshold:
                events += 1
                refractory = refractory_frames
                self.wake.reset()
        return events, frames * FRAME_SAMPLES / SAMPLE_RATE

    def command(self, reference: str, max_s: float = COMMAND_MAX_S, *,
                push_to_talk_s: Optional[float] = None) -> Optional[Tuple[int, int, float]]:
        """Endpoint one utterance, transcribe it in RAM, return (word errors, reference words, STT ms).
        Push-to-talk fallback: capture a fixed window right after Enter, without waiting for the VAD."""
        if push_to_talk_s is not None:
            captured = [f for f in (self._read() for _ in range(self._frames_for(push_to_talk_s))) if f is not None]
            return self._score(reference, captured)
        self.vad.reset()
        self.endpointer.reset()
        captured: List[np.ndarray] = []
        speaking = ended = False
        for _ in range(self._frames_for(max_s)):
            frame = self._read()
            if frame is None:
                break
            if speaking:
                captured.append(frame)
            for prob in self.vad.process(frame):
                event = self.endpointer.feed(prob)
                if event == "speech_start" and not speaking:
                    speaking = True
                    captured.append(frame)
                elif event == "speech_end":
                    ended = True
            if ended:
                break
        return self._score(reference, captured)

    def _score(self, reference: str, captured: List[np.ndarray]) -> Optional[Tuple[int, int, float]]:
        if not captured:
            return None
        pcm = np.concatenate(captured)
        captured.clear()
        t0 = self.clock()
        transcript = self.stt.transcribe(pcm)
        stt_ms = (self.clock() - t0) * 1000.0
        del pcm
        errors, words = word_errors(reference, transcript.text)
        return errors, words, stt_ms

    # ------------------------------------------------------------------ protocol
    def run_wake(self, trials: Sequence[int] = TRIALS_PER_CONDITION) -> None:
        r = self.results
        i = 0
        for c, n in enumerate(trials):
            cond = f"{DISTANCES[c // 3]}, {NOISE[c % 3]}"
            r.wake_by_condition.setdefault(cond, [0, 0])
            self.ask(f"\nCondition {c + 1}/9: {cond}. Set it up, then press Enter.")
            for _ in range(n):
                i += 1
                self.ask(f"  Trial {i}: press Enter, then say \"Hey JARVIS\" once.")
                hit = self.wake_trial()
                r.wake_trials += 1
                r.wake_hits += hit
                r.wake_by_condition[cond][0] += hit
                r.wake_by_condition[cond][1] += 1
                self.say(f"    {'detected' if hit else 'MISSED'}  ({r.wake_hits}/{r.wake_trials})")

    def run_room(self, minutes: float) -> None:
        self.ask(f"\nRoom audio: let ordinary sound play for {minutes:g} minutes (TV, talk). Do NOT say the wake "
                 "phrase. Press Enter to start.")
        events, seconds = self.room(minutes * 60.0)
        self.results.room_false_accepts += events
        self.results.room_seconds += seconds
        self.say(f"    false wakes: {events} in {seconds / 60:.1f} min")

    def run_commands(self, commands: Sequence[str] = COMMANDS, *, push_to_talk_s: Optional[float] = None) -> None:
        r = self.results
        r.push_to_talk = push_to_talk_s is not None
        for i, ref in enumerate(commands, 1):
            self.ask(f"\nCommand {i}/{len(commands)}: press Enter, then read aloud:\n    {ref}")
            out = self.command(ref, push_to_talk_s=push_to_talk_s)
            r.commands += 1
            if out is None:
                r.no_speech += 1
                errors, words = word_errors(ref, "")
                r.command_errors += errors
                r.command_words += words
                r.command_errors_each.append(errors)
                self.say("    no speech detected (counted as all words wrong)")
                continue
            errors, words, ms = out
            r.command_errors += errors
            r.command_words += words
            r.command_errors_each.append(errors)
            r.stt_ms.append(round(ms, 1))
            self.say(f"    word errors: {errors}/{words}   STT {ms:.0f} ms")


def write_results(path: str, results: Dict[str, object]) -> None:
    """Metrics only (numbers and condition names), written 0600, never through a symlink."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="run_voice.sh --live-eval", description=__doc__.splitlines()[0])
    p.add_argument("--skip-wake", action="store_true")
    p.add_argument("--skip-room", action="store_true")
    p.add_argument("--skip-commands", action="store_true")
    p.add_argument("--room-minutes", type=float, default=60.0)
    p.add_argument("--out", help="write the metrics (numbers only) to this new JSON file")
    p.add_argument("--setup", choices=["headphones", "speakers"], default="headphones",
                   help="what the room setup is (recorded in the results; the harness plays no audio)")
    p.add_argument("--push-to-talk", type=float, metavar="SECONDS", default=None,
                   help="fallback for the commands part: capture a fixed window after Enter instead of the VAD")
    a = p.parse_args(argv)
    if not 1.0 <= a.room_minutes <= 240.0:
        p.error("--room-minutes must be between 1 and 240")
    if a.push_to_talk is not None and not 2.0 <= a.push_to_talk <= 15.0:
        p.error("--push-to-talk must be between 2 and 15 seconds")
    return a


def main(argv: Optional[Sequence[str]] = None) -> int:                  # pragma: no cover - needs approval
    """Live entry point. Refuses unless the microphone was explicitly allowed AND the operator confirms."""
    args = parse_args(argv)
    from voice.audio_io import MicrophoneNotAllowed, MicSource
    from voice.config import load_config

    cfg = load_config()
    try:
        mic = MicSource(allow_microphone=cfg.allow_microphone)
    except MicrophoneNotAllowed:
        print("Live evaluation not started: JARVIS_VOICE_ALLOW_MICROPHONE=1 is required, after the Product "
              "Owner's approval and the macOS permission step. See voice/LIVE_EVAL.md.")
        return 2
    print("This opens the MICROPHONE. Nothing is recorded to disk; only counts and timings are kept.")
    if input("Type YES to open the microphone: ").strip() != "YES":
        print("Not started.")
        return 2
    from voice.stt import make_stt
    from voice.vad import SileroVAD
    from voice.wake import OpenWakeWordDetector

    wake = OpenWakeWordDetector(cfg.models / "oww")
    vad = SileroVAD(cfg.models / "vad" / "silero_vad.onnx")
    stt = make_stt(cfg)
    ev = LiveEval(mic, wake, vad, stt, wake_threshold=cfg.wake_threshold, vad_threshold=cfg.vad_threshold,
                  endpoint_silence_ms=cfg.endpoint_silence_ms)
    ev.results.setup = args.setup
    mic.open()
    try:
        if not args.skip_wake:
            ev.run_wake()
        if not args.skip_room:
            ev.run_room(args.room_minutes)
        if not args.skip_commands:
            ev.run_commands(push_to_talk_s=args.push_to_talk)
    except KeyboardInterrupt:
        print("\nStopped by the operator; partial results follow.")
    finally:
        mic.close()                                                   # the macOS mic indicator turns off
        close = getattr(stt, "close", None)
        if close:
            close()
    summary = ev.results.summary()
    print(json.dumps(summary, indent=2))
    if args.out:
        write_results(args.out, summary)
    return 0


if __name__ == "__main__":                                                # pragma: no cover
    sys.exit(main())
