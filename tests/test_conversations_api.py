"""S11: GET/PATCH/DELETE /conversations… (design §7.1, §7.6–§7.9). There is no POST /conversations."""
from __future__ import annotations

import base64
import json

import pytest

from backend.api.common import decode_cursor, encode_cursor, iso
from backend.errors import APIError, CATALOGUE
from p1_support import FakeClock, db_rows, hexid, insert_conversation, new_session, saved_conversation

pytestmark = pytest.mark.anyio
T0 = 1_764_000_000_000                       # 2025-11-24T16:00:00.000Z
GH = "ghp_" + "Zq7Rk2Lm9Xw4Tn8Vb3Hc6Jd1Fg5Sy0Pa2Qe4"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def err(r, code):
    assert r.status_code == CATALOGUE[code][0], r.text
    assert r.json()["code"] == code and r.json()["detail"] == CATALOGUE[code][1]
    return r.json()


# ------------------------------------------------------------------ helpers
def test_iso_format():
    assert iso(T0) == "2025-11-24T16:00:00.000Z"
    assert iso(T0 + 7) == "2025-11-24T16:00:00.007Z"
    assert iso(1) == "1970-01-01T00:00:00.001Z"


def test_cursor_round_trip():
    c = encode_cursor(T0, "a" * 32)
    assert "=" not in c and decode_cursor(c) == (T0, "a" * 32)
    assert json.loads(base64.urlsafe_b64decode(c + "==")) == {"id": "a" * 32, "t": T0}


BAD_CURSORS = [
    "", "!!!!", "abc=", "a", "a" * 201,
    _b64(b"not json"), _b64(b"[]"), _b64(b'"x"'), _b64(b"{}"),
    _b64(json.dumps({"id": "a" * 32}).encode()),
    _b64(json.dumps({"t": 5}).encode()),
    _b64(json.dumps({"id": "a" * 32, "t": 5, "x": 1}).encode()),
    _b64(json.dumps({"id": "a" * 32, "t": True}).encode()),
    _b64(json.dumps({"id": "a" * 32, "t": 0}).encode()),
    _b64(json.dumps({"id": "a" * 32, "t": -1}).encode()),
    _b64(json.dumps({"id": "a" * 32, "t": 2**63}).encode()),
    _b64(json.dumps({"id": "a" * 32, "t": 5.0}).encode()),
    _b64(json.dumps({"id": "a" * 32, "t": "5"}).encode()),
    _b64(json.dumps({"id": "A" * 32, "t": 5}).encode()),
    _b64(json.dumps({"id": "a" * 31, "t": 5}).encode()),
    _b64(json.dumps({"id": 5, "t": 5}).encode()),
    _b64(b'{"id":"' + b"a" * 32 + b'","t":5,"t":6}'),
    _b64(b"\xff\xfe"),
    base64.urlsafe_b64encode(json.dumps({"id": "a" * 32, "t": 5}).encode()).decode() + "==",
]


@pytest.mark.parametrize("cursor", BAD_CURSORS)
def test_decode_cursor_strict(cursor):
    with pytest.raises(APIError) as e:
        decode_cursor(cursor)
    assert e.value.code == "invalid_cursor"


# ------------------------------------------------------------------ GET /conversations
async def test_list_empty(client):
    r = await client.get("/conversations")
    assert r.status_code == 200 and r.json() == {"items": [], "next_cursor": None}


async def test_list_shape_and_order(client):
    await insert_conversation(client, hexid(1), "older", turns=2, at=T0)
    await insert_conversation(client, hexid(2), "newer", turns=1, at=T0 + 10_000)
    items = (await client.get("/conversations")).json()["items"]
    assert [i["id"] for i in items] == [hexid(2), hexid(1)]
    assert items[1] == {"id": hexid(1), "title": "older", "created_at": iso(T0),
                        "updated_at": items[1]["updated_at"], "message_count": 4}
    assert items[1]["updated_at"] >= items[1]["created_at"]


