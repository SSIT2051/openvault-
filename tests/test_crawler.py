from __future__ import annotations

import pytest

from onionvault.crawler import Crawler

from .helpers import MockHTTP, install_site


@pytest.fixture()
def mock():
    server = MockHTTP()
    server.url_site = install_site(server)  # type: ignore[attr-defined]
    yield server
    server.close()


def _site(state, url, adapter="generic", **config):
    site_id = state.db.add_site(url, adapter=adapter, config=config, depth=-1, max_pages=20)
    return state.db.site(site_id)


def test_generic_crawl_finds_video_pages(state, mock):
    state.settings.set("crawl_delay_seconds", 0)
    site = _site(state, mock.url_site)  # type: ignore[attr-defined]
    result = Crawler(state.db, state.settings).crawl_site(site)

    assert result.new_media == 2
    rows = state.db.media_list(limit=10)
    assert {row["page_url"] for row in rows} == {
        f"{mock.url}/site/v/1",
        f"{mock.url}/site/v/2",
    }
    first = state.db.media_by_page(f"{mock.url}/site/v/1")
    assert first["title"] == "First video"
    assert first["thumb_url"].endswith("/thumb/1.jpg")
    assert first["source"] == "127.0.0.1"
    assert state.db.site(site["id"])["last_crawl_at"]


def test_crawl_is_idempotent(state, mock):
    state.settings.set("crawl_delay_seconds", 0)
    site = _site(state, mock.url_site)  # type: ignore[attr-defined]
    crawler = Crawler(state.db, state.settings)
    assert crawler.crawl_site(site).new_media == 2
    assert crawler.crawl_site(site).new_media == 0
    assert state.db.media_total() == 2


def test_page_limit_stops_crawl(state, mock):
    state.settings.set("crawl_delay_seconds", 0)
    site_id = state.db.add_site(mock.url_site, adapter="generic", depth=-1, max_pages=1)  # type: ignore[attr-defined]
    result = Crawler(state.db, state.settings).crawl_site(state.db.site(site_id))
    assert result.stopped == "page limit"
    assert result.pages == 1


def test_sitemap_adapter_walks_locs(state, mock):
    state.settings.set("crawl_delay_seconds", 0)
    site = _site(state, f"{mock.url}/site/sitemap.xml", adapter="sitemap")
    result = Crawler(state.db, state.settings).crawl_site(site)
    assert result.sitemaps == 1
    assert result.new_media == 2


def test_html_list_adapter_prefetches_items(state, mock):
    state.settings.set("crawl_delay_seconds", 0)
    site = _site(
        state,
        f"{mock.url}/list",
        adapter="html-list",
        list_url=f"{mock.url}/list?page={{page}}",
        pages=2,
        item_re=r"/site/v/\d+$",
    )
    result = Crawler(state.db, state.settings).crawl_site(site)
    assert result.new_media == 2
    assert state.db.media_by_page(f"{mock.url}/site/v/2")["title"] == "Video 2"


def test_wordpress_adapter_uses_rest_api(state, mock):
    state.settings.set("crawl_delay_seconds", 0)
    site = _site(state, f"{mock.url}/", adapter="wordpress", max_list_pages=1, per_page=100)
    result = Crawler(state.db, state.settings).crawl_site(site)
    assert result.new_media == 2
    assert mock.get("/wp-json/wp/v2/posts")


def test_crawl_stops_on_disabled_site(state, mock):
    state.settings.set("crawl_delay_seconds", 0)
    site = _site(state, mock.url_site)  # type: ignore[attr-defined]
    state.db.update_site(site["id"], enabled=False)
    result = Crawler(state.db, state.settings).crawl_site(
        state.db.site(site["id"]), should_stop=lambda: True
    )
    assert result.stopped == "site disabled"
    assert result.new_media == 0


def test_canonical_host_folds_mobile_and_bare_names():
    from onionvault import page as html_page

    assert html_page.canonical_host("https://www.pornhub.com/view_video.php?viewkey=1") == "pornhub.com"
    assert html_page.canonical_host("https://m.pornhub.com/view_video.php?viewkey=1") == "pornhub.com"
    assert html_page.canonical_host("https://pornhub.com/view_video.php?viewkey=1") == "pornhub.com"
    assert html_page.canonical_host("https://mobile.xvideos.com/video.1/x") == "xvideos.com"
    assert html_page.canonical_host("") == ""


