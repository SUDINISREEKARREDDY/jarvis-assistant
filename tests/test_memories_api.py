"""S11: /memories (design §7.11–§7.15): limits 50 memories / 768 tokens / 500 chars."""
from __future__ import annotations

import re

import pytest

from backend.api.common import iso
from backend.context import memory_tokens
from backend.errors import CATALOGUE
from p1_support import FakeClock, db_rows

pytestmark = pytest.mark.anyio
T0 = 1_764_000_000_000
GH = "ghp_" + "Zq7Rk2Lm9Xw4Tn8Vb3Hc6Jd1Fg5Sy0Pa2Qe4"
PW = "pass" + "word: " + "Tr0ub4dor&3"           # design §7.14 example (made up)
HEX32 = re.compile(r"^[0-9a-f]{32}$")


def err(r, code):
    assert r.status_code == CATALOGUE[code][0], r.text
    assert r.json()["code"] == code and r.json()["detail"] == CATALOGUE[code][1]
    return r.json()


async def add(client, content):
    r = await client.post("/memories", json={"content": content})
    assert r.status_code == 201, r.text
    return r.json()


async def test_create(client):
    client.app.state.clock = FakeClock(T0)
    r = await client.post("/memories", json={"content": "  I prefer metric units.  "})
    assert r.status_code == 201
    body = r.json()
    assert HEX32.match(body["id"]) and r.headers["location"] == f"/memories/{body['id']}"
    assert body == {"id": body["id"], "content": "I prefer metric units.", "created_at": iso(T0),
                    "updated_at": iso(T0)}
    assert (await client.get(f"/memories/{body['id']}")).json() == body


@pytest.mark.parametrize("body", [
    {}, {"content": ""}, {"content": "  "}, {"content": "​⁠"}, {"content": "a\nb"},
    {"content": "a\tb"}, {"content": "a\x07b"}, {"content": "x" * 501}, {"content": 1},
    {"content": None}, {"content": "ok", "id": "a" * 32}, [], "x",
])
async def test_create_validation(client, body):
    r = await client.post("/memories", json=body)
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    assert (await db_rows(client))["memories"] == []


async def test_create_needs_json(client):
    assert (await client.post("/memories")).status_code == 422
    assert (await client.post("/memories", content=b'{"content": "x"}',
                              headers={"content-type": "text/plain"})).status_code == 422


async def test_500_chars_ok(client):
    await add(client, "y" * 500)


@pytest.mark.parametrize("content,rule", [
    (f"my token is {GH}", "github_token"),
    (PW, "credential_assignment"),
])
async def test_secret_refused(client, jarvis_logs, content, rule):
    r = await client.post("/memories", json={"content": content})
    body = err(r, "secret_detected")
    assert body["errors"] == [{"loc": ["body", "content"], "msg": f"matched rule: {rule}",
                               "type": "secret_detected"}]
    assert (await db_rows(client))["memories"] == []
    assert "Tr0ub4dor" not in jarvis_logs.text and GH not in jarvis_logs.text


async def test_duplicate(client):
    await add(client, "same")
    err(await client.post("/memories", json={"content": " same "}), "memory_duplicate")
    await add(client, "Same")                                  # exact match only


async def test_count_limit(client):
    for i in range(50):
        await add(client, f"m{i}")
    err(await client.post("/memories", json={"content": "one more"}), "memory_limit_reached")
    usage = (await client.get("/memories")).json()["usage"]
    assert usage["count"] == 50 and usage["max_count"] == 50


async def test_token_limit(client):
    text = "z" * 480
    n = 0
    while memory_tokens([text + str(i) for i in range(n + 1)]) <= 768:
        n += 1
    for i in range(n):
        await add(client, text + str(i))
    err(await client.post("/memories", json={"content": text + str(n)}), "memory_limit_reached")
    usage = (await client.get("/memories")).json()["usage"]
    assert usage["estimated_tokens"] <= usage["max_tokens"] == 768


