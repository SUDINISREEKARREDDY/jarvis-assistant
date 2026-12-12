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

Run 4 (exception E1, approved 2026-12-09): ``chat_stream`` is a separate streaming
path for ``POST /chat/stream``. ``chat``/``_chat_once`` (``stream:false``) are
unchanged. The streaming request is the same payload with ``stream:true`` (same
options, ``truncate:false``, ``shift:false``). Errors before the first text
delta follow exactly the same rules (overflow → one retry on the same model;
fallback only for fallback-eligible errors). Once text has been emitted there is
no retry and no fallback: the error is raised to the caller. The final reply is
``strip_reasoning`` of the whole streamed text, with the same empty-answer and
100,000-character checks; the deltas are a best-effort live view of it.

Run 6 (exception E6, approved 2026-12-10, streaming path only): qwen3 writes its
reasoning even with ``"think": false``, often without an opening ``<think>``, so the
Run 4 filter streamed it. ``_ThinkFilter`` now holds ALL streamed text back until
the first ``</think>`` or the normal end of the stream and releases only what
``strip_reasoning`` keeps; held text is dropped on an error or a cancel. The retry
and fallback rules are unchanged: a stream counts as started exactly when the Run 4
filter would have shown text (``_StartDetector``). The payload, ``chat``/``_chat_once``,
the final reply and what is saved are unchanged.

Run 8 (exception E7, approved 2026-12-11, streaming path only): a model listed in
``JARVIS_STREAM_PASSTHROUGH_MODELS`` (models measured not to write reasoning) starts
``_ThinkFilter`` in its "after ``</think>``" state, so its answer streams as it is
written; literal ``<think>…</think>`` blocks are still removed and a trailing partial
tag is still held. Every model NOT in that list (the default list is empty) keeps the
E6 hold-back exactly (fail closed). The payload, ``chat``/``_chat_once``,
``strip_reasoning``, the final reply, what is saved and the retry/fallback rules
(``_StartDetector``) are unchanged.

Run 9 (exception E8, approved 2026-12-12, streaming path only): the stream's lines are split at ``\\n`` only
(``_ndjson_lines``), so a raw U+0085, U+2028 or U+2029 inside a reply no longer breaks it.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Dict, List, Optional, Union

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


_OPEN, _CLOSE = "<think>", "</think>"
# The filter finds tags with the same IGNORECASE matching as ``strip_reasoning`` and on the ORIGINAL text: an index
# found in ``s.lower()`` is wrong when a letter before it changes length (U+0130 does; Run 8, found by fuzzing).
_OPEN_ANY_RE = re.compile(r"<think>", re.IGNORECASE)
_PARTIAL_TAG_RE = re.compile(r"</?(?:t(?:h(?:i(?:nk?)?)?)?)?\Z", re.IGNORECASE)
_PARTIAL_OPEN_RE = re.compile(r"<(?:t(?:h(?:i(?:nk?)?)?)?)?\Z", re.IGNORECASE)


def _tag_prefix_at(s: str) -> int:
    """Index where a possible, still incomplete ``<think>``/``</think>`` tag starts at the end of ``s``
    (case-insensitive), or ``len(s)`` if the end of ``s`` cannot be the start of a tag."""
    m = _PARTIAL_TAG_RE.search(s, max(0, len(s) - len(_CLOSE) + 1))
    return m.start() if m else len(s)


def _at(m: "Optional[re.Match[str]]") -> int:
    return m.start() if m else -1


