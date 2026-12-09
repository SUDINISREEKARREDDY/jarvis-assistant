"""Unit tests: ring buffer bounds, config validation, splitter, filler filter, endpointer, commands, audio I/O."""
from __future__ import annotations

import numpy as np
import pytest

from voice.audio_io import ArraySource, MemorySink, MicrophoneNotAllowed, MicSource, resample_linear
from voice.commands import Command, classify
from voice.config import VoiceConfig, VoiceConfigError, load_config
from voice.ringbuffer import RingBuffer, UtteranceBuffer
from voice.stt import filter_transcript, rms_dbfs
from voice.tts import NAME_REPLACEMENT, SentenceSplitter, speakable, split_sentences
from voice.vad import Endpointer


# ------------------------------------------------------------------ ring buffer
def test_ringbuffer_preroll_size_is_64kb():
    rb = RingBuffer(2 * 16000)
    assert rb.nbytes == 64000


def test_ringbuffer_keeps_only_newest_and_never_grows():
    rb = RingBuffer(10)
    rb.write(np.arange(7, dtype=np.int16))
    assert rb.read().tolist() == list(range(7))
    rb.write(np.arange(7, 12, dtype=np.int16))
    assert len(rb) == 10 and rb.read().tolist() == list(range(2, 12))
    rb.write(np.arange(100, 125, dtype=np.int16))            # bigger than capacity
    assert rb.read().tolist() == list(range(115, 125))
    assert rb.nbytes == 20 and rb.capacity == 10
    assert rb.read(3).tolist() == [122, 123, 124]


def test_ringbuffer_wraps_many_times():
    rb = RingBuffer(7)
    seq = []
    for i in range(50):
        chunk = np.arange(i * 3, i * 3 + 3, dtype=np.int16)
        rb.write(chunk)
        seq.extend(chunk.tolist())
        assert rb.read().tolist() == seq[-7:]


def test_ringbuffer_clear_zeroes_memory():
    rb = RingBuffer(8)
    rb.write(np.full(8, 1234, dtype=np.int16))
    rb.clear()
    assert len(rb) == 0 and not rb._buf.any()


def test_utterance_buffer_caps_at_30s_and_flags_truncation():
    ub = UtteranceBuffer(30.0)
    assert ub.capacity == 480000                              # 960 KB of int16
    kept = ub.append(np.ones(470000, dtype=np.int16))
    assert kept == 470000 and not ub.truncated
    kept = ub.append(np.ones(20000, dtype=np.int16))
    assert kept == 10000 and ub.truncated and ub.full
    assert len(ub) == 480000
    ub.clear()
    assert len(ub) == 0 and not ub.truncated and not ub._buf.any()


def test_ringbuffer_rejects_zero_capacity():
    with pytest.raises(ValueError):
        RingBuffer(0)
    with pytest.raises(ValueError):
        UtteranceBuffer(0)


# ------------------------------------------------------------------ config
def test_config_defaults_follow_the_plan():
    c = VoiceConfig()
    assert (c.wake_threshold, c.wake_threshold_speaking, c.endpoint_silence_ms) == (0.5, 0.8, 700)
    assert (c.listen_timeout_s, c.follow_up_s, c.confirm_window_s, c.max_utterance_s) == (6.0, 8.0, 10.0, 30.0)
    assert (c.stt_engine, c.tts_engine, c.tts_voice, c.echo_mode) == ("parakeet", "kokoro", "af_heart",
                                                                      "headphones")
    assert c.allow_microphone is False
    assert c.backend_url == "http://127.0.0.1:8001"


@pytest.mark.parametrize("url", ["http://192.168.1.5:8001", "https://127.0.0.1:8001", "http://example.com:8001",
                                 "http://127.0.0.1", "http://127.0.0.1:8000", "http://u:p@127.0.0.1:8001",
                                 "http://127.0.0.1:8001/x", "http://127.0.0.1:8001?q=1", "ftp://127.0.0.1:8001"])
