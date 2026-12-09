"""File integration tests with the real models on the Phase 0 synthetic clips (marker ``models``).

Regression floor from plan §6 Phase 1a (all synthetic audio; not real-world accuracy):
* wake: openWakeWord at 0.5 detects ≥ 95% of the clean natural "Hey Jarvis" clips, Piper clips excluded
  (Phase 0 measured 99.1% on the same 108 clips);
* wake: zero false accepts on the ordinary negative material (speech, music-like, noise, babble, silence;
  near-miss names are reported, not asserted: the plan documents that they fire);
* STT: Parakeet WER ≤ 3% on the 63 clean clips (Phase 0: 1.3%); whisper.cpp small.en fallback ≤ 3% (1.7%);
* silence / low noise produce no text after the filter; VAD finds the utterances; Kokoro and ``say`` speak
  into RAM (the ``say`` temp file is deleted).
Clips are read (read-only) from voice-scratch/audio. Nothing is written to the repo.
"""
from __future__ import annotations

import json
import os
import re

import numpy as np
import pytest

from voice.audio_io import read_wav
from voice.stt import ParakeetSTT, WhisperCppSTT, filter_transcript, rms_dbfs
from voice.vad import Endpointer, SileroVAD
from voice.wake import FRAME, OpenWakeWordDetector, detect_in_clip

pytestmark = pytest.mark.models
SR = 16000
ONES = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                   "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
TENS = {w: 10 * (i + 2) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}


# ------------------------------------------------------------------ WER helpers (same normalisation as Phase 0)
def words_to_digits(tokens):
    out, i = [], 0
    while i < len(tokens):
        t = tokens[i]
        if t in ONES or t in TENS:
            val, j = 0, i
            if tokens[j] in ONES and j + 1 < len(tokens) and tokens[j + 1] == "hundred":
                val = ONES[tokens[j]] * 100
                j += 2
                if j < len(tokens) and tokens[j] == "and":
                    j += 1
            if j < len(tokens) and tokens[j] in TENS:
                val += TENS[tokens[j]]
                j += 1
                if j < len(tokens) and tokens[j] in ONES and 0 < ONES[tokens[j]] < 10:
                    val += ONES[tokens[j]]
                    j += 1
            elif j < len(tokens) and tokens[j] in ONES:
                val += ONES[tokens[j]]
                j += 1
            if j == i:
                j, val = i + 1, ONES.get(t, TENS.get(t, 0))
            out.append(str(val))
            i = j
        else:
            out.append(t)
            i += 1
    return out


def norm(s: str) -> str:
    s = s.lower()
    s = re.sub(r"\bp\.\s?m\.?", "pm", s)
    s = re.sub(r"\ba\.\s?m\.?", "am", s)
    s = re.sub(r"\bu\.\s?s\.?", "us", s)
    s = re.sub(r"\bu s\b", "us", s)
    s = re.sub(r"\bp d f\b", "pdf", s)
    s = s.replace("%", " percent")
    s = re.sub(r"(\d),(\d)", r"\1\2", s)
    s = re.sub(r"(\d):(\d)", r"\1 \2", s)
    s = re.sub(r"([a-z0-9])\.([a-z])", r"\1 dot \2", s)
    s = re.sub(r"[^a-z0-9' ]", " ", s).replace("'", "")
    return " ".join(words_to_digits(s.split()))


def edit_distance(a, b) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def corpus_wer(refs, hyps) -> float:
    errors = sum(edit_distance(norm(r).split(), (norm(h) or "<empty>").split()) for r, h in zip(refs, hyps))
    return errors / sum(len(norm(r).split()) for r in refs)


def test_wer_helper():
    assert corpus_wer(["Set a timer for twenty five minutes."], ["set a timer for 25 minutes"]) == 0.0
    assert corpus_wer(["a b c d"], ["a x c"]) == 0.5


# ------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def manifest(testdata):
    return json.loads((testdata / "manifest_audio.json").read_text())


