"""Small HTML inspection helpers (no third-party parser dependency)."""

from __future__ import annotations

import base64
import binascii
import json
import html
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
        self.rel_tags: list[tuple[str, str]] = []
        self._anchor_href = ""
        self._anchor_text: list[str] = []
        self._anchor_rel = ""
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
            self._anchor_rel = attr.get("rel", "")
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
            text = " ".join(self._anchor_text).strip()
            self.anchors.append((self._anchor_href, text))
            if "tag" in self._anchor_rel.split() and text:
                self.rel_tags.append((self._anchor_href, text))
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
    status: int = 200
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
    rel_tags: list[tuple[str, str]] = field(default_factory=list)

    def meta(self, *keys: str) -> str:
        for key in keys:
            value = self.metas.get(key.lower())
            if value:
                return value
        return ""

    def tags(self, limit: int = 20) -> list[str]:
        """Category/tag labels: rel=tag anchors, /tag/ links and the keywords meta."""
        out: list[str] = []
        for _href, text in self.rel_tags:
            out.append(text)
        for href, text in self.anchors:
            if re.search(r"/(?:tag|tags|category|categories)/[^/?#]+", href) and text:
                out.append(text)
        for value in (self.meta("keywords"), self.meta("article:tag"), self.meta("video:tag")):
            out.extend(part.strip() for part in value.split(","))
        seen: set[str] = set()
        tags: list[str] = []
        for raw in out:
            tag = re.sub(r"\s+", " ", raw).strip(" ,.")
            key = tag.lower()
            if tag and key not in seen and len(tag) <= 60:
                seen.add(key)
                tags.append(tag)
            if len(tags) >= limit:
                break
        return tags

    def duration(self) -> float:
        """Page duration in seconds: meta tags first, then the player JSON."""
        for key in ("og:video:duration", "video:duration"):
            value = self.metas.get(key) or ""
            try:
                if float(value) > 0:
                    return float(value)
            except ValueError:
                pass
        match = re.search(r'"duration"\s*:\s*"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?"', self.html)
        if match:
            hours, minutes, seconds = (int(part or 0) for part in match.groups())
            return float(hours * 3600 + minutes * 60 + seconds)
        match = re.search(r'"duration"\s*:\s*(\d+(?:\.\d+)?)\s*[,}]', self.html)
        if match:
            return float(match.group(1))
        return 0.0

    def own_ids(self) -> set[str]:
        """Identifiers the page claims as its own video, as strings."""
        ids: set[str] = set()
        for key in ("video_id", "videoId", "vid"):
            match = re.search(rf'"{key}"\s*:\s*"?(\d{{4,}})"?', self.html)
            if match:
                ids.add(match.group(1))
        canonical = self.meta("og:url") or ""
        for match in re.finditer(r"/(\d{5,})(?:[/?]|$)", canonical):
            ids.add(match.group(1))
        return ids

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
        out.extend(unpacked_urls(self.html))
        seen: set[str] = set()
        ordered: list[str] = []
        for url in out:
            # Markup escapes & as &amp;; sending that on breaks signed URLs.
            full = absolute(self.url, html.unescape(url))
            if full and full not in seen:
                seen.add(full)
                ordered.append(full)
        return ordered

    def embeds(self) -> list[str]:
        out = [absolute(self.url, src) for src in self.iframes if absolute(self.url, src)]
        out.extend(player_token_urls(self.html))
        out.extend(decoded_iframes(self.html, self.url))
        for url in unpacked_urls(self.html):
            if not _STREAM_RE.match(url):
                out.append(absolute(self.url, url))
        seen: set[str] = set()
        return [url for url in out if url and not (url in seen or seen.add(url))]


_HEIGHT_RE = re.compile(r"(?:^|[^0-9])(1080|720|540|480|360|270|240|180)\s*[pP](?:[^a-z]|$)")
_TAG_HEIGHTS = {"uhd": 2160, "4k": 2160, "fhd": 1080, "hd": 720, "sd": 480, "low": 270}


def stream_height(url: str) -> int:
    """Best guess at the rendition a stream URL names, 0 when it says nothing."""
    tail = url.split("?")[0]
    match = _HEIGHT_RE.search(tail)
    if match:
        return int(match.group(1))
    lowered = tail.lower()
    for tag, height in _TAG_HEIGHTS.items():
        if re.search(rf"[._-]{tag}[._-]", lowered):
            return height
    return 0


def rank_streams(urls: list[str]) -> list[str]:
    """Order candidates so the highest quality comes first.

    A master playlist carries every rendition and lets the downloader negotiate,
    so it beats a fixed file; between files the height in the name decides.
    Ties keep their original order, which preserves the site's own preference.
    """
    def score(item: tuple[int, str]) -> tuple[int, int, int]:
        index, url = item
        lowered = url.split("?")[0].lower()
        playlist = lowered.endswith((".m3u8", ".mpd")) or ".m3u8/" in lowered
        master = playlist and any(tag in lowered for tag in ("master", "urlset", "/m3u8-v", "playlist"))
        return (
            3 if master else 2 if playlist else 1,
            stream_height(url),
            -index,
        )

    return [url for _index, url in sorted(enumerate(urls), key=score, reverse=True)]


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


TITLE_META = ("og:title", "twitter:title")
PLAYER_TITLE_KEYS = ("video_title", "videoTitle")


def _site_label(url: str) -> str:
    host = site_host(url)
    for prefix in MOBILE_PREFIXES:
        if host.startswith(prefix):
            host = host[len(prefix):]
            break
    return host.split(".")[0] if host else ""


