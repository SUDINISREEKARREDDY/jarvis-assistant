"""S11: GET /conversations/{id}/messages with ``before`` paging (design §7.10)."""
from __future__ import annotations

import pytest

from backend.api.common import iso
from p1_support import hexid, insert_conversation, new_session, say, end, decide

pytestmark = pytest.mark.anyio
T0 = 1_764_000_000_000
GH = "ghp_" + "Zq7Rk2Lm9Xw4Tn8Vb3Hc6Jd1Fg5Sy0Pa2Qe4"


async def _ten(client, cid=hexid(1)):
    res = await insert_conversation(client, cid, turns=5, at=T0)
    return list(res.message_ids)


async def test_newest_page_in_ascending_order(client):
    ids = await _ten(client)
    body = (await client.get(f"/conversations/{hexid(1)}/messages?limit=4")).json()
    assert [m["id"] for m in body["items"]] == ids[-4:]
    assert body["next_before"] == ids[-4]
    assert body["conversation_id"] == hexid(1)


async def test_walk_back_to_the_start(client):
    ids = await _ten(client)
    got, before = [], None
    while True:
        url = f"/conversations/{hexid(1)}/messages?limit=3" + (f"&before={before}" if before else "")
        body = (await client.get(url)).json()
        got = [m["id"] for m in body["items"]] + got
        before = body["next_before"]
        if before is None:
            break
    assert got == ids


async def test_before_first_message_is_empty(client):
    ids = await _ten(client)
    body = (await client.get(f"/conversations/{hexid(1)}/messages?before={ids[0]}")).json()
    assert body == {"conversation_id": hexid(1), "items": [], "next_before": None}
    body = (await client.get(f"/conversations/{hexid(1)}/messages?before=1")).json()
    assert body["items"] == [] and body["next_before"] is None


async def test_exact_fit_has_no_next_before(client):
    await _ten(client)
    body = (await client.get(f"/conversations/{hexid(1)}/messages?limit=10")).json()
    assert len(body["items"]) == 10 and body["next_before"] is None


async def test_default_limit_50(client):
    await insert_conversation(client, hexid(1), turns=30, at=T0)
    body = (await client.get(f"/conversations/{hexid(1)}/messages")).json()
    assert len(body["items"]) == 50 and body["next_before"] is not None


async def test_message_shape(client):
    ids = await _ten(client)
    items = (await client.get(f"/conversations/{hexid(1)}/messages?limit=2")).json()["items"]
    assert items == [
        {"id": ids[-2], "role": "user", "content": "q4", "created_at": iso(T0 + 8), "model": None,
         "finish_reason": None, "redacted": False},
        {"id": ids[-1], "role": "assistant", "content": "a4", "created_at": iso(T0 + 9),
         "model": "qwen3:4b", "finish_reason": "stop", "redacted": False}]


async def test_paging_never_crosses_conversations(client):
    a = await _ten(client, hexid(1))
    b = await _ten(client, hexid(2))
    body = (await client.get(f"/conversations/{hexid(1)}/messages?before={b[-1] + 1}")).json()
    assert [m["id"] for m in body["items"]] == a
    body = (await client.get(f"/conversations/{hexid(2)}/messages?before={b[0]}")).json()
    assert body["items"] == []


async def test_redacted_message_returned_as_stored(client):
    sid = await new_session(client)
    await say(client, sid, f"why does {GH} fail?")
    await end(client, sid)
    cid = (await decide(client, sid, True)).json()["conversation_id"]
    items = (await client.get(f"/conversations/{cid}/messages")).json()["items"]
    assert items[0]["content"] == "why does [REDACTED:github_token] fail?" and items[0]["redacted"] is True
    assert GH not in str(items)


@pytest.mark.parametrize("q", ["limit=0", "limit=101", "limit=x", "before=0", "before=-1",
                               f"before={2**63}", "before=x", "before=1.5"])
async def test_bad_query(client, q):
    await _ten(client)
    r = await client.get(f"/conversations/{hexid(1)}/messages?{q}")
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"


async def test_max_before_accepted(client):
    ids = await _ten(client)
    body = (await client.get(f"/conversations/{hexid(1)}/messages?limit=100&before={2**63 - 1}")).json()
    assert [m["id"] for m in body["items"]] == ids