class _ThinkFilter:
    """Live view of ``strip_reasoning`` for streamed text (Run 6, exception E6).

    qwen3 on Ollama writes its reasoning even with ``"think": false``, often WITHOUT an opening ``<think>``
    tag and ending with a stray ``</think>``. Nothing in the text says so before that tag arrives, so ALL
    text is held back until the first ``</think>`` (everything before it is reasoning and is dropped) or
    until the stream ends normally (then the held text is the answer and is released, chunk by chunk, as
    ``strip_reasoning`` would keep it). After the first ``</think>`` the answer is passed through as it
    arrives, with leading whitespace dropped, trailing whitespace and a possibly incomplete tag held back
    until more text follows, further ``<think>…</think>`` blocks removed and a later stray ``</think>``
    dropping the text before it that is still held. Held text is NEVER released on an error or a cancel.

    For a reply of the form ``[reasoning]</think>answer`` (with or without the opening tag, and with
    ``<think>…</think>`` blocks anywhere) the joined output equals ``strip_reasoning`` of the whole text
    exactly. If the model wrote a second stray ``</think>`` after answer text that was already released,
    the live text can differ from the final reply; the final ``done`` reply (``strip_reasoning``) is
    authoritative and is what is saved.

    Run 8 (E7): ``passthrough=True`` (only for a model listed in ``JARVIS_STREAM_PASSTHROUGH_MODELS``) starts in
    the "after ``</think>``" state: nothing is held back waiting for a closing tag, everything else above
    applies. The default is the E6 hold-back."""

    def __init__(self, passthrough: bool = False) -> None:
        self._held: List[str] = []                  # pre state: every chunk, kept to release them faithfully
        self._buf = ""
        self._ws = ""                               # text state: trailing whitespace held back
        # pre | start | think_lead | text | think_mid; E7: a pass-through model starts as if after </think>
        self._state = "start" if passthrough is True else "pre"

    @property
    def held_chars(self) -> int:
        return len(self._buf) + len(self._ws)

    def feed(self, s: str) -> str:
        if self._state == "pre":
            self._held.append(s)
            scan_from = max(0, len(self._buf) - len(_CLOSE) + 1)
            self._buf += s
            idx = _at(_CLOSE_TAG_RE.search(self._buf, scan_from))
            if idx < 0:
                return ""
            self._held, self._buf, self._state = [], self._buf[idx + len(_CLOSE):], "start"
            return self._run()
        self._buf += s
        return self._run()

    def _run(self) -> str:
        out: List[str] = []
        while True:
            if self._state == "start":
                head = self._buf.lstrip()
                if not head or _PARTIAL_OPEN_RE.match(head):
                    self._buf = head
                    break                                     # maybe the start of a tag: wait
                if _OPEN_ANY_RE.match(head):
                    self._buf, self._state = head[len(_OPEN):], "think_lead"
                    continue
                self._buf, self._state = head, "text"
                continue
            if self._state in ("think_lead", "think_mid"):
                idx = _at(_CLOSE_TAG_RE.search(self._buf))
                if idx < 0:
                    break
                self._buf = self._buf[idx + len(_CLOSE):]
                self._state = "start" if self._state == "think_lead" else "text"
                continue
            # text
            i_open, i_close = _at(_OPEN_ANY_RE.search(self._buf)), _at(_CLOSE_TAG_RE.search(self._buf))
            if i_close >= 0 and (i_open < 0 or i_close < i_open):
                # stray closing tag: strip_reasoning keeps only what follows it; drop what is still held
                self._buf, self._ws, self._state = self._buf[i_close + len(_CLOSE):], "", "start"
                continue
            if i_open >= 0:
                self._emit(out, self._buf[:i_open])
                self._buf, self._state = self._buf[i_open:], "think_mid"
                continue
            cut = _tag_prefix_at(self._buf)
            self._emit(out, self._buf[:cut])
            self._buf = self._buf[cut:]
            break
        return "".join(out)

    def _emit(self, out: List[str], text: str) -> None:
        if not text:
            return
        body = text.rstrip()
        if body:
            out.append(self._ws + body)
            self._ws = text[len(body):]
        else:
            self._ws += text

    def flush_chunks(self) -> List[str]:
        """The stream ended normally: what is still held, as ``strip_reasoning`` would keep it."""
        state, buf, held = self._state, self._buf, self._held
        self._held, self._buf, self._state = [], "", "done"
        if state == "pre":
            if not held or _OPEN_TAG_RE.match(buf):
                return []                                     # nothing, or an unclosed reasoning block
            chunks = list(held)
            while chunks and not chunks[0].lstrip():
                chunks.pop(0)
            while chunks and not chunks[-1].rstrip():
                chunks.pop()
            if not chunks:
                return []
            chunks[0] = chunks[0].lstrip()
            chunks[-1] = chunks[-1].rstrip()
            return chunks
        if state == "start":
            rest = buf.strip()
            return [rest] if rest else []
        if state in ("text", "think_mid"):
            # think_mid: an unclosed <think> AFTER answer text is kept by strip_reasoning, so it is released
            tail = (self._ws + buf).rstrip() if buf.strip() else ""
            self._ws = ""
            return [tail] if tail else []
        return []                                             # think_lead: unclosed reasoning

    def flush(self) -> str:
        return "".join(self.flush_chunks())


