"""Run 9 V2: the rules of ``env_rules.input_library_problems``, on fake site-packages folders in a temporary directory."""
from __future__ import annotations

import pytest

from env_rules import input_library_problems

PIN = "0.5.6"
LIVE = ["sounddevice.py", "_sounddevice.py", "_sounddevice_data/", f"sounddevice-{PIN}.dist-info/"]
HARMLESS = ["numpy/", "numpy-2.4.6.dist-info/", "cffi/", "pycparser/", "onnxruntime/", "parakeet_mlx/", "kokoro_onnx/",
            "test/", "__pycache__/", "typing_extensions.py"]
OTHERS = ["pyaudio/", "PyAudio-0.2.14.dist-info/", "_portaudio.cpython-311-darwin.so", "portaudio/", "soundcard/",
          "SoundCard-0.4.3.dist-info/", "pvrecorder/", "speech_recognition/", "SpeechRecognition-3.10.0.dist-info/",
          "AVFoundation/", "CoreAudio/", "Speech/", "pyobjc_framework_AVFoundation-10.0.dist-info/", "torch/",
          "torchaudio/", "soundfile.py", "_soundfile_data/"]


@pytest.fixture
def site(tmp_path):
    def make(*names):
        for n in (*HARMLESS, *names):
            p = tmp_path / n.rstrip("/")
            p.mkdir() if n.endswith("/") else p.write_text("")
        return tmp_path
    return make


def test_default_environment_without_any_input_library_is_fine(site):
    assert input_library_problems(site(), False, PIN) == []


@pytest.mark.parametrize("name", LIVE)
def test_without_the_marker_every_sounddevice_file_is_forbidden(site, name):
    assert input_library_problems(site(name), False, PIN) == [
        f"installed without the live-session marker: {name.rstrip('/')}"]


def test_without_the_marker_the_complete_pinned_library_is_forbidden(site):
    assert len(input_library_problems(site(*LIVE), False, PIN)) == 4


def test_with_the_marker_exactly_the_pinned_library_is_allowed(site):
    assert input_library_problems(site(*LIVE), True, PIN) == []


@pytest.mark.parametrize("marker", [False, True])
@pytest.mark.parametrize("name", OTHERS)
def test_every_other_input_library_is_forbidden_in_both_states(site, name, marker):
    problems = input_library_problems(site(*(LIVE if marker else []), name), marker, PIN)
    assert problems == [f"forbidden: {name.rstrip('/')}"]


@pytest.mark.parametrize("extra", ["sounddevice-0.5.5.dist-info/", "sounddevice/", "_sounddevice.abi3.so",
                                   "sounddevice_extra.py", "_sounddevice_data2/", "SoundDevice-9.dist-info/"])
def test_with_the_marker_extra_sounddevice_files_are_forbidden(site, extra):
    assert input_library_problems(site(*LIVE, extra), True, PIN) == [
        f"not part of the pinned sounddevice: {extra.rstrip('/')}"]


def test_with_the_marker_a_wrong_version_is_forbidden(site):
    problems = input_library_problems(site(*LIVE[:3], "sounddevice-0.5.5.dist-info/"), True, PIN)
    assert len(problems) == 5 and "not the pinned sounddevice: sounddevice-0.5.5.dist-info" in problems


def test_with_the_marker_files_without_the_pinned_dist_info_are_forbidden(site):
    assert len(input_library_problems(site(*LIVE[:3]), True, PIN)) == 4


def test_a_marker_without_the_library_or_without_a_pin_is_a_problem(site):
    assert input_library_problems(site(), True, PIN) == [
        f"the marker exists but the pinned sounddevice {PIN} is not installed"]


@pytest.mark.parametrize("pin", [None, ""])
def test_a_missing_pin_allows_nothing(site, pin):
    folder = site(*LIVE[:3], f"sounddevice-{pin}.dist-info/")
    assert len(input_library_problems(folder, True, pin)) == 5
