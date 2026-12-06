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

P1 (design §8.5, §8.7, §12; S9):
* Every request carries ``truncate:false``, ``shift:false`` and
  ``options.num_ctx``/``num_predict`` so an over-long prompt is refused instead
  of being cut silently, and a reply is capped at the response reserve.
* ``classify_overflow`` is the ONE place that recognises Ollama's context
  overflow error. It matches the exact body measured live at S8 (V2, Ollama
  0.34.2): HTTP 400 with ``{"error": "<JSON text>"}`` whose JSON has
  ``error.type == "exceed_context_size_error"``, ``n_prompt_tokens`` and
  ``n_ctx``. Anything else follows the normal error path.
* On overflow the request is retried once on the SAME model with strictly
  fewer history turns (``context.plan_retry``). Overflow never triggers the
  fallback model. At most 3 calls per request, never back to the primary.
* A reply longer than 100,000 characters (after reasoning is removed) is an
  unusable response (``ollama_bad_response``).
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import httpx

from backend.config import Settings
from backend.limits import CONTENT_MAX_CHARS

if TYPE_CHECKING:                      # backend.context imports SYSTEM_PROMPT from this module
    from backend.context import OverflowInfo, PromptPlan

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


class ContextOverflow(OllamaError):
    """The prompt does not fit the model's context. Never triggers the fallback model."""

    status_code = 422
    code = "context_overflow"
    public_message = ("This message plus your saved memories is too long for the model's context. "
                      "Shorten the message or remove some memories.")
    fallback_eligible = False

    def __init__(self, info: "OverflowInfo") -> None:
        super().__init__()
        self.info = info


MAX_REPLY_CHARS = CONTENT_MAX_CHARS          # 100,000: the stored-message and scanner limit
MAX_SANE_PROMPT_TOKENS = 10_000_000
OVERFLOW_STATUS = 400                        # S8 V2, Ollama 0.34.2
OVERFLOW_TYPE = "exceed_context_size_error"


@dataclass(frozen=True)
class ChatResult:
    text: str
    model: str
    fallback_used: bool
    plan: Optional["PromptPlan"] = None      # the plan that produced the reply
    retried: bool = False                    # an overflow retry happened
    finish_reason: str = "stop"              # "length" when generation hit num_predict
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


@dataclass(frozen=True)
class _Reply:
    text: str
    finish_reason: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]


def _count(value: Any) -> Optional[int]:
    """A token count from Ollama, or None if it is missing or not a plain non-negative int."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def classify_overflow(status: int, body: Any) -> Optional["OverflowInfo"]:
    """Recognise Ollama's context-overflow error. Returns None for anything else.

    Matched to the exact body recorded at S8 (V2) for qwen3:4b and llama3.2:3b:
      HTTP 400  {"error":"{\"error\":{\"code\":400,\"message\":\"request (6011 tokens)
      exceeds the available context size (4096 tokens), try increasing it\",
      \"type\":\"exceed_context_size_error\",\"n_prompt_tokens\":6011,\"n_ctx\":4096}}"}
    Counts are used only if sane: 0 < n_prompt_tokens <= 10,000,000 and n_ctx (if present)
    equals NUM_CTX; otherwise the overflow is still recognised but without counts.
    """
    from backend.context import NUM_CTX, OverflowInfo

    if status != OVERFLOW_STATUS or not isinstance(body, dict):
        return None
    raw = body.get("error")
    if not isinstance(raw, str):
        return None
    try:
        inner = json.loads(raw)
    except ValueError:
        return None
    err = inner.get("error") if isinstance(inner, dict) else None
    if not isinstance(err, dict) or err.get("type") != OVERFLOW_TYPE:
        return None
    tokens = _count(err.get("n_prompt_tokens"))
    limit = _count(err.get("n_ctx"))
    if "n_ctx" in err and limit != NUM_CTX:
        return OverflowInfo(None, None)
    if tokens is None or not 0 < tokens <= MAX_SANE_PROMPT_TOKENS:
        return OverflowInfo(None, limit)
    return OverflowInfo(tokens, limit)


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

    async def chat(self, plan: "PromptPlan") -> ChatResult:
        """Send ``plan``; on overflow retry once with fewer history turns (design §8.5)."""
        from backend.context import plan_retry

        models = [self._settings.primary_model]
        if self._settings.fallback_model:
            models.append(self._settings.fallback_model)
        i, retried = 0, False
        while True:
            try:
                r = await self._chat_once(models[i], plan)
                return ChatResult(text=r.text, model=models[i], fallback_used=(i == 1), plan=plan,
                                  retried=retried, finish_reason=r.finish_reason,
                                  prompt_tokens=r.prompt_tokens, completion_tokens=r.completion_tokens)
            except ContextOverflow as overflow:
                if retried:
                    logger.warning("context overflow after retry model=%s", models[i])
                    raise
                nxt = plan_retry(plan, overflow.info)
                if nxt is None:
                    logger.warning("context overflow with no history to remove model=%s", models[i])
                    raise
                logger.info("context overflow model=%s prompt_tokens=%s history_turns=%d->%d; retrying",
                            models[i], overflow.info.prompt_tokens, len(plan.history), len(nxt.history))
                plan, retried = nxt, True                    # SAME model; never fall back on overflow
            except OllamaError as error:
                if i == 0 and len(models) > 1 and error.fallback_eligible:
                    logger.warning("primary model %s failed (%s); trying fallback %s",
                                   models[0], error.code, models[1])
                    i = 1                                    # keeps the current plan
                    continue
                raise

    async def _chat_once(self, model: str, plan: "PromptPlan") -> _Reply:
        from backend.context import NUM_CTX, RESPONSE_RESERVE

        payload: Dict[str, Any] = {
            "model": model,
            "messages": plan.messages(),
            "stream": False,
            "think": False,
            "truncate": False,
            "shift": False,
            "options": {"num_ctx": NUM_CTX, "num_predict": RESPONSE_RESERVE},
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

        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = None
            info = classify_overflow(response.status_code, body)
            if info is not None:
                logger.warning("ollama context overflow model=%s prompt_tokens=%s n_ctx=%s",
                               model, info.prompt_tokens, info.context_limit)
                raise ContextOverflow(info)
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
        if len(answer) > MAX_REPLY_CHARS:
            logger.error("ollama reply too long model=%s chars=%d", model, len(answer))
            raise OllamaBadResponse()
        finish = "length" if data.get("done_reason") == "length" else "stop"
        return _Reply(answer, finish, _count(data.get("prompt_eval_count")),
                      _count(data.get("eval_count")))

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