async def test_cursor_pagination_walks_everything_once(client):
    for n in range(1, 8):
        await insert_conversation(client, hexid(n), f"c{n}", at=T0 + (n // 2) * 1000)   # ties on purpose
    seen, cursor, pages = [], None, 0
    while True:
        url = "/conversations?limit=3" + (f"&cursor={cursor}" if cursor else "")
        body = (await client.get(url)).json()
        seen += [(i["updated_at"], i["id"]) for i in body["items"]]
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert pages == 3 and len(seen) == 7 and len(set(seen)) == 7
    assert seen == sorted(seen, reverse=True)            # updated_at DESC, then id DESC


async def test_exact_page_has_no_next_cursor(client):
    for n in range(1, 3):
        await insert_conversation(client, hexid(n), at=T0 + n)
    assert (await client.get("/conversations?limit=2")).json()["next_cursor"] is None


async def test_default_limit_is_20(client):
    for n in range(1, 23):
        await insert_conversation(client, hexid(n), at=T0 + n)
    body = (await client.get("/conversations")).json()
    assert len(body["items"]) == 20 and body["next_cursor"]


@pytest.mark.parametrize("q", ["limit=0", "limit=101", "limit=x", "limit=-1", "limit=1.5"])
async def test_bad_limit(client, q):
    r = await client.get(f"/conversations?{q}")
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"


@pytest.mark.parametrize("cursor", ["!!!!", "a" * 201, _b64(b"{}"),
                                    _b64(json.dumps({"id": "a" * 32, "t": 0}).encode())])
async def test_bad_cursor_is_422_invalid_cursor(client, cursor):
    err(await client.get("/conversations", params={"cursor": cursor}), "invalid_cursor")


# ------------------------------------------------------------------ GET /conversations/{id}
async def test_get_one(client):
    await insert_conversation(client, hexid(5), "five", turns=3, at=T0)
    r = await client.get(f"/conversations/{hexid(5)}")
    assert r.status_code == 200 and r.json()["message_count"] == 6 and r.json()["title"] == "five"


@pytest.mark.parametrize("bad", ["x", "A" * 32, "a" * 31, "a" * 33, "g" * 32])
async def test_malformed_id_is_422(client, bad):
    for method in ("GET", "PATCH", "DELETE"):
        kw = {"json": {"title": "x"}} if method == "PATCH" else {}
        r = await client.request(method, f"/conversations/{bad}", **kw)
        assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    r = await client.get(f"/conversations/{bad}/messages")
    assert r.status_code == 422


async def test_unknown_id_is_404(client):
    err(await client.get(f"/conversations/{'f' * 32}"), "conversation_not_found")
    err(await client.patch(f"/conversations/{'f' * 32}", json={"title": "x"}), "conversation_not_found")
    err(await client.delete(f"/conversations/{'f' * 32}"), "conversation_not_found")
    err(await client.get(f"/conversations/{'f' * 32}/messages"), "conversation_not_found")


async def test_no_post_conversations(client):
    r = await client.post("/conversations", json={"title": "x"})
    assert r.status_code == 405
    assert await db_rows(client) == {"conversations": [], "messages": [], "memories": []}


# ------------------------------------------------------------------ PATCH
async def test_rename(client):
    clock = FakeClock(T0 + 60_000)
    client.app.state.clock = clock
    await insert_conversation(client, hexid(1), "old", at=T0)
    r = await client.patch(f"/conversations/{hexid(1)}", json={"title": "  Japan trip, March  "})
    assert r.status_code == 200
    body = r.json()
    assert body["title"] == "Japan trip, March" and body["updated_at"] == iso(T0 + 60_000)
    assert body["created_at"] == iso(T0)
    clock.advance(30)
    r = await client.patch(f"/conversations/{hexid(1)}", json={"title": "Japan trip, March"})
    assert r.json() == body                                  # same title: nothing changes


async def test_rename_never_moves_updated_at_backwards(client):
    client.app.state.clock = FakeClock(T0 - 999_999)         # clock went backwards
    await insert_conversation(client, hexid(1), "old", at=T0)
    before = (await client.get(f"/conversations/{hexid(1)}")).json()["updated_at"]
    r = await client.patch(f"/conversations/{hexid(1)}", json={"title": "new"})
    assert r.json()["updated_at"] == before


@pytest.mark.parametrize("body", [
    {}, {"title": ""}, {"title": "   "}, {"title": "​"}, {"title": "a\nb"}, {"title": "a\tb"},
    {"title": "a\rb"}, {"title": "a\x00b"}, {"title": "x" * 201}, {"title": 5}, {"title": None},
    {"title": "ok", "extra": 1}, [], "title",
])
async def test_rename_validation(client, body):
    await insert_conversation(client, hexid(1), "old", at=T0)
    r = await client.patch(f"/conversations/{hexid(1)}", json=body)
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    assert (await client.get(f"/conversations/{hexid(1)}")).json()["title"] == "old"


async def test_rename_title_limits(client):
    await insert_conversation(client, hexid(1), "old", at=T0)
    assert (await client.patch(f"/conversations/{hexid(1)}", json={"title": "x" * 200})).status_code == 200
    assert (await client.patch(f"/conversations/{hexid(1)}", content=b"title=x",
                               headers={"content-type": "application/x-www-form-urlencoded"})).status_code == 422
    assert (await client.patch(f"/conversations/{hexid(1)}")).status_code == 422


async def test_rename_secret_detected(client, jarvis_logs):
    await insert_conversation(client, hexid(1), "old", at=T0)
    r = await client.patch(f"/conversations/{hexid(1)}", json={"title": f"token {GH}"})
    body = err(r, "secret_detected")
    assert body["errors"] == [{"loc": ["body", "title"], "msg": "matched rule: github_token",
                               "type": "secret_detected"}]
    assert GH not in r.text and GH not in jarvis_logs.text
    assert (await client.get(f"/conversations/{hexid(1)}")).json()["title"] == "old"


async def test_busy_while_open_in_a_session(client):
    cid = await saved_conversation(client, "hello")
    sid = await new_session(client, cid)
    r = await client.patch(f"/conversations/{cid}", json={"title": "new"})
    err(r, "conversation_busy")
    assert r.headers["retry-after"] == "5"
    err(await client.delete(f"/conversations/{cid}"), "conversation_busy")
    # reads still work
    assert (await client.get(f"/conversations/{cid}")).status_code == 200
    assert (await client.get(f"/conversations/{cid}/messages")).status_code == 200
    assert (await client.post(f"/sessions/{sid}/end")).json()["state"] == "discarded"
    assert (await client.patch(f"/conversations/{cid}", json={"title": "new"})).status_code == 200
    assert client.app.state.gate.held(cid) is None


async def test_lock_released_after_failed_rename(client):
    err(await client.patch(f"/conversations/{'e' * 32}", json={"title": "x"}), "conversation_not_found")
    assert client.app.state.gate.held("e" * 32) is None
    assert len(client.app.state.gate) == 0