@pytest.fixture(scope="module")
def oww(models_dir):
    return OpenWakeWordDetector(models_dir / "oww")


def _load(testdata, rel):
    pcm, rate = read_wav(testdata / rel)
    assert rate == SR
    return pcm


# ------------------------------------------------------------------ wake word
def test_wake_detection_clean_natural_excluding_piper(oww, manifest, testdata, record_property):
    clips = [m for m in manifest if m["set"] == "wake_pos" and m.get("kind") == "natural" and m["engine"] != "piper"]
    assert len(clips) == 108
    hits = [detect_in_clip(oww, _load(testdata, m["file"]), 0.5) is not None for m in clips]
    rate = sum(hits) / len(hits)
    record_property("wake_detection_rate", rate)
    print(f"\nWAKE clean natural non-Piper: {sum(hits)}/{len(hits)} = {rate:.1%}")
    assert rate >= 0.95


def test_wake_zero_false_accepts_on_ordinary_negatives(oww, manifest, testdata, record_property):
    negs = sorted(m["file"] for m in manifest if m["set"] == "wake_neg" and m.get("type") != "near_miss")
    gap = np.zeros(int(0.5 * SR), dtype=np.int16)
    stream = np.concatenate([x for f in negs for x in (_load(testdata, f), gap)])
    minutes = stream.size / SR / 60
    oww.reset()
    fires, last = 0, -10**9
    for i in range(0, stream.size - FRAME + 1, FRAME):
        if oww.process(stream[i:i + FRAME]) >= 0.5 and i - last > 2 * SR:     # 2 s refractory
            fires += 1
            last = i
    print(f"\nWAKE false accepts: {fires} in {minutes:.1f} min of ordinary negative audio ({len(negs)} files)")
    record_property("wake_false_accepts", fires)
    assert minutes > 20 and fires == 0


def test_wake_near_miss_rates_are_reported(oww, manifest, testdata):
    """Documented weakness (plan §3.1): sound-alikes fire. Reported, not asserted beyond a sanity bound."""
    near = [m for m in manifest if m["set"] == "wake_neg" and m.get("type") == "near_miss"][::8]
    fired = [detect_in_clip(oww, _load(testdata, m["file"]), 0.5) is not None for m in near]
    print(f"\nWAKE near-miss sample: {sum(fired)}/{len(fired)} fired")
    assert 0 < sum(fired) < len(fired)


# ------------------------------------------------------------------ VAD
def test_silero_vad_finds_speech_and_not_silence(models_dir, testdata):
    vad = SileroVAD(models_dir / "vad" / "silero_vad.onnx")
    pcm = _load(testdata, "stt/s00_Samantha_160.wav")
    x = np.concatenate([np.zeros(SR, np.int16), pcm, np.zeros(2 * SR, np.int16)])
    ep = Endpointer(threshold=0.5, silence_ms=700)
    events = [(i, e) for i, p in enumerate(vad.process(x)) if (e := ep.feed(p))]
    kinds = [e for _, e in events]
    assert kinds[0] == "speech_start" and kinds[-1] == "speech_end"
    start_s = events[0][0] * 512 / SR
    assert 0.9 <= start_s <= 1.4
    vad.reset()
    ep.reset()
    assert not [e for p in vad.process(np.zeros(5 * SR, np.int16)) if (e := ep.feed(p))]


# ------------------------------------------------------------------ STT
def _stt_corpus(testdata, manifest):
    rows = [m for m in manifest if m["set"] == "stt"]
    assert len(rows) == 63
    return rows


