"""Small HTML inspection helpers (no third-party parser dependency)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlparse

STREAM_EXTENSIONS = (".mp4", ".m3u8", ".webm", ".mkv", ".mov", ".m4v", ".ts")
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")

_STREAM_RE = re.compile(
    r"""https?://[^\s"'<>\\)]+?\.(?:mp4|m3u8|webm|mkv|mov|m4v)(?:\?[^\s"'<>\\)]*)?""",
    re.IGNORECASE,
)


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.anchors: list[tuple[str, str]] = []
        self._anchor_href = ""
        self._anchor_text: list[str] = []
        self.videos: list[str] = []
        self.sources: list[str] = []
        self.iframes: list[str] = []
        self.metas: dict[str, str] = {}
        self.scripts: list[str] = []
        self.text: list[str] = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs) -> None:
        attr = {k.lower(): (v or "") for k, v in attrs}
        if tag == "a" and attr.get("href"):
            self.links.append(attr["href"])
            self._anchor_href = attr["href"]
            self._anchor_text = []
        elif tag == "video":
            if attr.get("src"):
                self.videos.append(attr["src"])
            if attr.get("poster"):
                self.metas.setdefault("poster", attr["poster"])
        elif tag == "source" and attr.get("src"):
            self.sources.append(attr["src"])
        elif tag == "iframe" and attr.get("src"):
            self.iframes.append(attr["src"])
        elif tag == "meta":
            key = attr.get("property") or attr.get("name") or attr.get("itemprop")
            if key and attr.get("content"):
                self.metas[key.lower()] = attr["content"]
        elif tag == "title":
            self._in_title = True
        elif tag == "script" and attr.get("src"):
            self.scripts.append(attr["src"])

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._anchor_href:
            self.anchors.append((self._anchor_href, " ".join(self._anchor_text).strip()))
            self._anchor_href = ""
            self._anchor_text = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data.strip()
        if self._anchor_href:
            self._anchor_text.append(data.strip())
        chunk = data.strip()
        if chunk:
            self.text.append(chunk)


@dataclass
class PageInfo:
    url: str
    title: str = ""
    links: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    iframes: list[str] = field(default_factory=list)
    metas: dict[str, str] = field(default_factory=dict)
    scripts: list[str] = field(default_factory=list)
    text: str = ""
    html: str = ""
    anchors: list[tuple[str, str]] = field(default_factory=list)

    def meta(self, *keys: str) -> str:
        for key in keys:
            value = self.metas.get(key.lower())
            if value:
                return value
        return ""

    def streams(self) -> list[str]:
        """Ordered direct-stream candidates found in markup."""
        out: list[str] = []
        for url in [*self.videos, *self.sources]:
            out.append(url)
        for key in (
            "og:video",
            "og:video:url",
            "og:video:secure_url",
            "twitter:player:stream",
            "contenturl",
        ):
            value = self.metas.get(key)
            if value:
                out.append(value)
        out.extend(match.group(0) for match in _STREAM_RE.finditer(self.html))
        seen: set[str] = set()
        ordered: list[str] = []
        for url in out:
            full = absolute(self.url, url)
            if full and full not in seen:
                seen.add(full)
                ordered.append(full)
        return ordered

    def embeds(self) -> list[str]:
        return [absolute(self.url, src) for src in self.iframes if absolute(self.url, src)]


def absolute(base: str, href: str) -> str:
    if not href:
        return ""
    href = href.strip()
    if href.startswith(("#", "javascript:", "mailto:", "data:", "tel:")):
        return ""
    try:
        full, _ = urldefrag(urljoin(base, href))
    except ValueError:
        return ""
    return full if full.startswith(("http://", "https://")) else ""


def parse(html: str, url: str) -> PageInfo:
    parser = _Parser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # malformed markup must never break a crawl
        pass
    title = (parser.title or "").strip()
    if not title:
        for key in ("og:title", "twitter:title"):
            if parser.metas.get(key):
                title = parser.metas[key]
                break
    links = [absolute(url, href) for href in parser.links]
    anchors = []
    for href, text in parser.anchors:
        full = absolute(url, href)
        if full:
            anchors.append((full, text))
    return PageInfo(
        url=url,
        title=title[:300],
        links=[link for link in links if link],
        anchors=anchors,
        videos=[absolute(url, src) for src in parser.videos if absolute(url, src)],
        sources=[absolute(url, src) for src in parser.sources if absolute(url, src)],
        iframes=[absolute(url, src) for src in parser.iframes if absolute(url, src)],
        metas=parser.metas,
        scripts=[absolute(url, src) for src in parser.scripts if absolute(url, src)],
        text=" ".join(parser.text)[:20000],
        html=html or "",
    )


def site_host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def base_root(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def extension(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext in (*STREAM_EXTENSIONS, *IMAGE_EXTENSIONS):
        if path.endswith(ext):
            return ext
    return ""


def is_stream_url(url: str) -> bool:
    return extension(url) in STREAM_EXTENSIONS


def looks_like_sitemap(url: str, body: str = "") -> bool:
    return url.lower().endswith(".xml") or "<urlset" in body[:2000] or "<sitemapindex" in body[:2000]


def parse_sitemap(body: str, base: str) -> tuple[list[str], list[str]]:
    """Return (page_urls, nested_sitemap_urls) from a sitemap document."""
    locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", body or "", re.IGNORECASE)
    urls = [absolute(base, loc) for loc in locs]
    urls = [u for u in urls if u]
    nested = [u for u in urls if u.lower().endswith(".xml") or "sitemap" in u.lower()]
    pages = [u for u in urls if u not in nested]
    return pages, nested
