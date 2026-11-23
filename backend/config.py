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
from typing import Mapping, Optional
from urllib.parse import urlsplit

RESERVED_PORTS = {8000: "reserved for the AI Job Automation project"}
LOOPBACK_HOSTNAMES = {"localhost"}
# Hosts accepted in the HTTP Host header (DNS-rebinding protection). Starlette
# keeps the brackets on IPv6 hosts, so ::1 must be listed as "[::1]".
ALLOWED_HOST_HEADERS = ("127.0.0.1", "localhost", "[::1]")
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}
# Worst-case JSON size of one character (an escaped surrogate pair) plus room
# for the rest of the request body.
BODY_BYTES_PER_CHAR = 12
BODY_OVERHEAD_BYTES = 1024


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
    )
