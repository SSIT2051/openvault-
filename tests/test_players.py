"""Player extraction: JS-packed players, base64 iframe buttons and API manifests.

These run entirely offline: the fixtures are snippets of the real page shapes
(tube-site packers, the wp-btn-iframe plugin, a signed-manifest API) captured
while validating live sites.
"""

from __future__ import annotations

import base64
import json

from onionvault import page as html_page
from onionvault import sites
from onionvault.download import Downloader


def test_base64_iframe_buttons_are_decoded():
    embed = "https://cossora.stream/embed/e0e8ae8f"
    token = base64.b64encode(embed.encode()).decode()
    html = f'<script>var p={{iframe_url:"{token}",iframe_width:640}};</script>'
    found = html_page.decoded_iframes(html, "https://cosplaytele.com/lynae-10/")
    assert found == [embed]
    info = html_page.parse(html, "https://cosplaytele.com/lynae-10/")
    assert embed in info.embeds()


def test_packed_player_js_is_unpacked():
    packed = (
        "eval(function(p,a,c,k,e,d){e=function(c){return c};return p}"
        "('0=\"1://2/3/4.5\"',6,6,'src|https|cdn_1|hls|abc|m3u8'.split('|'),0,{}))"
    )
    assert "https://cdn_1/hls/abc.m3u8" in html_page.unpacked_urls(packed)


def test_token_player_url_is_rebuilt_from_data_attributes():
    html = (
        '<div class="outer" id="c26ad31" data-022b8="f66786a7" '
        'data-7b507="c6536723" data-eee96="264397a6"></div>'
        "<script>window.cfg = { cid: 'c26ad31', base: 'https://jav.guru/searcho/', "
        "rtype: 'x', cls: 'v', keys: ['data-022b8', 'data-7b507', 'data-eee96'] };</script>"
    )
    urls = html_page.player_token_urls(html)
    assert urls == ["https://jav.guru/searcho/?xr=6a7934623276356c7a68766f"]


def test_player_api_id_sources():
    info = html_page.parse("<video data-playback-id='42'></video>", "https://site/v/1")
    assert sites._player_id({"id_from": "query:video_key"}, "https://site/d?video_key=7", info) == "7"
    assert sites._player_id({"id_from": "attr:data-playback-id"}, "https://site/d", info) == "42"
    assert sites._player_id({"id_from": r"re:viewkey=(\w+)"}, "https://site/d", info) == ""
    assert sites._player_id({"id_from": "query:missing"}, "https://site/d?x=1", info) == ""


def test_signed_manifest_api_is_resolved_and_headers_kept(state, monkeypatch):
    site = {"id": 1, "url": "https://site/", "adapter": "html-list", "config": json.dumps({
        "player_api": {
            "url": "https://site/api/videos/{id}/playback",
            "method": "POST",
            "id_from": "query:video_key",
            "path": "data.streams",
            "pick": ["main", "hevc"],
            "headers_from": "data.cdn",
        }
    })}
    payload = {
        "data": {
            "streams": {"preview": "https://cdn/p.m3u8", "main": "https://cdn/main.m3u8"},
            "cdn": {"authKey": "x-cdn-auth", "authValue": "secret"},
        }
    }

    class FakeResponse:
        def json(self):
            return payload

    class FakeSession:
        def post(self, url, **kwargs):
            assert url == "https://site/api/videos/7/playback"
            return FakeResponse()

        def get(self, url, **kwargs):
            return FakeResponse()

    ctx = sites.SiteContext(settings=state.settings, http=FakeSession(), site=site)
    info = html_page.parse("<html><body>no markup</body></html>", "https://site/d?video_key=7")
    data = sites.Adapter().resolve(ctx, "https://site/d?video_key=7", info)
    assert data["stream_url"] == "https://cdn/main.m3u8"
    assert data["candidates"][0] == "https://cdn/main.m3u8"
    assert data["headers"] == {"x-cdn-auth": "secret"}


def test_low_res_inline_file_prefers_yt_dlp(state):
    downloader = Downloader(state.db, state.settings, state.home / "media")
    plain = state.db.add_site("https://tube.example/", "html-list", {})
    flagged = state.db.add_site("https://ladder.example/", "html-list", {"prefer_ytdlp": True})
    low = ["https://cdn/video_360p.mp4"]
    high = ["https://cdn/original.mp4"]
    media = {"id": 1, "site_id": plain, "page_url": "https://tube.example/v/1"}
    assert downloader._prefer_ytdlp(media, low) is True
    assert downloader._prefer_ytdlp(media, high) is False
    media["site_id"] = flagged
    assert downloader._prefer_ytdlp(media, high) is True


def test_hls_detection_accepts_signed_queries():
    import re

    pattern = r"\.m3u8(?:[?#]|$)"
    assert re.search(pattern, "https://cdn/x/master.m3u8?t=abc")
    assert not re.search(pattern, "https://cdn/x/master.mp4")
