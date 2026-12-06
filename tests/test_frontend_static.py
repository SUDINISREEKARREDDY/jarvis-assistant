"""M6: the built web interface is served at /app (GET only, strict headers); GET / is unchanged."""
from __future__ import annotations

import os

import pytest

import backend.frontend_app as frontend_app

pytestmark = pytest.mark.anyio
CSP = ("default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; frame-ancestors 'none'")
INDEX = b"<!doctype html><title>JARVIS</title><script type=module src=/app/assets/app.js></script>"


@pytest.fixture
def dist(tmp_path, monkeypatch):
    d = tmp_path / "frontend" / "dist"
    (d / "assets").mkdir(parents=True)
    (d / "index.html").write_bytes(INDEX)
    (d / "assets" / "app.js").write_text("console.log('jarvis');")
    (d / "assets" / "app.css").write_text("body{}")
    (d / ".hidden").write_text("hidden")
    (tmp_path / "secret.txt").write_text("outside-secret-6c1e")
    os.symlink(tmp_path / "secret.txt", d / "assets" / "link.txt")
    monkeypatch.setattr(frontend_app, "FRONTEND_DIST", d)
    return d


def _headers_ok(r):
    assert r.headers["content-security-policy"] == CSP
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("path", ["/app", "/app/", "/app/index.html"])
async def test_index_served(client, dist, path):
    r = await client.get(path)
    assert r.status_code == 200 and r.content == INDEX
    assert r.headers["content-type"].startswith("text/html")
    _headers_ok(r)


async def test_assets_served_with_types(client, dist):
    r = await client.get("/app/assets/app.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript")
    _headers_ok(r)
    r = await client.get("/app/assets/app.css")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/css")


async def test_missing_build_is_404(client, tmp_path, monkeypatch):
    monkeypatch.setattr(frontend_app, "FRONTEND_DIST", tmp_path / "nope" / "dist")
    for path in ("/app", "/app/", "/app/index.html"):
        r = await client.get(path)
        assert r.status_code == 404 and set(r.json()) == {"detail", "code", "request_id"}


@pytest.mark.parametrize("path", [
    "/app/missing.js", "/app/assets/", "/app/assets", "/app/.hidden", "/app/assets/link.txt",
    "/app/../secret.txt", "/app/%2e%2e/secret.txt", "/app/assets/%2e%2e/%2e%2e/secret.txt",
    "/app/..%2fsecret.txt", "/app/%2fetc/passwd", "/app/assets/..%5c..%5csecret.txt", "/app/a%00b",
])
async def test_traversal_and_hidden_refused(client, dist, path):
    r = await client.get(path)
    assert r.status_code == 404, (path, r.status_code)
    assert "outside-secret" not in r.text


@pytest.mark.parametrize("method", ["HEAD", "POST", "PUT", "PATCH", "DELETE"])
async def test_get_only(client, dist, method):
    r = await client.request(method, "/app/index.html")
    assert r.status_code == 405


async def test_root_unchanged(client, dist):
    r = await client.get("/")
    assert r.json() == {"assistant": "JARVIS", "status": "online"}
    assert "content-security-policy" not in r.headers


async def test_real_build_has_no_inline_code_if_present():
    real = frontend_app.FRONTEND_DIST / "index.html"
    if not real.is_file():
        return                                        # not built in this checkout: nothing to check
    html = real.read_text(encoding="utf-8")
    assert "<style" not in html and "style=" not in html
    import re
    for tag in re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S):
        assert tag.strip() == ""                      # only external scripts (script-src 'self')
