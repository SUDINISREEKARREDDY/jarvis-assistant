"""Validated voice-daemon settings (plan §4.1–4.3, §4.7).

Every value comes from an environment variable prefixed ``JARVIS_VOICE_`` (or
its default) and is validated once; an invalid value raises ``VoiceConfigError``
(fail closed, like the backend's ``config.py``).

Security-relevant rules:
* ``backend_url`` must be ``http://`` on a loopback host: the daemon's only
  network peer is the local JARVIS backend.
* ``allow_microphone`` is False unless ``JARVIS_VOICE_ALLOW_MICROPHONE=1`` is
  set explicitly (the live evaluation, which needs Product Owner approval).
* The models folder must be an absolute path; it is never inside the repo by
  default (models are never committed).
"""
from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Mapping, Optional
from urllib.parse import urlsplit

DEFAULT_MODELS_DIR = str(Path.home() / "Desktop" / "JARVIS-Development" / "voice-models")
STT_ENGINES = ("parakeet", "whispercpp")
TTS_ENGINES = ("kokoro", "say")
ECHO_MODES = ("headphones", "half_duplex")      # half_duplex = speakers (no self-listening while speaking)
ACTIVATIONS = ("push_to_talk", "wake_word", "both")  # Run 6: how the live daemon opens a listening window


class VoiceConfigError(ValueError):
    """An invalid voice setting."""


def _is_loopback(host: str) -> bool:
    host = host.strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class VoiceConfig:
    models_dir: str = DEFAULT_MODELS_DIR
    backend_url: str = "http://127.0.0.1:8001"
    # Wake word (plan §3.1): stage 1 openWakeWord at 0.5; raised to 0.8 while speaking in half-duplex.
    wake_threshold: float = 0.5
    wake_threshold_speaking: float = 0.8
    strict_wake: bool = False
    # VAD and endpointing (plan §3.2): 700 ms of silence ends an utterance; 30 s cap.
    vad_threshold: float = 0.5
    endpoint_silence_ms: int = 700
    max_utterance_s: float = 30.0
    preroll_s: float = 2.0
    # Timeouts (plan §4.3)
    chime_s: float = 0.2
    listen_timeout_s: float = 6.0
    transcribe_timeout_s: float = 5.0
    follow_up_s: float = 8.0
    confirm_window_s: float = 10.0
    error_hold_s: float = 3.0
    guard_after_sentence_s: float = 0.3
    # STT / TTS (decisions D8, D9)
    stt_engine: str = "parakeet"
    stt_min_confidence: float = 0.5
    tts_engine: str = "kokoro"
    tts_voice: str = "af_heart"
    say_voice: str = "Samantha"
    tts_queue_max: int = 8
    echo_mode: str = "headphones"
    # Run 6: the live daemon's activation. Push-to-talk (a key) is the default; the wake word is optional.
    activation: str = "push_to_talk"
    # Microphone: never opened unless explicitly allowed (live evaluation only).
    allow_microphone: bool = False
    # Backend client
    request_timeout_s: float = 200.0
    token_file: Optional[str] = None
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if not os.path.isabs(self.models_dir) or "\x00" in self.models_dir:
            raise VoiceConfigError("JARVIS_VOICE_MODELS_DIR must be an absolute path")
        parts = urlsplit(self.backend_url)
        if parts.scheme != "http" or not parts.hostname:
            raise VoiceConfigError("JARVIS_VOICE_BACKEND_URL must be an http:// URL")
        if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
            raise VoiceConfigError("JARVIS_VOICE_BACKEND_URL must be scheme://host:port only")
        if not _is_loopback(parts.hostname):
            raise VoiceConfigError("JARVIS_VOICE_BACKEND_URL must point at a loopback host")
        if parts.port is None or parts.port == 8000:
            raise VoiceConfigError("JARVIS_VOICE_BACKEND_URL needs an explicit port other than 8000")
        for name, lo, hi in (("wake_threshold", 0.05, 0.99), ("wake_threshold_speaking", 0.05, 0.99),
                             ("vad_threshold", 0.05, 0.95), ("stt_min_confidence", 0.0, 1.0)):
            v = getattr(self, name)
            if not lo <= v <= hi:
                raise VoiceConfigError(f"{name} must be between {lo} and {hi}, got {v}")
        if self.wake_threshold_speaking < self.wake_threshold:
            raise VoiceConfigError("wake_threshold_speaking must not be lower than wake_threshold")
        if not 200 <= self.endpoint_silence_ms <= 3000:
            raise VoiceConfigError("endpoint_silence_ms must be between 200 and 3000")
        for name, lo, hi in (("max_utterance_s", 1.0, 30.0), ("preroll_s", 0.0, 2.0), ("chime_s", 0.0, 2.0),
                             ("listen_timeout_s", 1.0, 30.0), ("transcribe_timeout_s", 1.0, 30.0),
                             ("follow_up_s", 1.0, 30.0), ("confirm_window_s", 3.0, 30.0),
                             ("error_hold_s", 0.5, 30.0), ("guard_after_sentence_s", 0.0, 2.0),
                             ("request_timeout_s", 5.0, 600.0)):
            v = getattr(self, name)
            if not lo <= v <= hi:
                raise VoiceConfigError(f"{name} must be between {lo} and {hi}, got {v}")
        if self.stt_engine not in STT_ENGINES:
            raise VoiceConfigError(f"stt_engine must be one of {STT_ENGINES}")
        if self.tts_engine not in TTS_ENGINES:
            raise VoiceConfigError(f"tts_engine must be one of {TTS_ENGINES}")
        if self.echo_mode not in ECHO_MODES:
            raise VoiceConfigError(f"echo_mode must be one of {ECHO_MODES}")
        if self.activation not in ACTIVATIONS:
            raise VoiceConfigError(f"activation must be one of {ACTIVATIONS}")
        if not 1 <= self.tts_queue_max <= 8:
            raise VoiceConfigError("tts_queue_max must be between 1 and 8")
        for name in ("tts_voice", "say_voice"):
            v = getattr(self, name)
            if not v or len(v) > 40 or not all(c.isalnum() or c in "_- ()" for c in v):
                raise VoiceConfigError(f"{name} is not a valid voice name")
        if self.token_file is not None and not os.path.isabs(self.token_file):
            raise VoiceConfigError("JARVIS_VOICE_TOKEN_FILE must be an absolute path")
        if self.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise VoiceConfigError("log_level must be DEBUG, INFO, WARNING or ERROR")

    @property
    def models(self) -> Path:
        return Path(self.models_dir)


