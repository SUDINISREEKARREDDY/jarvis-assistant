"""Security fixes: Host allowlist, no leaking internals, docs off by default, request IDs, log privacy."""
import httpx
import pytest

pytestmark = pytest.mark.anyio

LEAK_MARKERS = ["11434", "127.0.0.1:11434", "/api/chat", "/Users/secret", "Traceback",
                "httpx", "ConnectError", "mozilla.org", "Timeout(", "Error(", "timed out",
                "connection attempts"]


# --- DNS rebinding / Host header -------------------------------------------- #
@pytest.mark.parametrize("host", ["evil.example.com", "attacker.test:8001", "192.168.1.5:8001",
                                  "127.0.0.1.evil.com", "localhost.evil.com"])
async def test_foreign_host_header_rejected(client, fake_ollama, host):
    r = await client.post("/chat", json={"message": "hi"}, headers={"host": host})
    assert r.status_code == 400
    assert fake_ollama.calls == []
    r = await client.get("/", headers={"host": host})
    assert r.status_code == 400


@pytest.mark.parametrize("host", ["127.0.0.1:8001", "localhost:8001", "127.0.0.1", "LOCALHOST:8001"])
async def test_local_host_headers_allowed(client, host):
    r = await client.get("/", headers={"host": host})
    assert r.status_code == 200


async def test_rejected_host_still_gets_request_id(client):
    r = await client.get("/", headers={"host": "evil.example.com"})
    assert len(r.headers["x-request-id"]) == 16


# --- API docs ---------------------------------------------------------------- #
@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_docs_disabled_by_default(client, path):
    assert (await client.get(path)).status_code == 404


async def test_docs_can_be_enabled(make_client):
    async with make_client(enable_docs=True) as c:
        assert (await c.get("/openapi.json")).status_code == 200
        assert (await c.get("/docs")).status_code == 200


# --- Error messages never leak internals ------------------------------------- #
def _assert_no_leak(response: httpx.Response) -> None:
    for marker in LEAK_MARKERS:
        assert marker not in response.text, f"leaked {marker!r}: {response.text}"


@pytest.mark.parametrize("behaviour", [
    httpx.ConnectError("All connection attempts failed"),
    httpx.ReadTimeout("timed out"),
    404,
    500,
])
async def test_upstream_errors_are_generic(make_client, fake_ollama, behaviour):
    fake_ollama.chat_behaviour = {"qwen3:4b": behaviour, "llama3.2:3b": behaviour}
    async with make_client() as c:
        r = await c.post("/chat", json={"message": "hi"})
    assert r.status_code in (502, 503, 504)
    body = r.json()
    assert set(body) == {"detail", "code", "request_id"}
    assert body["request_id"] == r.headers["x-request-id"]
    _assert_no_leak(r)


async def test_unhandled_exception_is_generic(make_client, fake_ollama):
    def explode(request):
        raise RuntimeError("secret internal state /Users/secret/path")

    fake_ollama.chat_behaviour["qwen3:4b"] = explode
    async with make_client(raise_app_exceptions=False) as c:
        r = await c.post("/chat", json={"message": "hi"})
    assert r.status_code == 500
    assert r.json()["code"] == "internal_error"
    assert "secret" not in r.text
    _assert_no_leak(r)


async def test_health_does_not_leak_ollama_url(make_client, fake_ollama):
    fake_ollama.tags_error = httpx.ConnectError("refused 127.0.0.1:11434")
    async with make_client() as c:
        r = await c.get("/health")
    _assert_no_leak(r)


# --- Request IDs ----------------------------------------------------------- #
async def test_request_ids_unique_and_not_client_controlled(client):
    r1 = await client.get("/", headers={"x-request-id": "attacker\ninjected"})
    r2 = await client.get("/")
    assert r1.headers["x-request-id"] != "attacker\ninjected"
    assert r1.headers["x-request-id"] != r2.headers["x-request-id"]


# --- Logs: errors recorded server-side, prompts never logged ----------------- #
async def test_logs_record_errors_without_prompt_content(make_client, fake_ollama, jarvis_logs):
    secret = "my bank PIN is 4921"
    fake_ollama.chat_behaviour = {"qwen3:4b": 500, "llama3.2:3b": httpx.ReadTimeout("t")}
    async with make_client() as c:
        r = await c.post("/chat", json={"message": secret})
    assert r.status_code == 504
    assert "status=500" in jarvis_logs.text
    assert "ollama timeout" in jarvis_logs.text
    assert secret not in jarvis_logs.text
    # Every error line is tagged with the same request ID the client received.
    rid = r.headers["x-request-id"]
    error_records = [rec for rec in jarvis_logs.records if rec.levelname == "ERROR"]
    assert error_records and all(rec.request_id == rid for rec in error_records)


