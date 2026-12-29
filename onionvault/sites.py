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
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

import requests

from . import browser
from . import embed as embed_mod
from . import offsite as offsite_mod
from . import page as html_page
from .config import Settings

logger = logging.getLogger(__name__)


def clean_url(url: str, strip: Iterable[str] = ()) -> str:
    """Drop the query parameters that only track a visit.

    91porn stamps every listing link with a fresh ``?c=`` token, so the same
    video arrives under a new URL on every crawl and deduplication never fires.
    """
    names = {name.lower() for name in strip}
    if not names or not url:
        return url
    parts = urlparse(url)
    if not parts.query:
        return url
    keep = [
        pair
        for pair in parts.query.split("&")
        if pair and pair.split("=", 1)[0].lower() not in names
    ]
    return parts._replace(query="&".join(keep)).geturl()


@dataclass
class FoundMedia:
    page_url: str
    title: str = ""
    thumb: str = ""
    tags: str = ""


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

    def clean_url(self, url: str) -> str:
        strip = self.cfg("strip_query") or ()
        if isinstance(strip, str):
            strip = [strip]
        return clean_url(url, strip)

    def get(self, url: str, timeout: int | None = None, referer: str = "") -> html_page.PageInfo:
        status, body, final = html_request(
            self.http, url, timeout or self.settings.int("http_timeout"), referer=referer
        )
        info = html_page.parse(body, final)
        info.url = final
        info.status = status
        return info


def html_request(
    sess: requests.Session, url: str, timeout: int = 30, referer: str = ""
) -> tuple[int, str, str]:
    headers = {"Referer": referer} if referer else None
    resp = sess.get(url, timeout=timeout, allow_redirects=True, headers=headers)
    resp.encoding = resp.encoding or "utf-8"
    return resp.status_code, resp.text, str(resp.url)


class Adapter:
    key = "generic"
    label = "Generic crawl"
    description = "Follows same-site links and picks up <video>, <source>, og:video and .mp4/.m3u8 links."
    kinds = ("html", "api", "sitemap")

    # -- crawl entry points -------------------------------------------------

    @staticmethod
    def _cursor_key(ctx: SiteContext) -> str:
        return f"list_cursor_{int(ctx.site.get('id') or 0)}"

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
                    tags=", ".join(page.tags()),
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
                    tags=", ".join(page.tags()),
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
        duration = _duration(info.meta("og:video:duration", "video:duration")) or info.duration()
        headers: dict[str, str] = {}
        if not streams:
            streams, duration = self._follow_embeds(ctx, info, duration)
        api = self._player_api(ctx, url, info)
        if api.get("streams"):
            streams = api["streams"] + [url for url in streams if url not in api["streams"]]
            headers = api.get("headers") or {}
            duration = duration or api.get("duration") or 0.0
        if not streams:
            locked = embed_mod.resolve(info.html, ctx.http, referer=url)
            if locked.get("urls"):
                streams = locked["urls"]
                headers = {**headers, **(locked.get("headers") or {})}
                logger.info("embedded player %s -> %s", url, streams[0][:80])

        offsite = offsite_mod.find(info.html, url)
        if not streams and ctx.cfg("browser") and browser.available():
            streams = browser.resolve(url)
            if not streams and offsite:
                for link in offsite:
                    if link["kind"] == "gofile":
                        found = offsite_mod.gofile(
                            offsite_mod.PATTERNS["gofile"].search(link["url"]).group(1), ctx.http
                        )
                        streams = found.get("urls") or []
                        if not streams:
                            info_error = found.get("error") or ""
                            logger.info("offsite %s: %s", url, info_error)
        streams = html_page.rank_streams(_drop_page_candidates(info.url, streams))
        return {
            "stream_url": streams[0] if streams else "",
            "candidates": streams[:6],
            "title": info.title,
            "thumb": info.meta("og:image", "twitter:image", "poster") or info.meta("poster"),
            "duration": duration,
            "referer": url,
            "headers": headers,
            "offsite": offsite if not streams else [],
        }

    def _player_api(self, ctx: SiteContext, url: str, info: html_page.PageInfo) -> dict:
        """Sites whose player asks an API for signed manifests (config: player_api)."""
        cfg = ctx.cfg("player_api") or {}
        if not isinstance(cfg, dict) or not cfg.get("url"):
            return {}
        media_id = _player_id(cfg, url, info)
        if not media_id:
            return {}
        endpoint = str(cfg["url"]).replace("{id}", str(media_id))
        method = str(cfg.get("method") or "GET").upper()
        try:
            if method == "POST":
                resp = ctx.http.post(endpoint, json=cfg.get("body") or {}, timeout=30,
                                     headers={"Referer": url})
            else:
                resp = ctx.http.get(endpoint, timeout=30, headers={"Referer": url})
            payload = resp.json()
        except (requests.RequestException, ValueError):
            return {}
        node: Any = payload
        for key in str(cfg.get("path") or "data.streams").split("."):
            node = node.get(key) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            return {}
        order = cfg.get("pick") or ["main", "h264", "hevc", "preview"]
        streams = [str(node[key]) for key in order if isinstance(node.get(key), str) and node[key]]
        streams += [str(v) for v in node.values() if isinstance(v, str) and v not in streams]
        headers = {}
        cdn_path = cfg.get("headers_from")
        if cdn_path:
            cdn: Any = payload
            for key in str(cdn_path).split("."):
                cdn = cdn.get(key) if isinstance(cdn, dict) else None
            if isinstance(cdn, dict) and cdn.get("authKey") and cdn.get("authValue"):
                headers[str(cdn["authKey"])] = str(cdn["authValue"])
        return {"streams": streams, "headers": headers}

    def _follow_embeds(
        self, ctx: SiteContext, info: html_page.PageInfo, duration: float = 0.0, hops: int = 12
    ) -> tuple[list[str], float]:
        """Player pages hide the media behind one or two iframes; walk them."""
        seen: set[str] = set()
        home = html_page.canonical_host(info.url)
        queue = sorted(
            list(info.iframes) + list(info.embeds()),
            key=lambda url: 0 if html_page.canonical_host(url) == home else 1,
        )
        streams: list[str] = []
        while queue and hops > 0:
            hops -= 1
            embed = html_page.urljoin(info.url, queue.pop(0))
            if embed in seen:
                continue
            seen.add(embed)
            try:
                inner = ctx.get(embed, referer=info.url)
            except requests.RequestException:
                continue
            streams.extend(inner.streams())
            if streams:
                break
            if not duration:
                duration = _duration(inner.meta("og:video:duration", "video:duration"))
            inner.iframes + inner.embeds()
            queue.extend(
                sorted(
                    (link for link in inner.iframes + inner.embeds() if link not in seen),
                    key=lambda url: 0 if html_page.canonical_host(url) == home else 1,
                )
            )
        return _best(streams), duration


