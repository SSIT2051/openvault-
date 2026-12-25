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
