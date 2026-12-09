"""``say`` fallback behaviour with a mocked subprocess, the model checker, and models.md consistency."""
from __future__ import annotations

import os
import re
import subprocess
import wave

import numpy as np
import pytest

from conftest import VOICE
from voice import check_models
from voice.tts import SayTTS


def test_say_uses_fixed_argv_stdin_and_deletes_temp(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        path = argv[argv.index("-o") + 1]
        with wave.open(path, "wb") as w:                       # the fake "say" writes its output file
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(np.zeros(2205, dtype="<i2").tobytes())
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    tts = SayTTS("Samantha")
    pcm, sr = tts.synth("-v Bad --option; rm -rf / `x`")
    argv, kw = calls[0]
    assert argv[:3] == ["/usr/bin/say", "-v", "Samantha"] and kw["shell"] is False
    assert kw["input"] == "-v Bad --option; rm -rf / `x`".encode()   # text only on stdin
    assert all("rm -rf" not in a for a in argv)
    assert sr == 22050 and pcm.size == 2205
    assert not os.path.exists(os.path.dirname(argv[argv.index("-o") + 1]))


def test_say_temp_is_deleted_on_failure(monkeypatch):
    seen = []

    def failing(argv, **kw):
        path = argv[argv.index("-o") + 1]
        open(path, "w").close()
        seen.append(os.path.dirname(path))
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", failing)
    with pytest.raises(subprocess.CalledProcessError):
        SayTTS("Samantha").synth("hello")
    assert seen and not os.path.exists(seen[0])


def test_check_models_reports_missing_wrong_size_and_symlinks(tmp_path):
    (tmp_path / "oww").mkdir()
    (tmp_path / "oww" / "melspectrogram.onnx").write_bytes(b"x" * 10)
    (tmp_path / "vad").mkdir()
    (tmp_path / "vad" / "silero_vad.onnx").symlink_to(tmp_path / "oww" / "melspectrogram.onnx")
    problems = check_models.check(tmp_path, quick=True)
    assert any("melspectrogram.onnx: size" in p for p in problems)
    assert any("silero_vad.onnx: is a symlink" in p for p in problems)
    assert any("hey_jarvis_v0.1.onnx: missing" in p for p in problems)
    assert len(problems) == len(check_models.MANIFEST)


def test_models_md_matches_the_checker_manifest():
    md = (VOICE / "models.md").read_text()
    found = re.findall(r"^\| `([^`]+)` \| (\d+) \| `([0-9a-f]{64})`", md, re.M)
    rows = {a: (int(b), c) for a, b, c in found}
    assert rows == check_models.MANIFEST


def test_real_models_folder_passes_quick_check(models_dir):
    assert check_models.check(models_dir, quick=True) == []