def _is_site_name(title: str, url: str) -> bool:
    """True when a page title is only the site's own name ("Pornhub")."""
    flat = re.sub(r"[^a-z0-9]", "", title.lower())
    if not flat:
        return True
    label = _site_label(url)
    return flat in {label, f"{label}com", site_host(url).replace(".", "")}


def _player_title(html: str) -> str:
    """Read the title a tube site keeps in its player JSON, not in <title>."""
    for key in PLAYER_TITLE_KEYS:
        match = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.){{2,200}})"', html or "")
        if match:
            try:
                return json.loads(f'"{match.group(1)}"').strip()
            except json.JSONDecodeError:
                return match.group(1).strip()
    return ""


def parse(html: str, url: str) -> PageInfo:
    parser = _Parser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # malformed markup must never break a crawl
        pass
    title = (parser.title or "").strip()
    meta_title = next((parser.metas[key] for key in TITLE_META if parser.metas.get(key)), "")
    if not title or _is_site_name(title, url):
        # A tube page often titles itself after the brand and keeps the real
        # name in a meta tag or the player JSON.
        title = meta_title or title
    if _is_site_name(title, url):
        title = _player_title(html) or title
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


MOBILE_PREFIXES = ("www.", "m.", "mobile.", "touch.")


_TITLE_NOISE = re.compile(
    r"^(?:HD\s*\d{0,3}|9\d|\d{1,2}:\d{2}(?::\d{2})?)\s+", re.I
)


def clean_title(text: str) -> str:
    """Strip the badges listing pages glue in front of a title.

    A 91porn anchor reads "HD 91 00:14:32 My girl ...", which would otherwise be
    stored (and uploaded) as the name of the video.
    """
    out = " ".join((text or "").split())
    for _ in range(4):
        trimmed = _TITLE_NOISE.sub("", out, count=1)
        if trimmed == out:
            break
        out = trimmed
    return out


def canonical_host(url: str) -> str:
    """The host without a www/mobile prefix, so one site has one identity.

    Tube sites hand out the same video as ``www.``, ``m.`` and bare domains, and
    a player page reachable at three names is still one site to the crawler.
    """
    host = site_host(url)
    for prefix in MOBILE_PREFIXES:
        if host.startswith(prefix):
            return host[len(prefix):]
    return host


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


def unpacked_urls(html: str) -> list[str]:
    """Media URLs hidden in Dean Edwards packed JS (very common on tube players)."""
    out: list[str] = []
    for match in _PACKED_RE.finditer(html):
        try:
            source = _unpack_js(match.group(1), int(match.group(2)), int(match.group(3)), match.group(4))
        except (ValueError, IndexError):
            continue
        out.extend(m.group(0) for m in _STREAM_RE.finditer(source))
        out.extend(m.group(1) for m in _HLS_KEY_RE.finditer(source))
    return out


def decoded_iframes(html: str, base: str) -> list[str]:
    """Stream buttons store their iframe URL base64-encoded (wp-btn-iframe plugin)."""
    out: list[str] = []
    for match in _IFRAME_B64_RE.finditer(html):
        raw = match.group(1)
        try:
            url = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            continue
        if url.startswith("http"):
            full = absolute(base, url)
            if full and full not in out:
                out.append(full)
    return out


def _unpack_js(payload: str, radix: int, count: int, words: str) -> str:
    table = words.split("|")

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        try:
            index = int(token, radix)
        except ValueError:
            return token
        if 0 <= index < len(table) and table[index]:
            return table[index]
        return token

    return _WORD_RE.sub(replace, payload)


_PACKED_RE = re.compile(
    r"eval\(function\(p,a,c,k,e,[dr]\)\{.*?\}\('((?:[^'\\]|\\.)*)',(\d+),(\d+),'((?:[^'\\]|\\.)*)'\.split\('\|'\)",
    re.DOTALL,
)
_WORD_RE = re.compile(r"\b[0-9a-zA-Z]+\b")
_HLS_KEY_RE = re.compile(r"""(?:file|src|source|url)\s*[:=]\s*['"]([^'"]+?\.(?:m3u8|mp4)[^'"]*)['"]""", re.IGNORECASE)
_IFRAME_B64_RE = re.compile(r"""iframe_url['"]?\s*[:=]\s*['"]([A-Za-z0-9+/=]{16,})['"]""")


def player_token_urls(html: str) -> list[str]:
    """wp-btn-iframe style players build their URL from reversed data-* tokens."""
    cfg = _PLAYER_CFG_RE.search(html)
    if not cfg:
        return []
    cid, base, rtype, keys_raw = cfg.group(1), cfg.group(2), cfg.group(3), cfg.group(4)
    keys = re.findall(r"""['"]([^'"]+)['"]""", keys_raw)
    element = re.search(r"<[^>]*id=['\"]%s['\"][^>]*>" % re.escape(cid), html)
    if not element or not keys:
        return []
    attrs = dict(re.findall(r"""([\w:.-]+)=["']([^"']*)["']""", element.group(0)))
    token = "".join(attrs.get(key, "") for key in keys)
    if not token:
        return []
    joiner = "" if base.endswith(("/", "?")) else "/"
    return [f"{base}{joiner}?{rtype}r={token[::-1]}"]


_PLAYER_CFG_RE = re.compile(
    r"cid:\s*['\"]([^'\"]+)['\"].*?base:\s*['\"]([^'\"]+)['\"].*?rtype:\s*['\"]([^'\"]+)['\"].*?keys:\s*\[([^\]]+)\]",
    re.DOTALL,
)
