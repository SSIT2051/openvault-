"""Per-site adapters: the compatibility layer for crawling and resolving media.

Every adapter answers three questions:

* where do I start (``prefetch``/``seeds``),
* which links are worth following (``next_links``),
* which pages hold a video, and how do I get its stream (``discover``/``resolve``).

Adapters are selected per site in the database (``sites.adapter``), so a broken
site only needs its adapter fixed, not the whole crawl path.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable
from urllib.parse import quote_plus, urljoin

import requests

from . import page as html_page
from .config import Settings


@dataclass
class FoundMedia:
    page_url: str
    title: str = ""
    thumb: str = ""


@dataclass
class SiteContext:
    settings: Settings
    http: requests.Session
    site: dict[str, Any] = field(default_factory=dict)

    def cfg(self, key: str, default: Any = None) -> Any:
        raw = self.site.get("config") or "{}"
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {}
        else:
            data = raw
        return data.get(key, default)

    def get(self, url: str, timeout: int | None = None) -> html_page.PageInfo:
        status, body, final = html_request(self.http, url, timeout or self.settings.int("http_timeout"))
        info = html_page.parse(body, final)
        info.url = final
        return info


def html_request(sess: requests.Session, url: str, timeout: int = 30) -> tuple[int, str, str]:
    resp = sess.get(url, timeout=timeout, allow_redirects=True)
    resp.encoding = resp.encoding or "utf-8"
    return resp.status_code, resp.text, str(resp.url)


class Adapter:
    key = "generic"
    label = "Generic crawl"
    description = "Follows same-site links and picks up <video>, <source>, og:video and .mp4/.m3u8 links."
    kinds = ("html", "api", "sitemap")

    # -- crawl entry points -------------------------------------------------

    def prefetch(self, ctx: SiteContext) -> Iterable[FoundMedia]:
        """Media discovered without crawling (API listings, sitemaps, list pages)."""
        return []

    def seeds(self, ctx: SiteContext) -> list[str]:
        return [ctx.site.get("url", "")]

    def next_links(self, ctx: SiteContext, page: html_page.PageInfo) -> list[str]:
        return page.links

    def discover(self, ctx: SiteContext, page: html_page.PageInfo) -> list[FoundMedia]:
        if self._assumed_video(ctx, page.url):
            return [
                FoundMedia(
                    page_url=page.url,
                    title=page.meta("og:title") or page.title,
                    thumb=page.meta("og:image", "twitter:image"),
                )
            ]
        if ctx.cfg("item_re") and not re.search(ctx.cfg("item_re"), page.url):
            return []
        if page.streams() or page.videos or page.meta("og:video"):
            return [
                FoundMedia(
                    page_url=page.url,
                    title=page.title,
                    thumb=page.meta("og:image", "twitter:image", "poster"),
                )
            ]
        return []

    def _assumed_video(self, ctx: SiteContext, url: str) -> bool:
        """Sites behind JS players declare their detail pattern instead of markup."""
        if not ctx.cfg("assume_video"):
            return False
        pattern = ctx.cfg("item_re")
        return bool(pattern and re.search(pattern, url))

    # -- stream resolution --------------------------------------------------

    def resolve(self, ctx: SiteContext, url: str, page: html_page.PageInfo | None = None) -> dict:
        info = page or ctx.get(url)
        streams = info.streams()
        return {
            "stream_url": streams[0] if streams else "",
            "candidates": streams[:6],
            "title": info.title,
            "thumb": info.meta("og:image", "twitter:image", "poster"),
            "duration": _duration(info.meta("og:video:duration", "video:duration")),
            "referer": url,
        }


class SitemapAdapter(Adapter):
    key = "sitemap"
    label = "Sitemap"
    description = "Reads sitemap.xml (including nested indexes) and queues matching pages."

    def seeds(self, ctx: SiteContext) -> list[str]:
        configured = ctx.cfg("sitemaps")
        if isinstance(configured, str):
            configured = [configured]
        if configured:
            return list(configured)
        root = html_page.base_root(ctx.site.get("url", ""))
        return [urljoin(root + "/", "sitemap.xml")]

    def next_links(self, ctx: SiteContext, page: html_page.PageInfo) -> list[str]:
        return []

    def discover(self, ctx: SiteContext, page: html_page.PageInfo) -> list[FoundMedia]:
        match = ctx.cfg("match")
        if match and not re.search(match, page.url):
            return []
        return super().discover(ctx, page)


class WordPressAdapter(Adapter):
    key = "wordpress"
    label = "WordPress REST"
    description = "Walks /wp-json/wp/v2/posts (title + link) instead of HTML pagination."

    def prefetch(self, ctx: SiteContext) -> Iterable[FoundMedia]:
        root = html_page.base_root(ctx.site.get("url", ""))
        per_page = int(ctx.cfg("per_page", 100))
        max_list_pages = int(ctx.cfg("max_list_pages", 5))
        found: list[FoundMedia] = []
        for number in range(1, max_list_pages + 1):
            api = f"{root}/wp-json/wp/v2/posts?per_page={per_page}&page={number}&_fields=link,title"
            try:
                status, body, _ = html_request(ctx.http, api)
                items = json.loads(body) if body.strip().startswith("[") else []
            except (requests.RequestException, json.JSONDecodeError, ValueError):
                items = []
            if status >= 400 or not isinstance(items, list) or not items:
                break
            for item in items:
                link = item.get("link") or ""
                title = ""
                raw_title = item.get("title")
                if isinstance(raw_title, dict):
                    title = raw_title.get("rendered") or ""
                elif isinstance(raw_title, str):
                    title = raw_title
                if link:
                    found.append(FoundMedia(page_url=link, title=title.strip()[:300]))
            if len(items) < per_page:
                break
        return found


class HtmlListAdapter(Adapter):
    key = "html-list"
    label = "HTML list pages"
    description = (
        "Crawls a paginated list page. Config: list_url with {page}, pages, item_re, "
        "video_re (optional), title from anchor text."
    )

    def prefetch(self, ctx: SiteContext) -> Iterable[FoundMedia]:
        list_url = ctx.cfg("list_url") or ctx.site.get("url", "")
        pages = int(ctx.cfg("pages", 1))
        item_re = ctx.cfg("item_re") or ""
        found: list[FoundMedia] = []
        root_host = html_page.site_host(list_url)
        titles: dict[str, str] = {}
        order: list[str] = []
        for number in range(1, pages + 1):
            url = list_url.replace("{page}", str(number)) if "{page}" in list_url else list_url
            try:
                info = ctx.get(url)
            except requests.RequestException:
                break
            new_items = 0
            for href, text in info.anchors:
                if html_page.site_host(href) != root_host:
                    continue
                if item_re and not re.search(item_re, href):
                    continue
                new_items += 1
                if href not in titles:
                    titles[href] = ""
                    order.append(href)
                if len(text.strip()) > len(titles[href]):
                    titles[href] = text.strip()
            if not new_items and number > 1:
                break
        min_title = int(ctx.cfg("min_title", 4))
        for href in order:
            title = titles[href]
            if len(title) < min_title and not ctx.cfg("allow_short_titles"):
                title = ""
            found.append(FoundMedia(page_url=href, title=title[:300]))
        return found

    def next_links(self, ctx: SiteContext, page: html_page.PageInfo) -> list[str]:
        return []


class XFileAdapter(Adapter):
    key = "xfile"
    label = "File host / embed"
    description = "For XFileSharing-style and embed pages: unwraps iframes and player configs."

    def discover(self, ctx: SiteContext, page: html_page.PageInfo) -> list[FoundMedia]:
        if page.streams() or page.embeds():
            return [FoundMedia(page_url=page.url, title=page.title, thumb=page.meta("og:image"))]
        return []

    def resolve(self, ctx: SiteContext, url: str, page: html_page.PageInfo | None = None) -> dict:
        info = page or ctx.get(url)
        streams = info.streams()
        title = info.title
        thumb = info.meta("og:image", "twitter:image")
        if streams:
            return {
                "stream_url": streams[0],
                "candidates": streams[:6],
                "title": title,
                "thumb": thumb,
                "duration": _duration(info.meta("og:video:duration")),
                "referer": url,
            }
        for embed in info.embeds()[:4]:
            try:
                inner = ctx.get(embed)
            except requests.RequestException:
                continue
            inner_streams = inner.streams()
            if inner_streams:
                return {
                    "stream_url": inner_streams[0],
                    "candidates": inner_streams[:6],
                    "title": title or inner.title,
                    "thumb": thumb or inner.meta("og:image"),
                    "duration": _duration(inner.meta("og:video:duration")),
                    "referer": embed,
                }
        return {"stream_url": "", "candidates": [], "title": title, "thumb": thumb, "referer": url}


class YtDlpAdapter(Adapter):
    key = "ytdlp"
    label = "Universal (yt-dlp)"
    description = (
        "Queues pages matching a regex and lets the universal downloader extract them "
        "with yt-dlp. Config: match (regex), follow (bool)."
    )

    def next_links(self, ctx: SiteContext, page: html_page.PageInfo) -> list[str]:
        if not ctx.cfg("follow", False):
            return []
        return page.links

    def discover(self, ctx: SiteContext, page: html_page.PageInfo) -> list[FoundMedia]:
        match = ctx.cfg("match")
        if match and not re.search(match, page.url):
            return []
        if not match and not page.streams():
            # without a regex only pages that obviously embed a video qualify
            return []
        return [FoundMedia(page_url=page.url, title=page.title, thumb=page.meta("og:image"))]

    def resolve(self, ctx: SiteContext, url: str, page: html_page.PageInfo | None = None) -> dict:
        return {"stream_url": "", "candidates": [], "title": "", "thumb": "", "referer": url}


ADAPTERS: dict[str, Adapter] = {}


def register(adapter: Adapter) -> Adapter:
    ADAPTERS[adapter.key] = adapter
    return adapter


for _adapter in (
    Adapter(),
    SitemapAdapter(),
    WordPressAdapter(),
    HtmlListAdapter(),
    XFileAdapter(),
    YtDlpAdapter(),
):
    register(_adapter)


def get(key: str) -> Adapter:
    return ADAPTERS.get(key or "generic", ADAPTERS["generic"])


def keys() -> list[dict[str, str]]:
    return [
        {"key": a.key, "label": a.label, "description": a.description}
        for a in ADAPTERS.values()
    ]


def pick(url: str) -> str:
    lowered = (url or "").lower()
    if lowered.endswith(".xml") or "sitemap" in lowered:
        return "sitemap"
    if "/wp-json/" in lowered or ".wordpress." in lowered:
        return "wordpress"
    return "generic"


def search_url(template: str, term: str) -> str:
    return template.replace("{query}", quote_plus(term))


def _duration(value: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0
