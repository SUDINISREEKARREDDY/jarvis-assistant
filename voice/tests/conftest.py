"""Voice test configuration. Run with the voice venv:

    ~/Desktop/JARVIS-Development/voice-env/bin/python -m pytest -p no:cacheprovider voice/tests            # all
    ~/Desktop/JARVIS-Development/voice-env/bin/python -m pytest -p no:cacheprovider -m "not models" voice/tests

* The main JARVIS suite never collects these tests (``pytest.ini`` testpaths = tests). If they are
  collected anyway by an interpreter without the voice dependencies, they are ignored.
* ``models`` tests load the real models (outside the repo) and read the Phase 0 synthetic clips
  read-only from voice-scratch; they are heavy and run after the Ollama idle gate.
* Microphone libraries are BLOCKED for every test: any import of one raises ImportError, so no test
  can open an input device. No test writes audio to disk (except the ``say`` fallback's own temporary
  file, which the code deletes immediately and a test checks).
"""
from __future__ import annotations

import importlib.abc
import os
import sys
from pathlib import Path

import pytest

try:                                   # only with the voice venv
    import numpy  # noqa: F401
    import onnxruntime  # noqa: F401
    _HAVE_DEPS = True
except ImportError:                    # pragma: no cover
    _HAVE_DEPS = False

collect_ignore_glob = [] if _HAVE_DEPS else ["test_*.py"]

REPO = Path(__file__).resolve().parents[2]
VOICE = REPO / "voice"
TESTDATA = Path(os.environ.get("JARVIS_VOICE_TESTDATA",
                               str(Path.home() / "Desktop" / "JARVIS-Development" / "voice-scratch" / "audio")))
BLOCKED_INPUT_LIBS = ("sounddevice", "_sounddevice", "pyaudio", "_portaudio", "speech_recognition",
                      "pvrecorder", "AVFoundation", "CoreAudio", "Speech", "soundcard")


class _BlockInputLibs(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED_INPUT_LIBS:
            raise ImportError(f"{name}: microphone libraries are blocked in tests")
        return None


_BLOCKER = _BlockInputLibs()


def pytest_configure(config):
    config.addinivalue_line("markers", "models: loads real voice models and reads the Phase 0 clips (heavy)")
    config.addinivalue_line("markers", "slow: long soak and fuzz runs (Run 8); deselected unless -m names 'slow'")
    if _BLOCKER not in sys.meta_path:
        sys.meta_path.insert(0, _BLOCKER)
    for lib in BLOCKED_INPUT_LIBS:
        if lib in sys.modules:         # pragma: no cover - would mean something imported one already
            raise RuntimeError(f"{lib} was imported before the tests started")


def pytest_collection_modifyitems(config, items):
    """``slow`` tests run only when the -m expression names them: ``-m slow``."""
    if "slow" in (config.option.markexpr or ""):
        return
    slow = [i for i in items if i.get_closest_marker("slow")]
    if slow:
        config.hook.pytest_deselected(items=slow)
        items[:] = [i for i in items if not i.get_closest_marker("slow")]


@pytest.fixture(autouse=True)
def _input_libs_blocked():
    if sys.meta_path[0] is not _BLOCKER:            # keep it first, whatever else registered finders
        if _BLOCKER in sys.meta_path:
            sys.meta_path.remove(_BLOCKER)
        sys.meta_path.insert(0, _BLOCKER)
    yield
    for lib in BLOCKED_INPUT_LIBS:
        assert lib not in sys.modules, f"{lib} got imported during a test"


@pytest.fixture(scope="session")
def models_dir():
    from voice.config import load_config
    from voice.check_models import check

    d = load_config().models
    problems = check(d, quick=True)
    if problems:
        pytest.fail(f"voice models missing or wrong in {d}: {problems[:3]}")
    return d


@pytest.fixture(scope="session")
def testdata():
    if not (TESTDATA / "manifest_audio.json").is_file():
        pytest.fail(f"Phase 0 test clips not found in {TESTDATA}")
    return TESTDATA
