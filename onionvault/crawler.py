"""Crawl worker logic: adapter-driven frontier with depth/page limits."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import requests

from . import clearance, sites
from . import page as html_page
from .config import Settings
from .db import Db
from .http import session


@dataclass
class CrawlResult:
    site_id: int
    pages: int = 0
    found: int = 0
    new_media: int = 0
    sitemaps: int = 0
    errors: int = 0
    stopped: str = ""


class Crawler:
    def __init__(self, db: Db, settings: Settings, *, stop_event: threading.Event | None = None):
        self.db = db
        self.settings = settings
        self.stop_event = stop_event or threading.Event()

    def crawl_site(
        self,
        site: dict,
        *,
        max_pages: int | None = None,
        depth: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> CrawlResult:
        try:
            return self._crawl_site(site, max_pages=max_pages, depth=depth, should_stop=should_stop)
        finally:
            # Stamped even when the crawl raises: the due list orders on this
            # stamp, so a site that always failed sat at its head and no other
            # site was ever reached -- the catalogue simply stopped growing.
            self.db.update_site(int(site["id"]), last_crawl_at=_now())

    def _crawl_site(
        self,
        site: dict,
        *,
        max_pages: int | None = None,
        depth: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> CrawlResult:
        adapter = sites.get(site.get("adapter") or "generic")
        http = session(self.settings)
        result = CrawlResult(site_id=int(site["id"]))
        ctx = sites.SiteContext(settings=self.settings, http=http, site=site)
        # A site that answers with a challenge the moment it is hurried needs a
        # slower pace than the rest, so the delay can be set per site.
        delay = float(_cfg(ctx, "delay_seconds") or self.settings.float("crawl_delay_seconds"))

        limit_pages = max_pages if max_pages is not None else int(site.get("max_pages") or 0)
        limit_depth = depth if depth is not None else int(site.get("depth") if site.get("depth") is not None else -1)
        max_sitemaps = 40
        same_host_only = not bool(_cfg(ctx, "any_host", False))
        # ``/page/N/`` is how most of these blogs paginate their index, so it has
        # to stay crawlable; the tag and category archives are the infinite ones.
        # A site that wants no pagination says so with "paginate": false.
        paginate = bool(_cfg(ctx, "paginate", True))
        page_part = "" if paginate else "page|"
        deny = _cfg(ctx, "deny") or (
            rf"(?:/({page_part}tag|tags|category|categories|author)/|"
            r"\.(?:css|js|json|png|jpe?g|gif|webp|svg|zip|rar|txt)$)"
        )

        def aborted() -> bool:
            if self.stop_event.is_set():
                result.stopped = "stop requested"
                return True
            if should_stop and should_stop():
                result.stopped = "site disabled"
                return True
            return False

        self.db.event("crawl", f"Crawl started: {site.get('url')}", meta={"site_id": site["id"]})

        # Adapter listings first: API pages, list pages and sitemaps are cheap wins.
        try:
            for found in adapter.prefetch(ctx):
                result.found += 1
                if self._store(site, found, ctx):
                    result.new_media += 1
        except requests.RequestException as exc:
            result.errors += 1
            self.db.event("crawl", f"Prefetch failed: {exc}", level="warn", meta={"site_id": site["id"]})

        frontier: list[tuple[str, int]] = [(url, 0) for url in adapter.seeds(ctx) if url]
        visited: set[str] = set()
        root_host = html_page.canonical_host(site.get("url", ""))
        last_request = 0.0

        while frontier and not aborted():
            url, level = frontier.pop(0)
            if url in visited:
                continue
            if limit_pages and result.pages >= limit_pages:
                result.stopped = "page limit"
                break
            if limit_depth >= 0 and level > limit_depth:
                continue
            visited.add(url)

            if delay > 0:
                wait = delay - (time.monotonic() - last_request)
                if wait > 0:
                    time.sleep(wait)
            last_request = time.monotonic()

            try:
                info = ctx.get(url)
            except requests.RequestException as exc:
                result.errors += 1
                self.db.event("crawl", f"Fetch failed {url}: {exc}", level="warn", meta={"url": url})
                continue

            if html_page.looks_like_sitemap(url, info.html):
                if result.sitemaps >= max_sitemaps:
                    continue
                result.sitemaps += 1
                pages, nested = html_page.parse_sitemap(info.html, info.url)
                for page_url in pages:
                    if page_url not in visited:
                        frontier.append((page_url, level))
                for sitemap_url in nested:
                    if sitemap_url not in visited:
                        frontier.append((sitemap_url, level))
                continue

            result.pages += 1
            for found in adapter.discover(ctx, info):
                result.found += 1
                if self._store(site, found, ctx):
                    result.new_media += 1

            for link in self.follow_urls(ctx, adapter, info, root_host, deny, same_host_only, visited):
                frontier.append((link, level + 1))

        self.db.event(
            "crawl",
            f"Crawl finished: {result.pages} pages, {result.found} found, {result.new_media} new",
            meta={"site_id": site["id"], "stopped": result.stopped},
        )
        return result

    def follow_urls(
        self,
        ctx: sites.SiteContext,
        adapter: sites.Adapter,
        info: html_page.PageInfo,
        root_host: str,
        deny: str,
        same_host_only: bool,
        visited: set[str],
    ) -> list[str]:
        """Links worth queueing from a page, with the site's own filters applied."""
        out: list[str] = []
        for link in adapter.next_links(ctx, info):
            if link in visited or link in out:
                continue
            if same_host_only and html_page.canonical_host(link) != root_host:
                continue
            if html_page.extension(link) and not html_page.is_stream_url(link):
                continue
            if deny and re.search(deny, link):
                continue
            out.append(link)
        return out

    def discover_items(
        self,
        site: dict,
        *,
        max_pages: int = 3,
        depth: int = 1,
    ) -> dict:
        """Walk a site without writing to the database and report what it finds."""
        from .maintenance import _listing_url

        adapter = sites.get(site.get("adapter") or "generic")
        http = session(self.settings)
        ctx = sites.SiteContext(settings=self.settings, http=http, site=site)
        same_host_only = not bool(_cfg(ctx, "any_host", False))
        deny = _cfg(ctx, "deny") or r"(?:/(tag|tags|category|categories|author|page)/|\.(?:css|js|json|png|jpe?g|gif|webp|svg|zip|rar|txt)$)"
        root_host = html_page.canonical_host(site.get("url", ""))
        frontier: list[tuple[str, int]] = [(url, 0) for url in adapter.seeds(ctx) if url]
        visited: set[str] = set()
        items: list[sites.FoundMedia] = []
        pages = 0
        listings = 0
        prefetched = 0
        errors: list[str] = []
        challenge = ""
        try:
            for found in adapter.prefetch(ctx):
                prefetched += 1
                if _listing_url(found.page_url):
                    listings += 1
                    continue
                if all(found.page_url != seen.page_url for seen in items):
                    items.append(found)
        except Exception as exc:
            errors.append(f"prefetch: {exc}"[:160])
        while frontier and pages < max_pages:
            url, level = frontier.pop(0)
            if url in visited:
                continue
            visited.add(url)
            try:
                info = ctx.get(url)
            except Exception as exc:
                errors.append(f"{url}: {exc}"[:160])
                continue
            if challenge_marker(info):
                challenge = info.title or "challenge"
                break
            pages += 1
            for found in adapter.discover(ctx, info):
                if _listing_url(found.page_url):
                    listings += 1
                    continue
                if all(found.page_url != seen.page_url for seen in items):
                    items.append(found)
            if level >= depth:
                continue
            for link in self.follow_urls(ctx, adapter, info, root_host, deny, same_host_only, visited):
                frontier.append((link, level + 1))
        return {
            "items": items,
            "pages": pages,
            "prefetched": prefetched,
            "listings_skipped": listings,
            "errors": errors,
            "challenge": challenge,
            "visited": sorted(visited),
        }

    def _store(self, site: dict, found: sites.FoundMedia, ctx: sites.SiteContext | None = None) -> bool:
        from .maintenance import _listing_url

        page_url = ctx.clean_url(found.page_url) if ctx else found.page_url
        if _listing_url(page_url):
            return False
        media_id = self.db.add_media(
            page_url,
            site_id=int(site["id"]),
            title=found.title,
            source=html_page.canonical_host(site.get("url", "")),
            thumb_url=found.thumb,
            tags=found.tags,
        )
        return media_id is not None


def challenge_marker(info: html_page.PageInfo) -> bool:
    """True when the page is a Cloudflare challenge, not content."""
    return clearance.challenged_title(info.title) or clearance.is_challenge(
        int(info.status or 200), info.html
    )


def _cfg(ctx: sites.SiteContext, key: str, default=None):
    return ctx.cfg(key, default)


def _now() -> str:
    from .db import utcnow

    return utcnow()
