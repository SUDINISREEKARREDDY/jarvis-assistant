"""Runtime configuration for the JARVIS backend.

All settings come from environment variables prefixed ``JARVIS_`` and are
validated once at startup. Invalid values stop the server (fail closed) rather
than being silently corrected.

Security-relevant rules enforced here:
* The server may only bind to a loopback address (localhost-only by default and
  there is deliberately no switch to expose it on the network in P0).
* Port 8000 is reserved for the separate AI Job Automation project and is refused.
* The Ollama URL must point at a loopback host so prompts never leave the machine.
"""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Tuple
from urllib.parse import urlsplit

from backend.limits import (DEFAULT_MAX_BACKUP_BYTES, DEFAULT_MAX_SESSIONS, MAX_MAX_BACKUP_BYTES,
                            MAX_MAX_SESSIONS, MIN_MAX_BACKUP_BYTES, MIN_MAX_SESSIONS)

RESERVED_PORTS = {8000: "reserved for the AI Job Automation project"}
LOOPBACK_HOSTNAMES = {"localhost"}
# Hosts accepted in the HTTP Host header (DNS-rebinding protection). Starlette
# keeps the brackets on IPv6 hosts, so ::1 must be listed as "[::1]".
ALLOWED_HOST_HEADERS = ("127.0.0.1", "localhost", "[::1]")
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}
MAX_PASSTHROUGH_MODELS = 16           # Run 8 (E7): JARVIS_STREAM_PASSTHROUGH_MODELS holds at most this many names
# Worst-case JSON size of one character (an escaped surrogate pair) plus room
# for the rest of the request body.
BODY_BYTES_PER_CHAR = 12
BODY_OVERHEAD_BYTES = 1024
# P1 storage. The default database lives in <repo>/data, derived from this file's
# location (not the working directory). Path checks here are string-only; the
# filesystem is checked at startup (backend.storage.files).
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = str(REPO_ROOT / "data" / "jarvis.db")
_DB_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\.db$")


class ConfigError(ValueError):
    """Raised when an environment setting is invalid."""


