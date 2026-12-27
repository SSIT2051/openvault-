"""The universal resolver: pages no extractor understands, walked with plain HTTP."""

from __future__ import annotations

import base64

from onionvault import download as download_module
from onionvault import resolve


PACKED = (
    "eval(function(p,a,c,k,e,d){e=function(c){return c};if(!''.replace(/^/,String))"
    "{while(c--){d[c]=k[c]||c}k=[function(e){return d[e]}];e=function(){return'\\\\w+'};c=1};"
    "while(c--){if(k[c]){p=p.replace(new RegExp('\\\\b'+e(c)+'\\\\b','g'),k[c])}}return p}"
    "('0.j=\"2://3.4/5/6.7\";',8,8,"
    "'sources|hls|https|cdn|example|hls2|master|m3u8'.split('|'),0,{}))"
)


def test_unpack_reveals_the_manifest_a_player_hides():
    text = resolve.unpack(PACKED)
    assert "https://cdn.example/hls2/master.m3u8" in text


def test_media_urls_drop_advert_clips_and_put_the_master_first():
    html = (
        'sources:[{file:"https://cdn.example/hls2/master.m3u8?t=1"},'
        '{file:"https://test-videos.co.uk/vids/bigbuckbunny/mp4/av1/1080/Big_Buck_Bunny_1080_10s_5MB.mp4"},'
        '{file:"https://cdn.example/seg/480.mp4"}]'
    )
    urls = resolve.media_urls(html)
    assert urls[0].startswith("https://cdn.example/hls2/master.m3u8")
    assert not any("bigbuckbunny" in url for url in urls)


def test_a_base64_tab_blob_is_read_as_a_player_address():
    blob = base64.b64encode(b"https://site.example/searcho/?xd=abc&bg=x").decode()
    html = '{"iframe_url":"%s"}' % blob
    assert resolve.decode_blobs(html) == ["https://site.example/searcho/?xd=abc&bg=x"]


def test_the_gateway_triple_is_joined_and_reversed():
    html = (
        "<script>window.cfg = { cid: 'c1', base: 'https://site.example/searcho/',"
        " rtype: 'x', keys: ['data-a', 'data-b', 'data-c'] };</script>"
        '<div id="c1" data-a="8316e667" data-b="67d65326" data-c="46672367"></div>'
    )
    cfg = resolve.gateway_config(html)
    assert cfg["keys"] == ["data-a", "data-b", "data-c"]
    assert resolve.gateway_target(cfg, html) == "https://site.example/searcho/?xr=7632766462356d76766e6138"


def test_the_walk_follows_a_redirect_with_the_site_as_referer():
    """A player host refuses a bare request, so the referer must travel."""
    page = "https://site.example/watch/1"
    html = "<iframe src=\"/searcho/?xd=1\"></iframe>"
    calls: list[tuple[str, str]] = []

    def fetch(url: str, referer: str):
        calls.append((url, referer))
        if url == "https://site.example/searcho/?xd=1":
            return 302, "", "https://player.example/e/abc"
        if url == "https://player.example/e/abc":
            return 200, PACKED.replace("\\\\", "\\"), ""
        return 404, "", ""

    found = resolve.resolve_streams(page, html, fetch=fetch, referer="")
    assert [item["url"] for item in found] == ["https://cdn.example/hls2/master.m3u8"]
    assert found[0]["referer"] == "https://player.example/"
    assert ("https://player.example/e/abc", "https://site.example/") in calls


def test_a_page_that_names_its_stream_ends_the_walk_at_once():
    calls: list[str] = []

    def fetch(url: str, referer: str):
        calls.append(url)
        return 200, "", ""

    html = '<video src="https://cdn.example/film.mp4"></video>'
    found = resolve.resolve_streams("https://site.example/w/1", html, fetch=fetch)
    assert [item["url"] for item in found] == ["https://cdn.example/film.mp4"]
    assert calls == []


def test_candidates_accept_both_shapes():
    items = resolve.candidates_from(
        ["https://a.example/x.m3u8", {"url": "https://b.example/y.m3u8", "referer": "https://b.example/"}, ""]
    )
    assert [item["url"] for item in items] == [
        "https://a.example/x.m3u8",
        "https://b.example/y.m3u8",
    ]
    assert items[1]["referer"] == "https://b.example/"


def test_an_obfuscated_player_call_is_decoded():
    payload = "".join(chr(ord(char) ^ ord("k3y"[i % 3])) for i, char in enumerate("https://cdn.example/b.mp4"))
    decoded = resolve.strencode(payload, "k3y")
    assert "https://cdn.example/b.mp4" in decoded


def test_a_challenged_page_is_only_rendered_for_sites_marked_as_browser():
    assert download_module.Downloader._wants_browser({"config": '{"browser": true}'}) is True
    assert download_module.Downloader._wants_browser({"config": '{"browser": false}'}) is False
    assert download_module.Downloader._wants_browser({"config": "not json"}) is False