_ENV = {f.name: "JARVIS_VOICE_" + f.name.upper() for f in fields(VoiceConfig)}


def _parse(name: str, raw: str, kind: type):
    raw = raw.strip()
    if kind is bool:
        if raw.lower() in ("1", "true", "yes", "on"):
            return True
        if raw.lower() in ("0", "false", "no", "off"):
            return False
        raise VoiceConfigError(f"{_ENV[name]} must be true or false")
    if kind is int:
        try:
            return int(raw)
        except ValueError:
            raise VoiceConfigError(f"{_ENV[name]} must be an integer") from None
    if kind is float:
        try:
            return float(raw)
        except ValueError:
            raise VoiceConfigError(f"{_ENV[name]} must be a number") from None
    return raw


def load_config(env: Optional[Mapping[str, str]] = None, **overrides) -> VoiceConfig:
    """Settings from the environment (or ``env``), then explicit overrides; validated."""
    env = os.environ if env is None else env
    defaults = VoiceConfig()
    values = {}
    for f in fields(VoiceConfig):
        raw = env.get(_ENV[f.name])
        if raw is None or raw.strip() == "":
            continue
        default = getattr(defaults, f.name)
        kind = type(default) if default is not None else str
        values[f.name] = _parse(f.name, raw, kind)
    values.update(overrides)
    return VoiceConfig(**values)


__all__ = ["ACTIVATIONS", "ECHO_MODES", "STT_ENGINES", "TTS_ENGINES", "VoiceConfig", "VoiceConfigError", "load_config"]