@pytest.mark.parametrize("engine", ["parakeet", "whispercpp"])
def test_stt_wer_clean(engine, models_dir, testdata, manifest, record_property):
    stt = (ParakeetSTT(models_dir / "parakeet-tdt-0.6b-v2") if engine == "parakeet"
           else WhisperCppSTT(models_dir / "whispercpp" / "ggml-small.en.bin"))
    rows = _stt_corpus(testdata, manifest)
    refs, hyps, secs, confs = [], [], [], []
    for m in rows:
        pcm = _load(testdata, m["file"])
        t = stt.transcribe(pcm)
        refs.append(m["ref"])
        hyps.append(filter_transcript(t.text, t.confidence, rms_dbfs(pcm)))
        secs.append(t.seconds)
        if t.confidence is not None:
            confs.append(t.confidence)
    wer = corpus_wer(refs, hyps)
    record_property(f"{engine}_wer_clean", wer)
    print(f"\nSTT {engine}: WER {wer:.2%} on {len(rows)} clean clips; median {np.median(secs) * 1000:.0f} ms/clip; "
          f"median confidence {np.median(confs) if confs else float('nan'):.3f}")
    assert wer <= 0.03
    for special in ("stt_special/silence_5s.wav", "stt_special/pink_m50dbfs_5s.wav"):
        pcm = _load(testdata, special)
        t = stt.transcribe(pcm)
        assert filter_transcript(t.text, t.confidence, rms_dbfs(pcm)) == "", special


# ------------------------------------------------------------------ TTS (RAM only)
def test_kokoro_speaks_into_memory(models_dir):
    from voice.tts import KokoroTTS, timed_synth

    k = KokoroTTS(models_dir / "kokoro", voice="af_heart")
    pcm, sr, secs = timed_synth(k, "Two plus two is four.")
    dur = pcm.size / sr
    print(f"\nTTS kokoro: {dur:.2f} s of audio in {secs:.2f} s (RTF {secs / dur:.2f})")
    assert sr == 24000 and 0.8 < dur < 4.0 and float(np.abs(pcm).max()) > 0.05


def test_say_fallback_speaks_and_deletes_its_temp_file(monkeypatch, tmp_path):
    import tempfile

    from voice.tts import SayTTS

    made = []
    real = tempfile.mkdtemp

    def spy(*a, **kw):
        d = real(*a, **kw)
        made.append(d)
        return d

    monkeypatch.setattr(tempfile, "mkdtemp", spy)
    pcm, sr = SayTTS("Samantha").synth("Two plus two is four.")
    assert sr == 22050 and pcm.size / sr > 0.5 and float(np.abs(pcm).max()) > 0.05
    assert made and not os.path.exists(made[0])                  # the temporary audio is gone


@pytest.mark.models
def test_file_conversation_pipeline_with_fake_ollama():
    """M3: real wake → VAD → Parakeet → backend (/chat/stream, fake Ollama) → Kokoro, on files, in RAM.
    The real-Ollama run is voice/demo_file_conversation.py (after the idle gate)."""
    import asyncio
    import json as _json

    import httpx

    from voice.demo_file_conversation import run_demo

    def fake_ollama(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
        body = b"".join((_json.dumps({"message": {"content": c}, "done": False}) + "\n").encode()
                        for c in ("The capital of Australia ", "is Canberra."))
        body += (_json.dumps({"done": True, "done_reason": "stop", "message": {"content": ""}}) + "\n").encode()
        return httpx.Response(200, content=body)

    r = asyncio.run(run_demo(None, ollama_transport=httpx.MockTransport(fake_ollama), quiet=True))
    print(f"\nFILE CONVERSATION (fake LLM): heard={r['words_heard']} latencies={r['latencies']} "
          f"states={r['states']}")
    assert any("australia" in w.lower() for w in r["words_heard"])
    assert any("goodbye" in w.lower() for w in r["words_heard"])
    assert r["turns"] == 1 and r["spoken"][0] == "The capital of Australia is Canberra."
    assert "Would you like to save this conversation?" in r["spoken"]
    assert r["counters"]["saves_no"] == 1 and r["saved_conversations"] == 0       # silence = No
    assert r["temp_dir_removed"] and len(r["latencies"]) == 1
