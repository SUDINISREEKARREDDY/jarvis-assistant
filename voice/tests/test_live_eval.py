"""The Phase 1b live-evaluation harness, tested WITHOUT a microphone: array sources and fake engines only.
``main()`` (the only place that builds a MicSource) is never called; its guards are checked statically."""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import List, Optional

import numpy as np
import pytest

from daemon_fakes import FakeSTT, FakeWake, frames, silence, speech, wake_frames
from voice import live_eval
from voice.audio_io import FRAME_SAMPLES, AudioSource
from voice.live_eval import (COMMANDS, TRIALS_PER_CONDITION, LiveEval, parse_args, word_errors, write_results)
from voice.vad import CHUNK

pytestmark = pytest.mark.filterwarnings("error")


class ListSource(AudioSource):
    def __init__(self, chunks: List[np.ndarray]) -> None:
        self.chunks = list(chunks)
        self.read_count = 0

    def read(self, n: int = FRAME_SAMPLES) -> Optional[np.ndarray]:
        if not self.chunks:
            return None
        self.read_count += 1
        return self.chunks.pop(0)


class ProcVAD:
    """Like SileroVAD.process: one probability per completed 512-sample chunk."""
    def __init__(self) -> None:
        self.pending = np.zeros(0, dtype=np.int16)
        self.resets = 0

    def reset(self) -> None:
        self.resets += 1
        self.pending = np.zeros(0, dtype=np.int16)

    def process(self, pcm16):
        x = np.concatenate([self.pending, pcm16])
        n = x.size // CHUNK
        self.pending = x[n * CHUNK:]
        return [0.9 if np.abs(x[i * CHUNK:(i + 1) * CHUNK]).mean() > 2000 else 0.0 for i in range(n)]


def harness(chunks, stt=None, asked=None, said=None):
    asked = asked if asked is not None else []
    said = said if said is not None else []
    return LiveEval(ListSource(chunks), FakeWake(), ProcVAD(), stt or FakeSTT(), ask=asked.append,
                    say=said.append, clock=iter(range(0, 10_000, 1)).__next__)


def test_word_errors():
    assert word_errors("Open Safari", "open safari.") == (0, 2)
    assert word_errors("What time is it", "what time it is") == (2, 4)
    assert word_errors("Never mind", "") == (2, 2)
    assert word_errors("Goodbye Jarvis", "Goodbye, Jarvis!") == (0, 2)


def test_protocol_sizes_match_the_plan():
    assert sum(TRIALS_PER_CONDITION) == 50 and len(TRIALS_PER_CONDITION) == 9 and len(COMMANDS) == 30


def test_wake_trial_hit_miss_and_equal_windows():
    ev = harness(silence(1.0) + wake_frames() + silence(3.0) + silence(4.0))
    assert ev.wake_trial() is True
    assert ev.source.read_count == 50                    # a whole 4 s window, even after a hit
    assert ev.wake_trial() is False


def test_room_counts_false_accepts_with_refractory():
    audio = silence(1) + wake_frames() + silence(1) + wake_frames() + silence(3) + wake_frames() + silence(1)
    ev = harness(audio)
    events, seconds = ev.room(60.0)                      # the source ends early: only real audio is counted
    assert events == 2 and seconds == pytest.approx(len(audio) * 0.08)


def test_command_endpoints_transcribes_in_ram_and_scores():
    stt = FakeSTT(("open safari", 0.99))
    ev = harness(silence(0.5) + speech(1.0) + silence(1.0), stt=stt)
    errors, words, ms = ev.command("Open Safari")
    assert (errors, words) == (0, 2) and ms == 1000.0
    assert stt.calls == 1 and stt.lengths[0] >= 1.0 * 16000
    assert harness(silence(11.0)).command("Open Safari") is None