def _is_loopback(host: str) -> bool:
    host = host.strip().strip("[]").lower()
    if host in LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _get(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _int(env: Mapping[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = _get(env, name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {value}")
    return value


def _float(env: Mapping[str, str], name: str, default: float, lo: float, hi: float) -> float:
    raw = _get(env, name, str(default))
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {value}")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _get(env, name, "true" if default else "false").lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _model(env: Mapping[str, str], name: str, default: str, *, allow_empty: bool = False) -> Optional[str]:
    raw = env.get(name)
    if raw is None:
        raw = default
    raw = raw.strip()
    if raw == "" and allow_empty:
        return None
    if not _MODEL_NAME_RE.match(raw):
        raise ConfigError(f"{name} is not a valid Ollama model name: {raw!r}")
    return raw


def _model_list(env: Mapping[str, str], name: str) -> Tuple[str, ...]:
    """Run 8 (E7): a comma-separated list of model names. Unset or blank = empty. Every entry must be a valid
    model name (surrounding spaces are removed); an empty entry, a duplicate or more than
    ``MAX_PASSTHROUGH_MODELS`` names stop the server (fail closed)."""
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return ()
    names = tuple(part.strip() for part in raw.split(","))
    if len(names) > MAX_PASSTHROUGH_MODELS:
        raise ConfigError(f"{name} lists more than {MAX_PASSTHROUGH_MODELS} models")
    for n in names:
        if not _MODEL_NAME_RE.match(n):
            raise ConfigError(f"{name} contains an invalid Ollama model name: {n!r}")
    if len(set(names)) != len(names):
        raise ConfigError(f"{name} lists a model more than once")
    return names


def _check_db_path(path: str) -> None:
    """String-only validation of JARVIS_DB_PATH (no filesystem access)."""
    if path == ":memory:" or "\x00" in path or "?" in path or "#" in path:
        raise ConfigError("JARVIS_DB_PATH must be a plain file path")
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        raise ConfigError("JARVIS_DB_PATH must be an absolute, normalised path")
    if not _DB_FILENAME_RE.match(os.path.basename(path)):
        raise ConfigError("JARVIS_DB_PATH must end in a simple file name ending with .db")


_TOKEN_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\.token$")


def _check_token_path(path: str) -> None:
    """String-only validation of JARVIS_VOICE_TOKEN_FILE (Run 4, E4)."""
    if "\x00" in path or not os.path.isabs(path) or os.path.normpath(path) != path:
        raise ConfigError("JARVIS_VOICE_TOKEN_FILE must be an absolute, normalised path")
    if not _TOKEN_FILENAME_RE.match(os.path.basename(path)):
        raise ConfigError("JARVIS_VOICE_TOKEN_FILE must end in a simple file name ending with .token")


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8001
    ollama_url: str = "http://127.0.0.1:11434"
    primary_model: str = "qwen3:4b"
    fallback_model: Optional[str] = "llama3.2:3b"
    request_timeout: float = 180.0
    connect_timeout: float = 5.0
    health_timeout: float = 3.0
    max_message_chars: int = 8000
    # Sized for the worst case: a JSON client that escapes non-ASCII writes an
    # emoji as the 12 ASCII bytes \ud83d\ude00, so 8000 chars can need ~96 KB.
    max_body_bytes: int = 131072
    max_concurrent_chats: int = 2
    enable_docs: bool = False
    log_level: str = "INFO"
    # P1. db_path=None means an in-memory, non-persistent database; only code can
    # choose it (load_settings always sets a file path).
    db_path: Optional[str] = None
    backup_keep: int = 5
    max_backup_bytes: int = DEFAULT_MAX_BACKUP_BYTES
    session_idle_seconds: int = 1800
    max_sessions: int = DEFAULT_MAX_SESSIONS
    # Run 4 (exception E4): voice. Off by default. When on, a per-boot token is written (mode 0600) to
    # voice_token_file, default <database folder>/voice.token; the voice daemon must send it.
    voice_enabled: bool = False
    voice_token_file: Optional[str] = None
    voice_offline_after_s: float = 5.0
    # Run 4 (E4): agent. LLM routing is off by default; the agent config file (enabled tools, approved roots,
    # app allowlist) is optional, owner-only, JSON. With no file: Tier 0-2 tools, NO approved roots.
    agent_llm_routing: bool = False
    agent_config_file: Optional[str] = None
    # Run 8 (exception E7): models whose streamed text is passed through as it arrives (they are known not to
    # write reasoning). Empty by default: every model keeps the Run 6 (E6) hold-back until </think> or the end.
    stream_passthrough_models: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _is_loopback(self.host):
            raise ConfigError(
                f"JARVIS_HOST must be a loopback address (127.0.0.1, ::1 or localhost); "
                f"got {self.host!r}. JARVIS is localhost-only."
            )
        if self.port in RESERVED_PORTS:
            raise ConfigError(f"JARVIS_PORT {self.port} is {RESERVED_PORTS[self.port]}.")
        if not 1024 <= self.port <= 65535:
            raise ConfigError(f"JARVIS_PORT must be between 1024 and 65535, got {self.port}")
        parts = urlsplit(self.ollama_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ConfigError(f"JARVIS_OLLAMA_URL must be an http(s) URL, got {self.ollama_url!r}")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ConfigError("JARVIS_OLLAMA_URL must not contain credentials, a query or a fragment")
        if not _is_loopback(parts.hostname):
            raise ConfigError(
                "JARVIS_OLLAMA_URL must point at a loopback host so prompts never leave this Mac"
            )
        needed = BODY_BYTES_PER_CHAR * self.max_message_chars + BODY_OVERHEAD_BYTES
        if self.max_body_bytes < needed:
            raise ConfigError(
                f"JARVIS_MAX_BODY_BYTES ({self.max_body_bytes}) is too small for "
                f"JARVIS_MAX_MESSAGE_CHARS ({self.max_message_chars}); it must be at least {needed} "
                f"so valid messages are not rejected as oversized"
            )
        if self.fallback_model == self.primary_model:
            raise ConfigError("JARVIS_FALLBACK_MODEL must differ from JARVIS_PRIMARY_MODEL")
        if self.log_level not in _LOG_LEVELS:
            raise ConfigError(f"JARVIS_LOG_LEVEL must be one of {sorted(_LOG_LEVELS)}")
        if self.db_path is not None:
            _check_db_path(self.db_path)
        if not 1 <= self.backup_keep <= 50:
            raise ConfigError("JARVIS_BACKUP_KEEP must be between 1 and 50")
        if not MIN_MAX_BACKUP_BYTES <= self.max_backup_bytes <= MAX_MAX_BACKUP_BYTES:
            raise ConfigError(f"JARVIS_MAX_BACKUP_BYTES must be between {MIN_MAX_BACKUP_BYTES} "
                              f"and {MAX_MAX_BACKUP_BYTES}")
        if not 60 <= self.session_idle_seconds <= 86400:
            raise ConfigError("JARVIS_SESSION_IDLE_SECONDS must be between 60 and 86400")
        if not MIN_MAX_SESSIONS <= self.max_sessions <= MAX_MAX_SESSIONS:
            raise ConfigError(f"JARVIS_MAX_SESSIONS must be between {MIN_MAX_SESSIONS} "
                              f"and {MAX_MAX_SESSIONS}")
        if self.voice_token_file is not None:
            _check_token_path(self.voice_token_file)
        if self.agent_config_file is not None:
            p = self.agent_config_file
            if "\x00" in p or not os.path.isabs(p) or os.path.normpath(p) != p or not p.endswith(".json"):
                raise ConfigError("JARVIS_AGENT_CONFIG_FILE must be an absolute, normalised path to a .json file")
        if not 2.0 <= self.voice_offline_after_s <= 60.0:
            raise ConfigError("JARVIS_VOICE_OFFLINE_AFTER_S must be between 2 and 60")
        models = self.stream_passthrough_models
        if (not isinstance(models, tuple) or len(models) > MAX_PASSTHROUGH_MODELS
                or not all(isinstance(m, str) and _MODEL_NAME_RE.match(m) for m in models)
                or len(set(models)) != len(models)):
            raise ConfigError("JARVIS_STREAM_PASSTHROUGH_MODELS must be distinct, valid Ollama model names "
                              f"(at most {MAX_PASSTHROUGH_MODELS})")

    @property
    def voice_token_path(self) -> Optional[str]:
        """Where the per-boot voice token is written (None: kept in memory only, e.g. in-memory database)."""
        if self.voice_token_file is not None:
            return self.voice_token_file
        if self.db_path is not None:
            return os.path.join(os.path.dirname(self.db_path), "voice.token")
        return None

    @property
    def ollama_base_url(self) -> str:
        return self.ollama_url.rstrip("/")


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    """Build validated settings from the environment (or an explicit mapping, for tests)."""
    env = os.environ if env is None else env
    return Settings(
        host=_get(env, "JARVIS_HOST", "127.0.0.1"),
        port=_int(env, "JARVIS_PORT", 8001, 1, 65535),
        ollama_url=_get(env, "JARVIS_OLLAMA_URL", "http://127.0.0.1:11434"),
        primary_model=_model(env, "JARVIS_PRIMARY_MODEL", "qwen3:4b"),  # type: ignore[arg-type]
        fallback_model=_model(env, "JARVIS_FALLBACK_MODEL", "llama3.2:3b", allow_empty=True),
        request_timeout=_float(env, "JARVIS_REQUEST_TIMEOUT", 180.0, 1.0, 600.0),
        connect_timeout=_float(env, "JARVIS_CONNECT_TIMEOUT", 5.0, 0.5, 60.0),
        health_timeout=_float(env, "JARVIS_HEALTH_TIMEOUT", 3.0, 0.5, 30.0),
        max_message_chars=_int(env, "JARVIS_MAX_MESSAGE_CHARS", 8000, 1, 32000),
        max_body_bytes=_int(env, "JARVIS_MAX_BODY_BYTES", 131072, 1024, 1_048_576),
        max_concurrent_chats=_int(env, "JARVIS_MAX_CONCURRENT_CHATS", 2, 1, 16),
        enable_docs=_bool(env, "JARVIS_ENABLE_DOCS", False),
        log_level=_get(env, "JARVIS_LOG_LEVEL", "INFO").upper(),
        db_path=_get(env, "JARVIS_DB_PATH", DEFAULT_DB_PATH),
        backup_keep=_int(env, "JARVIS_BACKUP_KEEP", 5, 1, 50),
        max_backup_bytes=_int(env, "JARVIS_MAX_BACKUP_BYTES", DEFAULT_MAX_BACKUP_BYTES,
                              MIN_MAX_BACKUP_BYTES, MAX_MAX_BACKUP_BYTES),
        session_idle_seconds=_int(env, "JARVIS_SESSION_IDLE_SECONDS", 1800, 60, 86400),
        max_sessions=_int(env, "JARVIS_MAX_SESSIONS", DEFAULT_MAX_SESSIONS, MIN_MAX_SESSIONS,
                          MAX_MAX_SESSIONS),
        voice_enabled=_bool(env, "JARVIS_VOICE_ENABLED", False),
        voice_token_file=env.get("JARVIS_VOICE_TOKEN_FILE", "").strip() or None,
        voice_offline_after_s=_float(env, "JARVIS_VOICE_OFFLINE_AFTER_S", 5.0, 2.0, 60.0),
        agent_llm_routing=_bool(env, "JARVIS_AGENT_LLM_ROUTING", False),
        agent_config_file=env.get("JARVIS_AGENT_CONFIG_FILE", "").strip() or None,
        stream_passthrough_models=_model_list(env, "JARVIS_STREAM_PASSTHROUGH_MODELS"),
    )
