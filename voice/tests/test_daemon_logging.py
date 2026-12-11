"""Run 8 W2: the live daemon's log output never holds a session id, the voice token or words, even though the HTTP
library logs every request URL at INFO (and more at DEBUG). Each case runs in a fresh interpreter, because pytest
changes the logging setup."""
from __future__ import annotations

import subprocess
import sys

import pytest

from conftest import VOICE

CODE = """
import asyncio, sys
sys.path.insert(0, {repo!r})
import httpx
from voice.backend_client import BackendClient
from voice.daemon import configure_logging, log
configure_logging({level!r})
SID = "ab" * 16
def handler(request):
    if request.url.path == "/sessions":
        return httpx.Response(201, json={{"session_id": SID}})
    if request.url.path == "/chat/stream":
        return httpx.Response(200, text='event: done\\ndata: {{"response": "PELICAN"}}\\n\\n')
    return httpx.Response(200, json={{"cancelled": True, "kind": "chat"}})
async def go():
    c = BackendClient("http://127.0.0.1:8001", token="TOKENVALUE", transport=httpx.MockTransport(handler))
    sid = await c.create_session()
    async for _ in c.chat_stream(sid, "PELICAN words"):
        pass
    await c.agent("PELICAN words")
    await c.cancel(sid)
    await c.end(sid)
    await c.aclose()
asyncio.run(go())
log.info("state muted -> standby")
log.warning("turn failed code=%s", "busy")
"""


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING"])
def test_no_session_id_token_or_words_in_the_daemon_log(level):
    r = subprocess.run([sys.executable, "-c", CODE.format(repo=str(VOICE.parent), level=level)], capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    out = r.stdout + r.stderr
    for secret in ("ab" * 16, "TOKENVALUE", "PELICAN", "/sessions/", "HTTP Request"):
        assert secret not in out, (level, secret)
    assert "turn failed code=busy" in out and ("state muted" in out) is (level != "WARNING")
    assert out.count("turn failed code=busy") == 1