def test_full_protocol_keeps_counts_only():
    script = []
    for n in TRIALS_PER_CONDITION:
        for i in range(n):
            script += (wake_frames() if i % 2 == 0 else []) + silence(4.0)
    script += silence(1.0) + wake_frames() + silence(5.0)
    stt = FakeSTT()
    for i, ref in enumerate(COMMANDS):
        stt.push("PELICAN-HYPOTHESIS " + ref if i == 0 else ref)
        script += speech(1.0) + silence(1.0)
    asked, said = [], []
    ev = harness(script, stt=stt, asked=asked, said=said)
    ev.run_wake()
    ev.run_room(6.0 / 60.0)
    ev.run_commands()
    s = ev.results.summary()
    assert s["wake_trials"] == 50 and s["wake_hits"] == sum((n + 1) // 2 for n in TRIALS_PER_CONDITION)
    assert len(s["wake_by_condition"]) == 9
    assert s["room_false_accepts"] == 1 and s["false_accepts_per_hour"] == pytest.approx(600.0, rel=0.05)
    assert s["commands"] == 30 and s["command_errors"] == 2                 # "pelican hypothesis" = 2 insertions
    assert s["wer"] == pytest.approx(2 / s["command_words"], abs=1e-4)
    assert s["audio_stored"] is False and s["transcripts_stored"] is False
    blob = json.dumps(s) + " ".join(said)
    assert "PELICAN" not in blob                         # hypotheses are never shown or kept
    assert not any(ref in blob for ref in COMMANDS)      # nor the reference sentences in results
    assert any("Hey JARVIS" in a for a in asked)


def test_results_file_is_new_private_and_never_a_symlink(tmp_path):
    p = tmp_path / "metrics.json"
    write_results(str(p), {"wer": 0.01})
    assert stat.S_IMODE(os.lstat(p).st_mode) == 0o600 and json.loads(p.read_text()) == {"wer": 0.01}
    with pytest.raises(FileExistsError):
        write_results(str(p), {})
    target = tmp_path / "target.json"
    target.write_text("keep")
    (tmp_path / "link.json").symlink_to(target)
    with pytest.raises(OSError):
        write_results(str(tmp_path / "link.json"), {})
    assert target.read_text() == "keep"


def test_arguments():
    a = parse_args(["--skip-room", "--room-minutes", "5"])
    assert a.skip_room and a.room_minutes == 5.0 and not a.skip_wake
    for bad in (["--room-minutes", "0"], ["--room-minutes", "500"], ["--mic", "x"]):
        with pytest.raises(SystemExit):
            parse_args(bad)


def test_main_guards_come_before_the_microphone_opens():
    src = Path(live_eval.__file__).read_text()
    body = src[src.index("def main("):]
    i_permission = body.index("MicSource(allow_microphone=cfg.allow_microphone)")
    i_refuse = body.index("return 2")
    i_yes = body.index('!= "YES"')
    i_open = body.index("mic.open()")
    i_close = body.index("mic.close()")
    assert i_permission < i_refuse < i_yes < i_open < i_close
    assert body.count("MicSource(") == 1 and body.count(".open()") == 1
    bypass = re.compile(r"[(,]\s*allow_microphone\s*=\s*True\b")
    for f in Path(live_eval.__file__).parent.glob("*.py"):              # nowhere in the daemon is the gate bypassed
        assert not bypass.search(f.read_text()), f.name
    assert "# pragma: no cover - needs approval" in src
    head = src[:src.index("def main(")]
    assert "MicSource" not in re.sub(r'""".*?"""', "", head, flags=re.S)   # only main() touches the mic


def test_run_voice_dispatches_live_eval_and_documents_the_gate():
    sh = (Path(live_eval.__file__).parent / "run_voice.sh").read_text()
    assert '--live-eval) shift; exec "$PY" -s -E -m voice.live_eval "$@" ;;' in sh
    assert "JARVIS_VOICE_ALLOW_MICROPHONE=1" in sh and "LIVE_EVAL.md" in sh


def test_every_option_in_the_run_voice_help_is_dispatched():
    sh = (Path(live_eval.__file__).parent / "run_voice.sh").read_text()
    helped = set(re.findall(r"^#\s+voice/run_voice\.sh (--[a-z-]+)", sh, re.M))
    cases = set(re.findall(r"^\s+(--[a-z-]+)\)", sh, re.M))
    assert helped == {"--check", "--demo", "--live-eval", "--live"} and helped <= cases   # Run 6: --live


def test_a_command_with_no_speech_counts_as_all_words_wrong():
    said = []
    ev = harness(silence(11.0) + speech(1.0) + silence(1.0), stt=FakeSTT(("what time is it", 0.99)), said=said)
    ev.run_commands(["Open the notes app", "What time is it"])
    r = ev.results
    assert r.commands == 2 and r.no_speech == 1 and r.command_errors_each == [4, 0]
    assert r.command_errors == 4 and r.command_words == 8 and len(r.stt_ms) == 1
    assert any("no speech detected" in x for x in said)


def test_push_to_talk_captures_a_fixed_window_without_the_vad():
    stt = FakeSTT(("open safari", 0.99))
    ev = harness(speech(0.5) + silence(3.0) + silence(2.0), stt=stt)
    errors, words, _ = ev.command("Open Safari", push_to_talk_s=3.0)
    assert (errors, words) == (0, 2) and stt.lengths == [round(3.0 / 0.08) * FRAME_SAMPLES]
    assert ev.vad.resets == 0                                            # the VAD was not used
    ev.run_commands(["What time is it"], push_to_talk_s=2.0)
    assert ev.results.push_to_talk is True


def test_dry_run_results_file_holds_counts_and_timings_only(tmp_path):
    """Dry run of the whole protocol with a fake source: the JSON written has no transcript or reference text."""
    script = []
    for n in TRIALS_PER_CONDITION:
        script += [x for i in range(n) for x in (wake_frames() + silence(4.0))]
    script += silence(5.0)
    stt = FakeSTT()
    for ref in COMMANDS:
        stt.push("ZEBRA-SECRET " + ref)
        script += speech(1.0) + silence(1.0)
    ev = harness(script, stt=stt)
    ev.results.setup = "speakers"
    ev.run_wake()
    ev.run_room(5.0 / 60.0)
    ev.run_commands()
    out = tmp_path / "results.json"
    write_results(str(out), ev.results.summary())
    text = out.read_text()
    data = json.loads(text)
    assert "ZEBRA" not in text.upper() and not any(ref.lower() in text.lower() for ref in COMMANDS)
    assert data["setup"] == "speakers" and data["audio_stored"] is False and data["transcripts_stored"] is False
    assert data["wake_hits"] == 50 and data["commands"] == 30 and len(text) < 8000

    def leaves(v):
        if isinstance(v, dict):
            for k, x in v.items():
                yield k
                yield from leaves(x)
        elif isinstance(v, list):
            for x in v:
                yield from leaves(x)
        else:
            yield v
    strings = {x for x in leaves(data) if isinstance(x, str)}
    allowed_words = set(" ".join(live_eval.DISTANCES + live_eval.NOISE).replace(",", " ").split())
    for x in strings:                                                    # only field names, condition labels, setup
        assert x.replace("_", " ").replace(",", " ").split() and (
            x in data or x == "speakers" or set(x.replace(",", " ").split()) <= allowed_words), x
