"""Client for the local Ollama server.

Design notes:
* One shared ``httpx.AsyncClient`` per app (created in the FastAPI lifespan) so
  connections are pooled instead of rebuilt on every request.
* ``trust_env=False`` stops proxy environment variables (HTTP_PROXY, ALL_PROXY...)
  from routing prompts through a proxy; prompts only ever go to the loopback
  Ollama URL validated in ``config.py``.
* Failures are mapped to typed errors with fixed, user-safe messages. Raw
  exception text, URLs and Ollama's own error bodies are never returned to
  clients; they are summarised in server logs without prompt content.
* Fallback to the backup model happens only when retrying can help (model
  missing, Ollama returned an error, or an unusable response). It is NOT
  attempted when Ollama is unreachable (the backup runs on the same server) or
  on timeouts (that would double the user's wait).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx

from backend.config import Settings

logger = logging.getLogger("jarvis.ollama")

SYSTEM_PROMPT = (
    "You are JARVIS, a concise and helpful local AI assistant. "
    "Answer directly. Do not reveal private reasoning."
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CLOSE_TAG_RE = re.compile(r"</think>", re.IGNORECASE)
_OPEN_TAG_RE = re.compile(r"\s*<think>", re.IGNORECASE)


class OllamaError(Exception):
    """Base error. ``public_message`` is safe to show to the user."""

    status_code = 502
    code = "ollama_error"
    public_message = "The language model returned an error."
    fallback_eligible = True


class OllamaUnavailable(OllamaError):
    status_code = 503
    code = "ollama_unavailable"
    public_message = "The local language model service is not reachable. Is Ollama running?"
    fallback_eligible = False


class OllamaTimeout(OllamaError):
    status_code = 504
    code = "ollama_timeout"
    public_message = "The language model took too long to respond."
    fallback_eligible = False


class ModelNotFound(OllamaError):
    status_code = 502
    code = "model_not_found"
    public_message = "The configured language model is not installed in Ollama."


class OllamaBadResponse(OllamaError):
    status_code = 502
    code = "ollama_bad_response"
    public_message = "The language model returned an unusable response."


@dataclass(frozen=True)
class ChatResult:
    text: str
    model: str
    fallback_used: bool


def strip_reasoning(text: str) -> str:
    """Remove <think> reasoning so it never reaches the interface."""
    text = _THINK_BLOCK_RE.sub("", text)
    # Stray closing tag (opening tag was implied by the chat template): keep only
    # what follows the last one.
    text = _CLOSE_TAG_RE.split(text)[-1]
    if _OPEN_TAG_RE.match(text):
        # Unclosed reasoning block: everything after it is reasoning.
        return ""
    return text.strip()


def _normalise_model_name(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


class OllamaService:
    def __init__(self, settings: Settings, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            base_url=settings.ollama_base_url,
            timeout=httpx.Timeout(
                settings.request_timeout,
                connect=settings.connect_timeout,
            ),
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )

    @property
    def client(self) -> httpx.AsyncClient:
        return self._client

    async def aclose(self) -> None:
        await self._client.aclose()

    async def chat(self, message: str) -> ChatResult:
        primary = self._settings.primary_model
        fallback = self._settings.fallback_model
        try:
            return ChatResult(await self._chat_once(primary, message), primary, False)
        except OllamaError as error:
            if not (fallback and error.fallback_eligible):
                raise
            logger.warning("primary model %s failed (%s); trying fallback %s", primary, error.code, fallback)
        return ChatResult(await self._chat_once(fallback, message), fallback, True)

    async def _chat_once(self, model: str, message: str) -> str:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": message},
            ],
            "stream": False,
            "think": False,
        }
        try:
            response = await self._client.post("/api/chat", json=payload)
        except httpx.ConnectTimeout as exc:
            logger.error("ollama connect timeout model=%s", model)
            raise OllamaUnavailable() from exc
        except httpx.TimeoutException as exc:
            logger.error("ollama timeout model=%s type=%s", model, type(exc).__name__)
            raise OllamaTimeout() from exc
        except httpx.TransportError as exc:
            logger.error("ollama unreachable model=%s type=%s", model, type(exc).__name__)
            raise OllamaUnavailable() from exc

        if response.status_code == 404:
            logger.error("ollama model not found model=%s", model)
            raise ModelNotFound()
        if response.status_code >= 400:
            logger.error("ollama error model=%s status=%d", model, response.status_code)
            raise OllamaError()

        try:
            data = response.json()
            content = data["message"]["content"]
            if not isinstance(content, str):
                raise TypeError("content is not a string")
        except (ValueError, KeyError, TypeError) as exc:
            logger.error("ollama bad response model=%s type=%s", model, type(exc).__name__)
            raise OllamaBadResponse() from exc

        answer = strip_reasoning(content)
        if not answer:
            logger.error("ollama empty answer model=%s", model)
            raise OllamaBadResponse()
        return answer

    async def health(self) -> Dict[str, Any]:
        """Report whether Ollama is reachable and which configured models are installed."""
        primary = self._settings.primary_model
        fallback = self._settings.fallback_model
        installed: Optional[set] = None
        try:
            response = await self._client.get("/api/tags", timeout=self._settings.health_timeout)
            response.raise_for_status()
            models: List[Dict[str, Any]] = response.json()["models"]
            installed = {_normalise_model_name(str(m["name"])) for m in models}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("health check failed type=%s", type(exc).__name__)

        def entry(name: Optional[str]) -> Optional[Dict[str, Any]]:
            if name is None:
                return None
            return {
                "name": name,
                "installed": bool(installed and _normalise_model_name(name) in installed),
            }

        primary_entry = entry(primary)
        fallback_entry = entry(fallback)
        if installed is None:
            status = "unavailable"
        elif primary_entry and primary_entry["installed"]:
            status = "ok"
        elif fallback_entry and fallback_entry["installed"]:
            status = "degraded"
        else:
            status = "unavailable"
        return {
            "status": status,
            "ollama": "reachable" if installed is not None else "unreachable",
            "models": {"primary": primary_entry, "fallback": fallback_entry},
        }