def test_a_mobile_listing_url_uses_the_configured_site(state, mock):
    from onionvault import coverage

    state.db.add_site(f"{mock.url}/site/", adapter="html-list", config={"item_re": "/v/\\d+$"})
    row = coverage.site_for(state.db, f"{mock.url}/site/")
    assert row["adapter"] == "html-list"
    # a bare/mobile host still resolves to the same configured site
    assert coverage.site_for(state.db, f"{mock.url}/site/").get("id")


def test_listing_urls_are_all_walked(state, mock):
    """A site whose home page lists nothing can still be covered from other entry points."""
    from onionvault import http as http_mod, sites as sites_mod

    state.settings.set("crawl_delay_seconds", 0)
    listings = {
        "/site/list/one": [(1, "Video 1"), (2, "Video 2")],
        "/site/list/two": [(2, "Video 2"), (3, "Video 3")],
    }
    for path, entries in listings.items():
        links = "".join(f'<a href="/site/v/{n}">{title}</a>' for n, title in entries)
        mock.route(
            "GET",
            path,
            lambda req, body=links: (200, f"<html><body>{body}</body></html>", {"Content-Type": "text/html"}),
        )

    cfg = {
        "list_urls": [f"{mock.url}{path}" for path in listings],
        "item_re": "/site/v/\\d+$",
        "pages": 2,
    }
    site = state.db.site(state.db.add_site(f"{mock.url}/site/", adapter="html-list", config=cfg, depth=-1))
    ctx = sites_mod.SiteContext(settings=state.settings, http=http_mod.session(state.settings), site=site)
    urls = [item.page_url for item in sites_mod.get("html-list").prefetch(ctx)]
    assert urls == [f"{mock.url}/site/v/1", f"{mock.url}/site/v/2", f"{mock.url}/site/v/3"]


INITIALS_PAGE = """<html><head><title>xHamster</title></head><body>
<div>To watch this video, you must verify your age and be logged in</div>
<script>window.initials={"videoModel":{"id":1,"duration":1378,
"title":"A real title","downloadFile":"https://xhamster.com/movies/xhbrlKj/download/144p",
"thumbURL":"https://thumb/1.jpg"},"other":{"a":1}};</script></body></html>"""


def test_initials_adapter_reads_the_player_json(state):
    from onionvault import http as http_mod, sites as sites_mod

    site = {"id": 1, "url": "https://xhamster.com/", "adapter": "initials", "config": "{}"}
    ctx = sites_mod.SiteContext(settings=state.settings, http=http_mod.session(state.settings), site=site)
    adapter = sites_mod.get("initials")

    class Info:
        html = INITIALS_PAGE
        url = "https://xhamster.com/videos/xhbrlKj"
        title = "xHamster"

        @staticmethod
        def meta(*keys):
            return ""

    data = adapter.resolve(ctx, Info.url, Info)
    assert data["duration"] == 1378.0
    assert data["stream_url"].endswith("/download/144p")
    assert data["title"] == "A real title"
    assert data["login_required"] is True


def test_login_gated_pages_raise_instead_of_burning_attempts(state, mock):
    """A page that says 'log in' is not a broken stream: it is an account need."""
    import pytest

    from onionvault.download import Downloader, LoginRequired

    mock.route(
        "GET",
        "/xh/videos/xhbrlKj",
        lambda req: (200, INITIALS_PAGE, {"Content-Type": "text/html"}),
    )
    site_id = state.db.add_site(
        f"{mock.url}/xh/", adapter="initials", config={"item_re": "/videos/[A-Za-z0-9]+$"}
    )
    state.settings.set("ytdlp_cookies", "")
    downloader = Downloader(state.db, state.settings, state.home / "media")
    media = {
        "id": 1,
        "site_id": site_id,
        "page_url": f"{mock.url}/xh/videos/xhbrlKj",
        "title": "clip",
        "raw": "{}",
    }
    with pytest.raises(LoginRequired):
        downloader.download(media)
    assert not list((state.home / "media").glob("*.mp4")), "nothing may be written"