async def test_list_order_usage_and_paging(client):
    clock = FakeClock(T0)
    client.app.state.clock = clock
    ids = []
    for i in range(5):
        ids.append((await add(client, f"memory {i}"))["id"])
        clock.advance(1)
    body = (await client.get("/memories?limit=2")).json()
    assert [m["id"] for m in body["items"]] == ids[:2]
    assert body["usage"] == {"count": 5, "max_count": 50,
                             "estimated_tokens": memory_tokens([f"memory {i}" for i in range(5)]),
                             "max_tokens": 768}
    got, cursor = [m["id"] for m in body["items"]], body["next_cursor"]
    while cursor:
        body = (await client.get("/memories", params={"limit": 2, "cursor": cursor})).json()
        got += [m["id"] for m in body["items"]]
        cursor = body["next_cursor"]
    assert got == ids


async def test_list_bad_params(client):
    assert (await client.get("/memories?limit=0")).status_code == 422
    err(await client.get("/memories?cursor=!!"), "invalid_cursor")


async def test_get_errors(client):
    err(await client.get(f"/memories/{'0' * 32}"), "memory_not_found")
    r = await client.get("/memories/xyz")
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"


async def test_patch(client):
    clock = FakeClock(T0)
    client.app.state.clock = clock
    m = await add(client, "I prefer metric units.")
    clock.advance(5)
    r = await client.patch(f"/memories/{m['id']}", json={"content": "I prefer metric units and 24-hour time."})
    assert r.status_code == 200
    assert r.json() == {"id": m["id"], "content": "I prefer metric units and 24-hour time.",
                        "created_at": iso(T0), "updated_at": iso(T0 + 5000)}
    clock.advance(5)
    same = await client.patch(f"/memories/{m['id']}", json={"content": "I prefer metric units and 24-hour time."})
    assert same.json() == r.json()                             # no write, timestamps kept


async def test_patch_never_moves_updated_at_backwards(client):
    clock = FakeClock(T0)
    client.app.state.clock = clock
    m = await add(client, "one")
    clock.now = T0 - 50_000
    r = await client.patch(f"/memories/{m['id']}", json={"content": "two"})
    assert r.json()["updated_at"] == iso(T0)


async def test_patch_same_checks_as_post(client):
    a = await add(client, "first")
    await add(client, "second")
    err(await client.patch(f"/memories/{a['id']}", json={"content": "second"}), "memory_duplicate")
    err(await client.patch(f"/memories/{a['id']}", json={"content": f"key {GH}"}), "secret_detected")
    r = await client.patch(f"/memories/{a['id']}", json={"content": "a\nb"})
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    err(await client.patch(f"/memories/{'0' * 32}", json={"content": "x"}), "memory_not_found")
    assert (await client.get(f"/memories/{a['id']}")).json()["content"] == "first"


async def test_patch_limit_counts_other_memories(client):
    for i in range(50):
        last = await add(client, f"m{i}")
    r = await client.patch(f"/memories/{last['id']}", json={"content": "replaced"})
    assert r.status_code == 200                                # 49 others + 1: within the count limit


async def test_patch_token_limit_counts_others_plus_new_content(client):
    big = ["z" * 480 + str(i) for i in range(4)]
    assert memory_tokens(big + ["s"]) <= 768 < memory_tokens(big + ["w" * 500])
    for b in big:
        await add(client, b)
    small = await add(client, "s")
    err(await client.patch(f"/memories/{small['id']}", json={"content": "w" * 500}), "memory_limit_reached")
    assert (await client.get(f"/memories/{small['id']}")).json()["content"] == "s"
    assert memory_tokens(big + ["w" * 100]) <= 768
    assert (await client.patch(f"/memories/{small['id']}", json={"content": "w" * 100})).status_code == 200


async def test_delete(client):
    m = await add(client, "bye")
    r = await client.delete(f"/memories/{m['id']}")
    assert r.status_code == 204 and r.content == b""
    err(await client.delete(f"/memories/{m['id']}"), "memory_not_found")
    err(await client.get(f"/memories/{m['id']}"), "memory_not_found")
    assert (await client.delete("/memories/nothex")).status_code == 422


async def test_memories_never_wait_on_conversations(client):
    client.app.state.gate.try_acquire("c" * 32, "session")
    try:
        m = await add(client, "works while a conversation is busy")
        assert (await client.delete(f"/memories/{m['id']}")).status_code == 204
    finally:
        client.app.state.gate.release("c" * 32, "session")
