"""Coverage audit: a listing is not an item, and a preview is not quality.

The fixture serves the three pages the audit has to tell apart: a listing full
of item links, an item whose player offers a 1080p master playlist, and an item
that only carries a preview loop.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from onionvault import coverage

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=800000,RESOLUTION=640x360
low/index.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=2900000,RESOLUTION=1280x720
mid/index.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=6000000,RESOLUTION=1920x1080
high/index.m3u8
"""

ITEM_WITH_MASTER = """<html><head><title>Full video</title>
<meta property="og:title" content="Full video"></head><body>
<video><source src="/media/1234/master.m3u8" type="application/x-mpegURL"></video>
</body></html>"""

ITEM_PREVIEW_ONLY = """<html><head><title>Teaser</title></head><body>
<video><source src="/media/1234/preview_360p.mp4" type="video/mp4"></video>
</body></html>"""

LISTING = """<html><head><title>Latest</title></head><body>
<a href="/item/full-video-1234/">Full video</a>
<a href="/item/teaser-5678/">Teaser</a>
</body></html>"""


@pytest.fixture()
def site_server(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, body: str, content_type: str = "text/html", status: int = 200):
            raw = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/":
                return self._send(LISTING)
            if self.path.startswith("/item/full-video"):
                return self._send(ITEM_WITH_MASTER)
            if self.path.startswith("/item/teaser"):
                return self._send(ITEM_PREVIEW_ONLY)
            if self.path.endswith("master.m3u8"):
                return self._send(MASTER, "application/vnd.apple.mpegurl")
            if self.path.endswith("preview_360p.mp4"):
                return self._send("not really a video", "video/mp4")
            return self._send("<html><title>nope</title></html>", status=404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture()
def site_row(state, site_server):
    state.db.add_site(
        site_server + "/",
        adapter="html-list",
        config={"assume_video": True, "item_re": r"/item/[a-z0-9\-]+/", "list_url": site_server + "/"},
        max_pages=1,
        depth=1,
    )
    return state


def test_audit_uses_the_configured_adapter_and_finds_items(site_row, site_server):
    report = coverage.audit_one(site_row.settings, site_server + "/", db=site_row.db, pages=1)
    assert report["adapter"] == "html-list"
    assert report["items"] >= 2
    assert report["ok"] is True
    assert report["resolved"]["renditions"] == [360, 720, 1080]
    assert report["resolved"]["best"].endswith("master.m3u8")


def test_a_preview_only_item_is_not_reported_as_quality(state, site_server):
    state.db.add_site(
        site_server + "/",
        adapter="html-list",
        config={"assume_video": True, "item_re": "teaser"},
        max_pages=1,
        depth=1,
    )
    report = coverage.audit_one(state.settings, site_server + "/", db=state.db, pages=1)
    assert report["items"] >= 1
    assert report["resolved"]["preview"] is True
    assert report["ok"] is False
    assert "preview" in report["error"]


def test_the_listing_page_itself_is_never_an_item(state, site_server):
    # A generic crawl of the listing finds a media tag on it; the audit must not
    # present that as coverage of an item.
    report = coverage.audit_one(state.settings, site_server + "/", db=state.db, pages=1)
    assert site_server + "/" not in report["item_urls"]


def test_manifest_ladder_is_read_from_the_playlist(state, site_server):
    assert coverage.manifest_heights(state.settings, f"{site_server}/media/1234/master.m3u8") == [360, 720, 1080]
    assert coverage.manifest_heights(state.settings, f"{site_server}/missing.m3u8") == []


def test_variants_cover_bare_www_and_mobile():
    urls = coverage.variants("www.example.com/some/path")
    assert urls[0] == "https://example.com/some/path"
    assert urls[1] == "https://www.example.com/some/path"
    assert urls[2] == "https://m.example.com/some/path"
    assert len(coverage.variants("example.com")) == 3


def test_audit_summarises_the_best_height(site_row, site_server):
    result = coverage.audit(site_row.settings, [site_server + "/"], db=site_row.db, pages=1)
    assert result["covered"] == 1
    assert result["total"] == 1
    assert result["highest"] == 1080
