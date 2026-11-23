"""Input validation and request-size limits."""
import json

import pytest

from backend.main import error_response
from backend.middleware import BodySizeLimitMiddleware

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("message", ["", "   ", "\n\t "])
async def test_empty_or_blank_message_rejected(client, fake_ollama, message):
    r = await client.post("/chat", json={"message": message})
    assert r.status_code == 422
    assert r.json()["code"] == "invalid_request"
    assert fake_ollama.calls == []


@pytest.mark.parametrize("message", ["hi\x00there", "bell\x07", "esc\x1b[31m", "del\x7f"])
async def test_control_characters_rejected(client, fake_ollama, message):
    r = await client.post("/chat", json={"message": message})
    assert r.status_code == 422
    assert fake_ollama.calls == []


async def test_lone_surrogate_rejected_not_500(client, fake_ollama):
    # Valid JSON, but not encodable as UTF-8: previously would crash when sent to Ollama.
    r = await client.post("/chat", content=b'{"message": "bad \\ud800 text"}',
                          headers={"content-type": "application/json"})
    assert r.status_code == 422
    assert fake_ollama.calls == []


async def test_message_at_limit_accepted(make_client, fake_ollama):
    async with make_client(max_message_chars=50) as c:
        r = await c.post("/chat", json={"message": "x" * 50})
    assert r.status_code == 200


async def test_message_over_limit_rejected(make_client, fake_ollama):
    async with make_client(max_message_chars=50) as c:
        r = await c.post("/chat", json={"message": "x" * 51})
    assert r.status_code == 422
    assert r.json()["code"] == "message_too_long"
    assert fake_ollama.calls == []


async def test_default_limit_is_8000_chars(client, fake_ollama):
    r = await client.post("/chat", json={"message": "y" * 8001})
    assert r.status_code == 422 and r.json()["code"] == "message_too_long"


@pytest.mark.parametrize("body", [{}, {"message": 5}, {"message": None}, {"message": ["a"]},
                                  {"message": "hi", "extra": 1}])
async def test_bad_shapes_rejected(client, body):
    r = await client.post("/chat", json=body)
    assert r.status_code == 422


async def test_malformed_json_rejected(client):
    r = await client.post("/chat", content=b'{"message": ', headers={"content-type": "application/json"})
    assert r.status_code == 422


async def test_text_plain_rejected_csrf_guard(client, fake_ollama):
    r = await client.post("/chat", content=b'{"message":"hi"}', headers={"content-type": "text/plain"})
    assert r.status_code == 422
    assert fake_ollama.calls == []


async def test_validation_error_does_not_echo_input(client):
    secret = "my-private-text-123"
    r = await client.post("/chat", json={"message": secret, "extra": secret})
    assert r.status_code == 422
    assert secret not in r.text


async def test_large_body_rejected_with_413(client, fake_ollama):
    r = await client.post("/chat", json={"message": "a" * 2_000_000})
    assert r.status_code == 413
    assert r.json()["code"] == "payload_too_large"
    assert fake_ollama.calls == []


async def test_chunked_body_without_length_is_counted(client, fake_ollama):
    async def stream():
        yield b'{"message": "'
        for _ in range(200):  # 200 KiB, above the 128 KiB default cap
            yield b"a" * 1024
        yield b'"}'

    r = await client.post("/chat", content=stream(), headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert fake_ollama.calls == []


async def _raw_asgi_call(app, headers, body=b""):
    sent = []
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/chat", "headers": headers,
             "query_string": b"", "state": {"request_id": "test"}}
    await app(scope, receive, send)
    return sent


async def _dummy_app(scope, receive, send):
    raise AssertionError("inner app must not be reached")


@pytest.mark.parametrize("value", [b"abc", b"-1"])
async def test_invalid_content_length_rejected(value):
    mw = BodySizeLimitMiddleware(_dummy_app, max_bytes=1024, error_response=error_response)
    sent = await _raw_asgi_call(mw, [(b"content-length", value)])
    assert sent[0]["status"] == 400
    assert json.loads(sent[1]["body"])["code"] == "invalid_content_length"


async def test_false_small_content_length_still_counted():
    async def reading_app(scope, receive, send):
        await receive()
        raise AssertionError("should have been stopped")

    mw = BodySizeLimitMiddleware(reading_app, max_bytes=1024, error_response=error_response)
    sent = await _raw_asgi_call(mw, [(b"content-length", b"10")], body=b"a" * 5000)
    assert sent[0]["status"] == 413


# --- Whitespace / invisible-only messages ------------------------------------ #
@pytest.mark.parametrize("message", [
    "\u00a0",              # no-break space
    "\u3000\u2003",        # ideographic + em space
    "\r\n\r\n",
    "\u200b\u200b",        # zero-width space (not removed by str.strip)
    "\ufeff",              # byte-order mark
    " \u200d\u2060 ",      # zero-width joiner + word joiner
])
async def test_whitespace_or_invisible_only_rejected(client, fake_ollama, message):
    r = await client.post("/chat", json={"message": message})
    assert r.status_code == 422
    assert r.json()["errors"][0]["msg"].endswith("message must not be empty")
    assert fake_ollama.calls == []


async def test_invisible_chars_inside_real_text_kept(client, fake_ollama):
    family = "\U0001F468\u200d\U0001F469\u200d\U0001F467"  # emoji joined with ZWJ
    r = await client.post("/chat", json={"message": f"who is {family}?"})
    assert r.status_code == 200
    assert fake_ollama.calls[0]["messages"][1]["content"] == f"who is {family}?"


# --- Oversized messages: char limit and byte limit agree --------------------- #
async def test_max_length_emoji_message_not_rejected_as_oversized(client, fake_ollama):
    # 8000 emoji, ASCII-escaped (12 bytes each) = ~96 KB: must reach the model, not get 413.
    body = json.dumps({"message": "\U0001F600" * 8000})
    assert len(body) > 65536
    r = await client.post("/chat", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 200


async def test_emoji_message_over_char_limit_gets_422_not_413(client, fake_ollama):
    body = json.dumps({"message": "\U0001F600" * 8001})
    r = await client.post("/chat", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 422 and r.json()["code"] == "message_too_long"


async def test_body_exactly_at_limit_passes_body_check(make_client, fake_ollama):
    async with make_client(max_message_chars=100, max_body_bytes=2224) as c:
        prefix, suffix = b'{"message": "', b'"}'
        filler = b" " * (2224 - len(prefix) - len(suffix) - 2)
        body = prefix + b"hi" + filler + suffix          # exactly 2224 bytes, trailing spaces stripped
        assert len(body) == 2224
        r = await c.post("/chat", content=body, headers={"content-type": "application/json"})
        assert r.status_code == 200
        r = await c.post("/chat", content=body[:-2] + b' "}', headers={"content-type": "application/json"})
        assert r.status_code == 413   # one byte over


async def test_oversized_rejected_before_json_parsing(client, fake_ollama):
    # Not even valid JSON: the size check must win, proving the body is never parsed.
    r = await client.post("/chat", content=b"x" * 300_000, headers={"content-type": "application/json"})
    assert r.status_code == 413