async def test_successful_chat_logs_lengths_not_text(client, fake_ollama, jarvis_logs):
    await client.post("/chat", json={"message": "tell me a secret thing"})
    assert "chars_in=22" in jarvis_logs.text
    assert "secret thing" not in jarvis_logs.text
    assert "Hello from qwen" not in jarvis_logs.text


async def test_access_log_omits_query_string(client, jarvis_logs):
    await client.get("/?token=abc123")
    assert "abc123" not in jarvis_logs.text
    assert "GET / -> 200" in jarvis_logs.text


# --- Proxy environment variables cannot redirect prompts -------------------- #
@pytest.mark.parametrize("var", ["HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"])
async def test_proxy_env_vars_ignored(monkeypatch, var):
    # httpx only reads proxy env vars when no custom transport is given, so this
    # builds the real (un-mocked) client. ``_mounts`` holds proxy routes.
    from backend.config import Settings
    from backend.ollama_service import OllamaService

    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(var, "http://127.0.0.1:9")

    control = httpx.AsyncClient(trust_env=True)  # proves the env var would take effect
    service = OllamaService(Settings())
    try:
        assert control._mounts, "sanity: a default client should pick up the proxy"
        assert service.client._mounts == {}, "JARVIS client must ignore proxy env vars"
    finally:
        await control.aclose()
        await service.aclose()


# --- More Host-header cases --------------------------------------------------- #
@pytest.mark.parametrize("host", ["", " ", "127.0.0.1:8001@evil.com", "evil.com#127.0.0.1",
                                  "127.0.0.1 evil.com", "0.0.0.0:8001", "[::2]:8001", "127.1:8001"])
async def test_malformed_or_tricky_host_rejected(client, fake_ollama, host):
    r = await client.post("/chat", json={"message": "hi"}, headers={"host": host})
    assert r.status_code == 400
    assert fake_ollama.calls == []


async def test_ipv6_loopback_host_allowed(client):
    r = await client.get("/", headers={"host": "[::1]:8001"})
    assert r.status_code == 200


# --- Every error has the same safe shape ------------------------------------- #
async def _trigger(kind, make_client, fake_ollama):
    if kind == 404:
        async with make_client() as c:
            return await c.get("/missing")
    if kind == 405:
        async with make_client() as c:
            return await c.put("/chat")
    if kind == 413:
        async with make_client() as c:
            return await c.post("/chat", json={"message": "a" * 200_000})
    if kind == 422:
        async with make_client() as c:
            return await c.post("/chat", json={"message": ""})
    if kind == 429:
        async with make_client(max_concurrent_chats=1) as c:
            await c.app.state.chat_slots.acquire()
            return await c.post("/chat", json={"message": "hi"})
    behaviour = {502: 500, 503: httpx.ConnectError("x"), 504: httpx.ReadTimeout("x")}
    if kind in behaviour:
        fake_ollama.chat_behaviour = {"qwen3:4b": behaviour[kind], "llama3.2:3b": behaviour[kind]}
        async with make_client() as c:
            return await c.post("/chat", json={"message": "hi"})
    def boom(request):
        raise RuntimeError("x")
    fake_ollama.chat_behaviour["qwen3:4b"] = boom
    async with make_client(raise_app_exceptions=False) as c:
        return await c.post("/chat", json={"message": "hi"})


@pytest.mark.parametrize("kind", [404, 405, 413, 422, 429, 502, 503, 504, 500])
async def test_every_error_has_safe_uniform_shape(make_client, fake_ollama, kind):
    r = await _trigger(kind, make_client, fake_ollama)
    assert r.status_code == kind
    assert r.headers["content-type"] == "application/json"
    body = r.json()
    assert {"detail", "code", "request_id"} <= set(body)
    assert set(body) - {"detail", "code", "request_id", "errors"} == set()
    assert isinstance(body["detail"], str) and isinstance(body["code"], str)
    assert len(body["request_id"]) == 16
    _assert_no_leak(r)
