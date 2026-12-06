"""S10: OriginGuard (design §7.1): cross-site state-changing requests are refused."""
from __future__ import annotations

import pytest

from backend.errors import CATALOGUE
from p1_support import new_session, say

pytestmark = pytest.mark.anyio
DETAIL = CATALOGUE["forbidden_origin"][1]
GOOD = ["http://127.0.0.1:8001", "http://localhost:8001", "http://[::1]:8001"]
BAD = ["null", "http://evil.example", "http://127.0.0.1:8000", "http://127.0.0.1:18001",
       "https://127.0.0.1:8001", "http://127.0.0.1:8001/", "HTTP://127.0.0.1:8001",
       "http://127.0.0.1", "http://localhost.evil.example:8001", "", "http://127.0.0.1:8001 "]


def _refused(r):
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["code"] == "forbidden_origin" and body["detail"] == DETAIL and body["request_id"]
    assert not any(h.lower().startswith("access-control-") for h in r.headers)


@pytest.mark.parametrize("origin", GOOD)
async def test_same_origin_allowed(client, origin):
    r = await client.post("/sessions", json={}, headers={"Origin": origin})
    assert r.status_code == 201
    r = await client.post("/chat", json={"message": "hi"}, headers={"Origin": origin})
    assert r.status_code == 200


@pytest.mark.parametrize("origin", BAD)
@pytest.mark.parametrize("path", ["/chat", "/sessions"])
async def test_foreign_origin_refused(client, fake_ollama, origin, path):
    _refused(await client.post(path, json={"message": "hi"}, headers={"Origin": origin}))
    assert fake_ollama.calls == [] and len(client.app.state.sessions) == 0


@pytest.mark.parametrize("site,ok", [("same-origin", True), ("none", True), ("same-site", False),
                                     ("cross-site", False), ("weird", False)])
async def test_sec_fetch_site_without_origin(client, site, ok):
    r = await client.post("/sessions", json={}, headers={"Sec-Fetch-Site": site})
    if ok:
        assert r.status_code == 201
    else:
        _refused(r)


async def test_origin_wins_over_sec_fetch_site(client):
    r = await client.post("/sessions", json={}, headers={"Origin": GOOD[0], "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 201
    _refused(await client.post("/sessions", json={},
                               headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "same-origin"}))


async def test_no_headers_allowed(client):
    assert (await client.post("/sessions", json={})).status_code == 201


@pytest.mark.parametrize("name", ["origin", "sec-fetch-site"])
async def test_duplicate_headers_refused(client, name):
    value = GOOD[0] if name == "origin" else "same-origin"
    headers = [(name, value), (name, value)]
    _refused(await client.post("/sessions", json={}, headers=headers))


async def test_every_state_changing_endpoint_is_guarded(client):
    sid = await new_session(client)
    await say(client, sid)
    evil = {"Origin": "http://evil.example"}
    _refused(await client.post(f"/sessions/{sid}/end", headers=evil))
    assert (await client.get(f"/sessions/{sid}")).json()["state"] == "active"
    await client.post(f"/sessions/{sid}/end")
    _refused(await client.post(f"/sessions/{sid}/decision", json={"save": True}, headers=evil))
    assert (await client.get(f"/sessions/{sid}")).json()["state"] == "ended"
    for method in ("PUT", "PATCH", "DELETE"):
        _refused(await client.request(method, "/sessions", headers=evil))


async def test_safe_methods_pass_with_any_origin(client):
    evil = {"Origin": "http://evil.example"}
    assert (await client.get("/", headers=evil)).status_code == 200
    r = await client.get("/health", headers=evil)
    assert r.status_code in (200, 503)
    assert not any(h.lower().startswith("access-control-") for h in r.headers)


async def test_preflight_gets_no_cors_headers(client):
    r = await client.options("/chat", headers={"Origin": "http://evil.example",
                                               "Access-Control-Request-Method": "POST"})
    assert not any(h.lower().startswith("access-control-") for h in r.headers)


async def test_refused_before_body_is_read(client):
    big = b"x" * (client.app.state.settings.max_body_bytes + 10)
    r = await client.post("/chat", content=big, headers={"Origin": "http://evil.example",
                                                         "content-type": "application/json"})
    _refused(r)                                 # 403, not 413: the guard runs first


async def test_untrusted_host_still_400_first(client):
    r = await client.post("/chat", json={"message": "x"},
                          headers={"Host": "evil.example", "Origin": "http://evil.example"})
    assert r.status_code == 400


async def test_header_value_never_logged(client, jarvis_logs):
    marker = "http://origin-marker-71c2.example"
    _refused(await client.post("/sessions", json={}, headers={"Origin": marker}))
    assert "origin-marker-71c2" not in jarvis_logs.text
    assert "cross-site request rejected method=POST reason=foreign" in jarvis_logs.text


async def test_guard_uses_configured_port(make_client):
    async with make_client(port=18001, base_url="http://127.0.0.1:18001") as c:
        assert (await c.post("/sessions", json={}, headers={"Origin": "http://127.0.0.1:18001"})).status_code == 201
        _refused(await c.post("/sessions", json={}, headers={"Origin": "http://127.0.0.1:8001"}))
