"""Which microphone/input libraries may be installed in voice-env (Run 5; split out and tested in Run 9).

Only names in the site-packages folder are read; nothing is imported. The DEFAULT environment holds no input library at
all. After the Product Owner's ``voice/live_setup.sh`` (it writes the marker ``<venv>/.jarvis-live-setup``) exactly the
pinned ``sounddevice`` is allowed, which installs four entries. Everything else stays forbidden in both states.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

# Compared with the start of each lower-cased entry name, so "PyAudio-0.2.14.dist-info" and "torchaudio" match too.
FORBIDDEN = ("pyaudio", "_portaudio", "portaudio", "soundcard", "pvrecorder", "speech", "avfoundation", "coreaudio",
             "pyobjc", "torch", "soundfile", "_soundfile")
SOUNDDEVICE = ("sounddevice", "_sounddevice")


def input_library_problems(site: Path, live_setup_done: bool, pinned: Optional[str]) -> List[str]:
    """Problems found in the site-packages folder ``site`` (an empty list means the environment is as approved)."""
    names = sorted(p.name for p in site.iterdir())
    problems = [f"forbidden: {n}" for n in names if n.lower().startswith(FORBIDDEN)]
    found = [n for n in names if n.lower().startswith(SOUNDDEVICE)]
    if not live_setup_done:
        return problems + [f"installed without the live-session marker: {n}" for n in found]
    dist_info = f"sounddevice-{pinned}.dist-info"
    if not pinned or dist_info not in found:
        return problems + [f"the marker exists but the pinned sounddevice {pinned} is not installed"] + [
            f"not the pinned sounddevice: {n}" for n in found]
    allowed = {"sounddevice.py", "_sounddevice.py", "_sounddevice_data", dist_info}
    return problems + [f"not part of the pinned sounddevice: {n}" for n in found if n not in allowed]