def test_config_backend_must_be_loopback_http_with_port(url):
    with pytest.raises(VoiceConfigError):
        VoiceConfig(backend_url=url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8001", "http://localhost:18001", "http://[::1]:8001"])
def test_config_accepts_loopback(url):
    assert VoiceConfig(backend_url=url).backend_url == url


@pytest.mark.parametrize("kw", [dict(wake_threshold=0.0), dict(wake_threshold=1.0), dict(wake_threshold=0.9),
                                dict(endpoint_silence_ms=100), dict(max_utterance_s=31), dict(preroll_s=3),
                                dict(stt_engine="google"), dict(tts_engine="piper"), dict(echo_mode="aec"),
                                dict(tts_queue_max=9), dict(models_dir="relative/path"),
                                dict(tts_voice="af_heart; rm -rf /"), dict(token_file="rel"),
                                dict(confirm_window_s=60), dict(log_level="TRACE")])
def test_config_rejects_invalid(kw):
    with pytest.raises(VoiceConfigError):
        VoiceConfig(**kw)


def test_load_config_from_env_and_types():
    c = load_config({"JARVIS_VOICE_WAKE_THRESHOLD": "0.6", "JARVIS_VOICE_ENDPOINT_SILENCE_MS": "800",
                     "JARVIS_VOICE_STRICT_WAKE": "true", "JARVIS_VOICE_STT_ENGINE": "whispercpp",
                     "JARVIS_VOICE_MODELS_DIR": "/tmp/models", "JARVIS_VOICE_ALLOW_MICROPHONE": ""})
    assert c.wake_threshold == 0.6 and c.endpoint_silence_ms == 800 and c.strict_wake is True
    assert c.stt_engine == "whispercpp" and c.models_dir == "/tmp/models" and c.allow_microphone is False
    with pytest.raises(VoiceConfigError):
        load_config({"JARVIS_VOICE_WAKE_THRESHOLD": "high"})
    with pytest.raises(VoiceConfigError):
        load_config({"JARVIS_VOICE_STRICT_WAKE": "maybe"})
    with pytest.raises(VoiceConfigError):
        load_config({"JARVIS_VOICE_ENDPOINT_SILENCE_MS": "7.5"})


def test_microphone_needs_explicit_opt_in():
    assert load_config({}).allow_microphone is False
    assert load_config({"JARVIS_VOICE_ALLOW_MICROPHONE": "1"}).allow_microphone is True


# ------------------------------------------------------------------ splitter
def test_split_sentences_basic_and_abbreviations():
    s = split_sentences("Hello there. Dr. Smith arrived at 3.30 p.m. today! Is it e.g. fine? Yes.")
    assert s == ["Hello there.", "Dr. Smith arrived at 3.30 p.m. today!", "Is it e.g. fine?", "Yes."]


def test_split_sentences_decimals_initials_and_ellipsis():
    assert split_sentences("Pi is 3.14159. J. R. R. Tolkien wrote it… Then it ended.") == [
        "Pi is 3.14159.", "J. R. R. Tolkien wrote it…", "Then it ended."]


def test_split_sentences_strips_markdown_and_code():
    s = split_sentences("**Sure!** Here is a list:\n- open *Safari*\n- `ls`\n```\nrm -rf /\n```\nDone.")
    assert s == ["Sure!", "Here is a list:", "open Safari", "ls", "Done."]
    assert all("rm -rf" not in x for x in s)


def test_split_long_sentence_without_punctuation():
    text = ("word " * 200).strip()
    parts = split_sentences(text)
    assert len(parts) > 1 and all(len(p) <= 300 for p in parts)
    assert " ".join(parts).split() == text.split()


def test_streaming_splitter_emits_sentences_as_they_complete():
    sp = SentenceSplitter()
    out = []
    for delta in ["The ans", "wer is 4", ". Two plus", " two is four! And ", "Dr. Who is", " here", "\nNext line"]:
        out.append(sp.feed(delta))
    assert out[0] == [] and out[1] == []
    assert out[2] == ["The answer is 4."]
    assert out[3] == ["Two plus two is four!"]
    assert out[5] == []                                     # "Dr." is not an end
    assert out[6] == ["And Dr. Who is here"]
    assert sp.flush() == ["Next line"]
    assert sp.flush() == []


def test_streaming_splitter_skips_code_fences():
    sp = SentenceSplitter()
    got = []
    for d in ["Run this:\n``", "`bash\nrm -rf /tmp/x\n", "echo hi\n```\nThat's ", "it."]:
        got += sp.feed(d)
    got += sp.flush()
    assert got == ["Run this:", "That's it."]


def test_streaming_matches_batch_split():
    text = "First one. Second, with a comma! Third? Fourth sentence here. Fifth."
    sp = SentenceSplitter()
    got = []
    for i in range(0, len(text), 3):
        got += sp.feed(text[i:i + 3])
    got += sp.flush()
    assert got == split_sentences(text)


@pytest.mark.parametrize("text", ["Hey JARVIS, what time is it?", "I'm Jarvis.", "hey jarvis", "J.A.R.V.I.S. here",
                                  "OK Jarvis do it", "jarvis"])
def test_speakable_never_contains_the_wake_name(text):
    out = speakable(text).lower()
    assert "jarvis" not in out and "j.a.r" not in out


def test_speakable_replacement_text():
    assert speakable("I'm JARVIS, your assistant.") == f"I'm {NAME_REPLACEMENT}, your assistant."


# ------------------------------------------------------------------ filler filter
@pytest.mark.parametrize("text", ["[BLANK_AUDIO]", " [BLANK_AUDIO] ", "(blank)", "...", "!", "", "  ", "[MUSIC]"])
def test_filter_drops_blank_and_punctuation(text):
    assert filter_transcript(text, 0.9, -20.0) == ""


@pytest.mark.parametrize("text", ["you", "You", "Thank you.", "thanks for watching!"])
def test_filter_drops_fillers_on_low_energy(text):
    assert filter_transcript(text, 0.9, -55.0) == ""
    assert filter_transcript(text, 0.2, -20.0) == ""            # low confidence


def test_filter_keeps_real_short_answers_and_sentences():
    assert filter_transcript("Thank you.", 0.95, -20.0) == "Thank you."
    assert filter_transcript("What time is it?", None, -25.0) == "What time is it?"
    assert filter_transcript("  yes  ", 0.9, -60.0) == "yes"      # not a filler word


def test_rms_dbfs():
    assert rms_dbfs(np.zeros(100, dtype=np.int16)) == -120.0
    assert abs(rms_dbfs(np.full(100, 32767, dtype=np.int16)) - 0.0) < 0.01
    assert rms_dbfs(np.zeros(0, dtype=np.int16)) == -120.0


# ------------------------------------------------------------------ endpointer
def test_endpointer_start_and_700ms_end():
    ep = Endpointer(threshold=0.5, silence_ms=700)
    events = [ep.feed(p) for p in [0.1] * 5 + [0.9] * 10 + [0.1] * 21 + [0.1] * 3]
    starts = [i for i, e in enumerate(events) if e == "speech_start"]
    ends = [i for i, e in enumerate(events) if e == "speech_end"]
    assert starts == [7]                                       # 3 chunks (96 ms) of speech
    assert ends == [5 + 10 + 22 - 1]                           # 22 chunks × 32 ms ≈ 704 ms of silence


def test_endpointer_short_pauses_do_not_end_speech_and_hysteresis():
    ep = Endpointer(threshold=0.5, silence_ms=700)
    seq = [0.9] * 5 + ([0.1] * 10 + [0.9] * 3) * 4 + [0.42] * 40     # 0.42 is above the low threshold
    assert [ep.feed(p) for p in seq].count("speech_end") == 0
    assert ep.in_speech


def test_endpointer_ignores_single_blips():
    ep = Endpointer(threshold=0.5)
    assert [ep.feed(p) for p in [0.9, 0.1, 0.9, 0.1, 0.9, 0.2]].count("speech_start") == 0


# ------------------------------------------------------------------ commands
@pytest.mark.parametrize("text,cmd", [
    ("JARVIS, stop listening.", Command.STOP_LISTENING), ("Hey Jarvis stop listening", Command.STOP_LISTENING),
    ("stop listening", Command.STOP_LISTENING), ("Mute.", Command.STOP_LISTENING),
    ("Stop!", Command.STOP_SPEAKING), ("never mind", Command.STOP_SPEAKING), ("Jarvis, cancel.", Command.STOP_SPEAKING),
    ("Goodbye JARVIS.", Command.END_CONVERSATION), ("End conversation", Command.END_CONVERSATION),
    ("Save this conversation.", Command.END_CONVERSATION),
    ("Remember that my sister is called Priya.", Command.REMEMBER_REFUSED),
])
def test_control_commands(text, cmd):
    assert classify(text) == cmd


@pytest.mark.parametrize("text", ["Start listening", "Resume", "Jarvis, resume listening", "unmute",
                                  "Can you stop the timer when it ends?", "What does mute mean?",
                                  "yes", "Hey Jarvis", "", "Tell me how to stop listening to bad music"])
def test_non_commands_and_no_voice_resume(text):
    assert classify(text) is None


# ------------------------------------------------------------------ audio I/O
def test_array_source_frames_and_close():
    src = ArraySource(np.arange(3000, dtype=np.int16))
    frames = list(src.frames(1280))
    assert [f.size for f in frames] == [1280, 1280, 1280]
    assert frames[2][440:].tolist() == [0] * 840               # padded with silence
    src2 = ArraySource(np.ones(5000, dtype=np.int16))
    src2.read()
    src2.close()
    assert src2.read() is None and not src2.is_open


def test_memory_sink_flush_drops_and_zeroes():
    sink = MemorySink()
    a = np.ones(100, dtype=np.float32)
    sink.play(a, 24000)
    kept = sink.chunks[0][0]
    assert sink.seconds() == pytest.approx(100 / 24000)
    sink.flush()
    assert sink.chunks == [] and sink.flushes == 1 and not kept.any()


def test_resample_linear_lengths():
    x = np.sin(np.linspace(0, 10, 24000)).astype(np.float32)
    assert resample_linear(x, 24000, 16000).size == 16000
    assert resample_linear(x, 16000, 16000) is not x


def test_mic_source_refuses_without_explicit_permission():
    for allowed in (False, None, 1, "yes"):
        with pytest.raises(MicrophoneNotAllowed):
            MicSource(allow_microphone=allowed)


def test_mic_library_import_is_blocked_in_tests():
    """Even with permission, the (lazy) library import fails in tests: no test can open a device."""
    m = MicSource(allow_microphone=True)
    with pytest.raises(ImportError, match="blocked"):
        m.open()
    assert not m.is_open
    m.close()                                                  # idempotent, nothing to close
