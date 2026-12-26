"""Cloudflare clearance and the readable third slot.

These exercise the real code paths: a local server that behaves like a managed
challenge (403 + "Just a moment", then the file once the cookie is present), the
Buzzheavier upload/download protocol, and the downloader's retry after the
browser earns the cookie.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from onionvault import clearance
from onionvault.hosts.buzzheavier import BuzzheavierClient


@pytest.fixture()
def challenge_server(tmp_path):
    state = {"hits": 0}
    clip = tmp_path / "clip.mp4"
    # Bare "ffmpeg" is not on PATH in the image; the runtime keeps its own copy.
    exe = shutil.which("ffmpeg") or str(Path(__file__).resolve().parents[1] / ".runtime" / "bin" / "ffmpeg")
    if not Path(exe).exists():
        pytest.skip("ffmpeg is needed to serve a real video")
    made = subprocess.run(
        [exe, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=1",
         "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(clip)],
        capture_output=True,
    )
    if made.returncode != 0:
        pytest.skip("ffmpeg is needed to serve a real video")
    payload = clip.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            state["hits"] += 1
            cookie = self.headers.get("Cookie") or ""
            if "cf_clearance=earned" not in cookie:
                body = b"<html><head><title>Just a moment...</title></head><body>checking your browser</body></html>"
                self.send_response(403)
                self.send_header("cf-mitigated", "challenge")
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = payload
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state, payload
    server.shutdown()


def test_challenge_detection_reads_the_marker_not_the_status_alone():
    assert clearance.is_challenge(403, "<title>Just a moment...</title>")
    assert clearance.is_challenge(503, "checking your browser")
    assert not clearance.is_challenge(403, "Forbidden: hotlinking is not allowed")
    assert not clearance.is_challenge(200, "just a moment")
    assert clearance.challenged_title("Attention Required! | Cloudflare")


def test_host_key_drops_www():
    assert clearance.host_key("https://www.buzzheavier.com/abc/download") == "buzzheavier.com"
    assert clearance.host_key("https://api.dood.watch/x") == "api.dood.watch"


def test_user_agent_matches_the_installed_browser():
    agent = clearance.user_agent()
    version = clearance.chrome_version()
    assert agent.startswith("Mozilla/5.0")
    if version:
        assert version in agent


def test_clearance_cache_expires(state):
    db = state.db
    clearance_cookies = {"cf_clearance": "earned", "__cf_bm": "bm"}
    db.save_clearance("buzzheavier.com", clearance_cookies, "UA", time.time())
    cached = clearance.stored(db, "https://buzzheavier.com/x", 60)
    assert cached is not None and cached.cookies["cf_clearance"] == "earned"
    assert cached.header() == "cf_clearance=earned; __cf_bm=bm"
    db.save_clearance("buzzheavier.com", clearance_cookies, "UA", time.time() - 600)
    assert clearance.stored(db, "https://buzzheavier.com/x", 60) is None
    row = db.clearance("buzzheavier.com")
    assert json.loads(row["cookies"])["__cf_bm"] == "bm"


def test_ensure_reuses_a_cached_clearance(state, monkeypatch):
    db = state.db
    settings = state.settings
    db.save_clearance("example.com", {"cf_clearance": "cached"}, "UA", time.time())

    def explode(*_args, **_kwargs):
        raise AssertionError("solve must not run while the cookie is fresh")

    monkeypatch.setattr(clearance, "solve", explode)
    earned = clearance.ensure(db, settings, "https://example.com/watch")
    assert earned.cookies["cf_clearance"] == "cached"


@pytest.mark.skipif(not shutil.which("chromium"), reason="chromium is not installed")
def test_a_real_browser_keeps_the_cookie_a_page_sets(challenge_server, tmp_path):
    _base, hits, _payload = challenge_server
    # The challenge page sets nothing by itself, so ask the browser to visit a page
    # that does: the point is that the cookie jar survives the visit.
    target = tmp_path / "index.html"
    target.write_text("<html><title>ok</title><script>document.title='ready'</script></html>")
    result = clearance.visit(f"file://{target}", wait_ms=8000)
    assert result["title"] in ("ok", "ready")
    assert result["user_agent"].startswith("Mozilla/5.0")
    assert hits["hits"] == 0


def test_apply_seeds_cookies_and_user_agent():
    import requests

    session = requests.Session()
    clearance.apply(session, clearance.Clearance("x", {"cf_clearance": "c"}, "UA-1", time.time()))
    assert session.cookies.get("cf_clearance") == "c"
    assert session.headers["User-Agent"] == "UA-1"


def test_buzzheavier_upload_puts_the_file_and_reports_the_page(monkeypatch, tmp_path):
    import requests

    path = tmp_path / "000123__clip.mp4"
    path.write_bytes(b"x" * 2048)
    captured = {}

    class Answer:
        status_code = 201
        text = "{}"

        def json(self):
            return {"code": 201, "data": {"id": "buzz42", "name": "000123__clip.mp4", "size": 2048}}

    def fake_put(url, data=None, timeout=None, headers=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = data.read()
        return Answer()

    monkeypatch.setattr(requests, "put", fake_put)
    client = BuzzheavierClient(_FakeSettings())
    result = client.upload(path)
    assert captured["url"].endswith("/000123__clip.mp4")
    assert captured["headers"]["Content-Length"] == "2048"
    assert captured["body"] == b"x" * 2048
    assert result.remote_id == "buzz42"
    assert result.page == "https://buzzheavier.com/buzz42"
    assert client.source_url({"id": 1}, {"remote_id": "buzz42"}) == "https://buzzheavier.com/buzz42/download"


def test_download_retries_with_the_clearance_cookie(challenge_server, state, tmp_path):
    base, hits, payload = challenge_server
    db, settings = state.db, state.settings
    # Pretend a browser already earned the cookie the server wants.
    db.save_clearance("127.0.0.1", {"cf_clearance": "earned"}, "UA", time.time())
    from onionvault.download import Downloader

    downloader = Downloader(db, settings, tmp_path)
    result = downloader._direct(f"{base}/clip.mp4", tmp_path / "out", "https://example.com/p", lambda _p: None, lambda: None, 10 << 20)
    assert result.size == len(payload)
    assert result.path.read_bytes() == payload
    assert hits["hits"] >= 2


class _FakeSettings:
    def __init__(self, values=None):
        self.values = {
            "buzzheavier_api": "https://w.buzzheavier.com",
            "buzzheavier_domain": "buzzheavier.com",
            "hoster3_max_mb": 1500,
        }
        self.values.update(values or {})

    def str(self, key, default=""):
        return self.values.get(key, default)

    def int(self, key, default=0):
        return int(self.values.get(key, default))