def _player_id(cfg: dict[str, Any], url: str, info: html_page.PageInfo) -> str:
    """Resolve the id a player API expects from the page URL, markup or a regex."""
    source = str(cfg.get("id_from") or "query")
    if source.startswith("query:"):
        match = re.search(r"[?&]%s=([^&]+)" % re.escape(source.split(":", 1)[1]), url)
        return match.group(1) if match else ""
    if source.startswith("attr:"):
        match = re.search(r"%s=['\"]([^'\"]+)['\"]" % re.escape(source.split(":", 1)[1]), info.html)
        return match.group(1) if match else ""
    if source.startswith("re:"):
        match = re.search(source.split(":", 1)[1], info.html)
        return match.group(1) if match and match.groups() else ""
    return ""


def _drop_page_candidates(page_url: str, streams: list[str]) -> list[str]:
    """Remove links back into the site itself, which are pages rather than media.

    A detail page often repeats its own embed URL; downloading that yields an
    HTML file, and the real manifest is already in the candidate list.
    """
    host = urlparse(page_url).hostname or ""
    kept = [
        url
        for url in streams
        if not (
            (urlparse(url).hostname or "") == host
            and re.search(r"/embed(?:\?|$)|/embed/|/e/[A-Za-z0-9]+/?$", url)
        )
    ]
    return kept or streams


