from __future__ import annotations

from onionvault import page


HTML = """
<html><head>
<title>Clip &amp; title</title>
<meta property="og:image" content="/thumbs/1.jpg">
<meta property="og:video:duration" content="93">
<meta property="og:video" content="https://cdn.example/1.m3u8">
</head><body>
<video src="/media/1.mp4" poster="/poster.jpg"></video>
<source src="https://cdn.example/2.mp4">
<iframe src="//embed.example/player/9"></iframe>
<a href="/v/2">Second clip</a>
<a href="javascript:void(0)">nope</a>
<a href="#top">top</a>
<a href="mailto:x@example.com">mail</a>
<script>var file = "https://cdn.example/3.mp4";</script>
</body></html>
"""


def test_parse_collects_streams_and_links():
    info = page.parse(HTML, "https://site.example/v/1")
    assert info.title == "Clip & title"
    streams = info.streams()
    assert "https://site.example/media/1.mp4" in streams
    assert "https://cdn.example/2.mp4" in streams
    assert "https://cdn.example/1.m3u8" in streams
    assert "https://cdn.example/3.mp4" in streams
    assert info.embeds() == ["https://embed.example/player/9"]
    assert "https://site.example/v/2" in info.links
    assert all("javascript:" not in link and "@" not in link for link in info.links)
    assert ("https://site.example/v/2", "Second clip") in info.anchors
    assert info.meta("og:image") == "/thumbs/1.jpg"
    assert info.meta("missing", "og:video:duration") == "93"


def test_absolute_rejects_unsafe_and_keeps_http():
    assert page.absolute("https://a.example/x", "javascript:alert(1)") == ""
    assert page.absolute("https://a.example/x", "#frag") == ""
    assert page.absolute("https://a.example/x", "/y") == "https://a.example/y"
    assert page.absolute("https://a.example/x", "y") == "https://a.example/y"
    assert page.absolute("https://a.example/x", "ftp://f.example/z") == ""


def test_stream_and_extension_helpers():
    assert page.is_stream_url("https://a.example/v.mp4?x=1")
    assert page.is_stream_url("https://a.example/live.m3u8")
    assert not page.is_stream_url("https://a.example/page")
    assert page.extension("https://a.example/v.mp4") == ".mp4"
    assert page.extension("https://a.example/page") == ""


def test_sitemap_detection_and_parsing():
    assert page.looks_like_sitemap("https://a.example/sitemap.xml")
    assert page.looks_like_sitemap("https://a.example/list", '<?xml version="1.0"?><urlset>')
    body = (
        '<urlset><loc>https://a.example/v/1</loc><loc>https://a.example/v/2</loc>'
        "<loc>https://a.example/nested.xml</loc></urlset>"
    )
    pages, nested = page.parse_sitemap(body, "https://a.example/sitemap.xml")
    assert pages == ["https://a.example/v/1", "https://a.example/v/2"]
    assert nested == ["https://a.example/nested.xml"]


def test_base_root_and_host():
    assert page.base_root("https://a.example/deep/page") == "https://a.example"
    assert page.site_host("https://a.example/deep/page") == "a.example"


def test_a_brand_title_yields_to_the_player_json():
    html = '<title>Pornhub</title><script>{"video_title":"Impossible Job Interview"}</script>'
    assert page.parse(html, "https://www.pornhub.com/view_video.php?viewkey=x").title == (
        "Impossible Job Interview"
    )


def test_a_brand_title_yields_to_a_meta_title():
    html = '<title>Pornhub</title><meta property="og:title" content="Real Clip">'
    assert page.parse(html, "https://www.pornhub.com/view_video.php?viewkey=x").title == "Real Clip"


def test_a_listing_page_keeps_its_brand_title():
    html = '<title>Pornhub</title><a href="/v/1">clip</a>'
    assert page.parse(html, "https://www.pornhub.com/").title == "Pornhub"


def test_clean_title_drops_listing_badges():
    from onionvault.page import clean_title

    assert clean_title("HD 91 00:14:32 My girl -in-law") == "My girl -in-law"
    assert clean_title("00:24:48 A female college student") == "A female college student"
    assert clean_title("[MBRAA-366] See-through love") == "[MBRAA-366] See-through love"
    # A real title that starts with a number keeps it.
    assert clean_title("7 Days in the sun") == "7 Days in the sun"