_STARTED = object()                   # private marker from _stream_once to chat_stream; never leaves this module


async def _ndjson_lines(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    """E8: the lines of Ollama's stream, split at ``\\n`` only (a trailing ``\\r`` is dropped). httpx's ``aiter_lines``
    also splits at U+0085, U+2028 and U+2029, which are ordinary characters inside a JSON string, so a reply holding
    one of them ended as ``ollama_bad_response``. Decoding whole lines keeps split characters intact."""
    buf = b""
    async for chunk in chunks:
        *lines, buf = (buf + chunk).split(b"\n")
        for line in lines:
            yield line.removesuffix(b"\r").decode("utf-8", "replace")
    if buf:
        yield buf.removesuffix(b"\r").decode("utf-8", "replace")


class _StartDetector:
    """The Run 4 streaming filter, kept ONLY to decide when a stream counts as started for the retry and
    fallback rules (``chat_stream``): exactly when the Run 4 filter would have shown the first text. Its
    output is never shown. This keeps those rules byte-for-byte as they were before E6."""

    def __init__(self) -> None:
        self._buf = ""
        self._state = "start"                        # start | think | text

    def feed(self, s: str) -> str:
        if self._state == "text":
            return s
        self._buf += s
        out = ""
        while self._state != "text":
            if self._state == "start":
                head = self._buf.lstrip()
                if not head or (len(head) < 7 and "<think>".startswith(head.lower())):
                    return out                       # maybe the start of a tag: wait
                if head.lower().startswith("<think>"):
                    self._buf, self._state = head[7:], "think"
                    continue
                out, self._buf, self._state = head, "", "text"
                return out
            idx = self._buf.lower().find("</think>")
            if idx < 0:
                return out
            self._buf, self._state = self._buf[idx + 8:], "start"
        return out

    def flush(self) -> str:
        rest, self._buf = self._buf, ""
        return rest.lstrip() if self._state == "start" else ""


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

    async def chat_stream(self, plan: "PromptPlan") -> AsyncIterator[Union[str, ChatResult]]:
        """Stream ``plan``: yields text deltas (str), then exactly one ``ChatResult`` (the final reply).

        Before the first delta the rules of ``chat`` apply unchanged (overflow → one retry with fewer
        history turns on the SAME model; fallback-eligible errors → the fallback model, never back).
        After a delta has been emitted, any error is raised as it is: no retry, no fallback."""
        from backend.context import plan_retry

        models = [self._settings.primary_model]
        if self._settings.fallback_model:
            models.append(self._settings.fallback_model)
        i, retried = 0, False
        while True:
            emitted = False
            try:
                async for item in self._stream_once(models[i], plan):
                    if item is _STARTED:
                        emitted = True                       # the model has begun its reply (Run 4 rule)
                        continue
                    if isinstance(item, _Reply):
                        yield ChatResult(text=item.text, model=models[i], fallback_used=(i == 1), plan=plan,
                                         retried=retried, finish_reason=item.finish_reason,
                                         prompt_tokens=item.prompt_tokens,
                                         completion_tokens=item.completion_tokens)
                        return
                    emitted = True
                    yield item
                raise OllamaBadResponse()                       # unreachable: _stream_once ends with a reply
            except ContextOverflow as overflow:
                if retried or emitted:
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
                if not emitted and i == 0 and len(models) > 1 and error.fallback_eligible:
                    logger.warning("primary model %s failed (%s); trying fallback %s",
                                   models[0], error.code, models[1])
                    i = 1                                    # keeps the current plan
                    continue
                raise

    def _passthrough(self, model: str) -> bool:
        """E7: True only for a model listed in ``JARVIS_STREAM_PASSTHROUGH_MODELS`` (``x`` = ``x:latest``)."""
        listed = {_normalise_model_name(m) for m in self._settings.stream_passthrough_models}
        return _normalise_model_name(model) in listed

    async def _stream_once(self, model: str, plan: "PromptPlan") -> AsyncIterator[Union[str, _Reply, object]]:
        """One streaming request (NDJSON lines). Yields ``_STARTED`` once (when the Run 4 filter would have
        shown text), deltas (reasoning held back, see ``_ThinkFilter``; E7: passed through as they arrive for
        a listed model), then one ``_Reply``."""
        from backend.context import NUM_CTX, RESPONSE_RESERVE

        payload: Dict[str, Any] = {
            "model": model,
            "messages": plan.messages(),
            "stream": True,
            "think": False,
            "truncate": False,
            "shift": False,
            "options": {"num_ctx": NUM_CTX, "num_predict": RESPONSE_RESERVE},
        }
        parts: List[str] = []
        shown = 0
        done: Optional[Dict[str, Any]] = None
        filt = _ThinkFilter(passthrough=self._passthrough(model))         # E7: listed models only
        start, started = _StartDetector(), False
        try:
            async with self._client.stream("POST", "/api/chat", json=payload) as response:
                if response.status_code >= 400:
                    await response.aread()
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
                    logger.error("ollama error model=%s status=%d", model, response.status_code)
                    raise OllamaError()
                async for line in _ndjson_lines(response.aiter_bytes()):      # E8: split at \n only
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        obj = None
                    if not isinstance(obj, dict):
                        logger.error("ollama bad stream line model=%s", model)
                        raise OllamaBadResponse()
                    if "error" in obj:
                        logger.error("ollama stream error model=%s", model)
                        raise OllamaError()
                    message = obj.get("message")
                    content = message.get("content", "") if isinstance(message, dict) else ""
                    if not isinstance(content, str):
                        logger.error("ollama bad stream content model=%s", model)
                        raise OllamaBadResponse()
                    if content:
                        parts.append(content)
                        if not started and start.feed(content):
                            started = True
                            yield _STARTED                   # retry/fallback rules: as if text was shown
                        out = filt.feed(content)
                        shown += len(out)
                        if shown + filt.held_chars > MAX_REPLY_CHARS:
                            logger.error("ollama reply too long model=%s chars=%d", model,
                                         shown + filt.held_chars)
                            raise OllamaBadResponse()
                        if out:
                            yield out
                    if obj.get("done") is True:
                        done = obj
                        break
        except httpx.ConnectTimeout as exc:
            logger.error("ollama connect timeout model=%s", model)
            raise OllamaUnavailable() from exc
        except httpx.TimeoutException as exc:
            logger.error("ollama timeout model=%s type=%s", model, type(exc).__name__)
            raise OllamaTimeout() from exc
        except httpx.TransportError as exc:
            logger.error("ollama unreachable model=%s type=%s", model, type(exc).__name__)
            raise OllamaUnavailable() from exc

        if done is None:
            logger.error("ollama stream ended without done model=%s", model)
            raise OllamaBadResponse()
        answer = strip_reasoning("".join(parts))
        if not answer:
            logger.error("ollama empty answer model=%s", model)
            raise OllamaBadResponse()
        if len(answer) > MAX_REPLY_CHARS:
            logger.error("ollama reply too long model=%s chars=%d", model, len(answer))
            raise OllamaBadResponse()
        for tail in filt.flush_chunks():                 # held text, released only on a normal end
            yield tail
        finish = "length" if done.get("done_reason") == "length" else "stop"
        yield _Reply(answer, finish, _count(done.get("prompt_eval_count")), _count(done.get("eval_count")))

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