def _best(streams: list[str]) -> list[str]:
    """Drop duplicate URLs, then put the highest quality first."""
    out: list[str] = []
    for url in streams:
        if url and url not in out:
            out.append(url)
    return html_page.rank_streams(out)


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
        "item_title_re (keep only posts whose title matches), video_re (optional), "
        "title from anchor text."
    )

    def listing_urls(self, ctx: SiteContext) -> list[str]:
        """Every configured seed, so one site can be covered from several entry points."""
        configured = ctx.cfg("list_urls")
        if isinstance(configured, str):
            configured = [configured]
        if not configured:
            configured = [ctx.cfg("list_url") or ctx.site.get("url", "")]
        return [url for url in configured if url]

    def prefetch(self, ctx: SiteContext) -> Iterable[FoundMedia]:
        pages = int(ctx.cfg("pages", 1))
        # Many sites serve page one at the root and only page two onwards under
        # /page/N, so the range has to be able to start after the first page.
        start = max(1, int(ctx.cfg("start_page", 1)))
        # A fixed window re-reads the same five pages on every crawl and never
        # finds anything new, so the window moves down the index on each run and
        # wraps to the top once the site stops answering.
        cursor = start
        if ctx.cfg("rotate_pages", True):
            cursor = max(1, int(ctx.settings.str(self._cursor_key(ctx)) or start))
        max_page = max(start, int(ctx.cfg("max_page", 400)))
        next_cursor = start
        item_re = ctx.cfg("item_re") or ""
        found: list[FoundMedia] = []
        titles: dict[str, str] = {}
        order: list[str] = []
        for listing in self.listing_urls(ctx):
            root_host = html_page.canonical_host(listing)
            for number in range(cursor, min(cursor + pages, max_page + 1)):
                url = listing.replace("{page}", str(number)) if "{page}" in listing else listing
                try:
                    info = ctx.get(url)
                except requests.RequestException:
                    break
                new_items = 0
                for href, text in info.anchors:
                    if html_page.canonical_host(href) != root_host:
                        continue
                    if item_re and not re.search(item_re, href):
                        continue
                    href = ctx.clean_url(href)
                    new_items += 1
                    if href not in titles:
                        titles[href] = ""
                        order.append(href)
                    text = html_page.clean_title(text)
                    if len(text) > len(titles[href]):
                        titles[href] = text
                if not new_items and number > 1:
                    # An empty page is either the end of the index or a site that
                    # answered with a challenge. One challenge must not rewind the
                    # cursor, so it takes three empty pages in a row to wrap.
                    empty_key = f"list_empty_{int(ctx.site.get('id') or 0)}"
                    streak = int(ctx.settings.str(empty_key) or 0) + 1
                    ctx.settings.set(empty_key, str(streak))
                    if streak >= 3:
                        next_cursor = start
                        ctx.settings.set(empty_key, "0")
                    else:
                        next_cursor = number + 1 if number + 1 <= max_page else start
                    break
                if new_items:
                    ctx.settings.set(f"list_empty_{int(ctx.site.get('id') or 0)}", "0")
                next_cursor = number + 1 if number + 1 <= max_page else start
                if "{page}" not in listing:
                    break
        if ctx.cfg("rotate_pages", True):
            ctx.settings.set(self._cursor_key(ctx), str(next_cursor))
        min_title = int(ctx.cfg("min_title", 4))
        keep_title = ctx.cfg("item_title_re") or ""
        for href in order:
            title = titles[href]
            if keep_title and not re.search(keep_title, title, re.I):
                continue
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
                inner = ctx.get(embed, referer=info.url)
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


class InitialsAdapter(HtmlListAdapter):
    """Sites that ship the player state as JSON on the page (``window.initials``).

    xHamster's markup no longer advertises a stream: the video object inside its
    initials blob carries ``downloadFile`` plus the real duration, which is far
    better metadata than the scraped one. Anonymous visitors only get a 144p
    download link that answers 403, so the account requirement is reported
    instead of being mistaken for a broken stream.
    """

    key = "initials"
    label = "Embedded player JSON (window.initials)"
    description = "Reads window.initials: videoModel.downloadFile, duration, title, thumb."

    @staticmethod
    def _initials(html: str, key: str = "window.initials") -> dict[str, Any]:
        index = html.find(key + "=")
        if index < 0:
            return {}
        tail = html[index + len(key) + 1 :]
        depth = 0
        for position, char in enumerate(tail):
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(tail[: position + 1])
                    except json.JSONDecodeError:
                        return {}
        return {}

    def resolve(self, ctx: SiteContext, url: str, page: html_page.PageInfo | None = None) -> dict:
        info = page or ctx.get(url)
        data = self._initials(info.html)
        model = data.get("videoModel") or {}
        link = str(model.get("downloadFile") or "")
        streams = [link] if link.startswith("http") else []
        login_required = bool(
            data.get("isAgeVerified") is False
            or "verify your age and be logged" in (info.html or "").lower()
        )
        return {
            "stream_url": streams[0] if streams else "",
            "candidates": streams[:6],
            "title": str(model.get("title") or info.title or ""),
            "thumb": str(model.get("thumbURL") or info.meta("og:image") or ""),
            "duration": _duration(str(model.get("duration") or "")),
            "referer": url,
            "headers": {},
            "login_required": login_required,
            "offsite": [],
        }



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
    InitialsAdapter(),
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
