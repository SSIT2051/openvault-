"""Find a direct stream URL on a page yt-dlp has no extractor for.

Three shapes cover almost every "unsupported URL" site:

* the page already names the media (``sources:[{file:"…master.m3u8"}]``);
* the player is one hop away, either in an iframe or behind a base64 blob in a
  script tag, and that hop only answers when it is given the site as referer;
* the player script is packed with Dean Edwards' ``p,a,c,k,e,d`` packer, which
  hides the manifest until it is unpacked.

None of this needs a browser: every request is a plain fetch with the site's
own referer, which is what the player checks.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urljoin

MEDIA_RE = re.compile(
    r"""https?://[^\s"'<>\\]+?\.(?:m3u8|mp4|webm|m4v)(?:\?[^\s"'<>\\]*)?""",
    re.I,
)
PACKED_RE = re.compile(
    r"""eval\(\s*function\s*\(\s*p\s*,\s*a\s*,\s*c\s*,\s*k\s*,\s*e\s*,\s*[dr]\s*\)"""
    r"""\s*\{(.*?)\}\s*\(\s*'(.*?)'\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*'(.*?)'\s*\.split""",
    re.S,
)
IFRAME_RE = re.compile(r"""<iframe[^>]+src=["']([^"']+)["']""", re.I)
B64_IFRAME_RE = re.compile(r"""["']iframe_url["']\s*:\s*["']([A-Za-z0-9+/=]{24,})["']""")
DIGITS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
# Players sprinkle advert clips into the same markup as the film. These hosts
# served Big Buck Bunny, not the video the row is about.
AD_HOSTS = (
    "brittanytotalunder",
    "test-videos.co.uk",
    "bigbuckbunny",
    "/sample",
    "saawsedge",
    "pemsrv",
    "juicyads",
    "exoclick",
    "popads",
    "popcash",
    "hilltopads",
    "trafficjunky",
    "doubleclick",
    "googlesyndication",
    "googletagmanager",
    "cloudflareinsights",
)


def _unbase(number: int, base: int) -> str:
    if number == 0:
        return "0"
    out = ""
    while number:
        out = DIGITS[number % base] + out
        number //= base
    return out


def unpack(text: str) -> str:
    """Decode ``eval(function(p,a,c,k,e,d){…}('payload',base,count,'k|k|…'))``."""
    match = PACKED_RE.search(text)
    if not match:
        return ""
    payload, base, count, words = match.group(2), int(match.group(3)), int(match.group(4)), match.group(5)
    keys = words.split("|")

    def swap(match_: re.Match[str]) -> str:
        word = match_.group(0)
        try:
            index = int(word, base)
        except ValueError:
            return word
        if 0 <= index < len(keys) and keys[index]:
            return keys[index]
        return word

    if len(keys) < count:
        keys += [""] * (count - len(keys))
    return re.sub(r"\b\w+\b", swap, payload.replace("\\'", "'").replace("\\/", "/"))


def media_urls(text: str) -> list[str]:
    """Every media URL in ``text``, keeping a master playlist first."""
    seen: list[str] = []
    for url in MEDIA_RE.findall(text or ""):
        url = url.replace("\\/", "/").replace("&amp;", "&")
        lowered = url.lower()
        if any(marker in lowered for marker in AD_HOSTS):
            continue
        if url not in seen:
            seen.append(url)
    seen.sort(key=lambda u: (".m3u8" not in u.lower(), "master" not in u.lower()))
    return seen


def decode_blobs(html: str) -> list[str]:
    """Every base64 field in the page that turns out to hold a URL."""
    found: list[str] = []
    for raw in B64_IFRAME_RE.findall(html or ""):
        try:
            decoded = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "ignore")
        except Exception:
            continue
        if decoded.startswith("http") and decoded not in found:
            found.append(decoded)
    return found


def iframe_urls(html: str, base: str) -> list[str]:
    found: list[str] = []
    for src in IFRAME_RE.findall(html or ""):
        src = src.strip()
        if not src or src.startswith(("javascript:", "#", "about:", "data:")):
            continue
        if src.startswith("//"):
            src = "https:" + src
        elif not src.startswith("http"):
            src = urljoin(base, src)
        if src not in found:
            found.append(src)
    return found


def gateway_target(cfg: dict[str, Any], html: str) -> str:
    """Follow the ``window.cfg`` indirection these gateways use.

    The page carries a config with a container id, a base URL and the names of
    three attributes; the real player address is the attributes joined and
    reversed, appended to the base as ``?xr=``.
    """
    cid = cfg.get("cid")
    keys = cfg.get("keys") or []
    base = cfg.get("base") or ""
    rtype = cfg.get("rtype") or "x"
    if not (cid and keys and base):
        return ""
    element = re.search(r'<[^>]+id="%s"[^>]*>' % re.escape(str(cid)), html or "")
    if not element:
        return ""
    parts = []
    for key in keys:
        found = re.search(r'%s="([^"]*)"' % re.escape(str(key)), element.group(0))
        if not found:
            return ""
        parts.append(found.group(1))
    token = "".join(parts)[::-1]
    return f"{base}?{rtype}r={token}"


def gateway_config(html: str) -> dict[str, Any]:
    """The ``window.cfg`` object a gateway page declares, if it declares one."""
    match = re.search(r"window\.cfg\s*=\s*(\{.*?\})\s*;", html or "", re.S)
    if not match:
        return {}
    text = match.group(1)
    cfg: dict[str, Any] = {}
    for key in ("cid", "base", "rtype", "cls"):
        found = re.search(r"%s\s*:\s*'([^']*)'" % key, text)
        if found:
            cfg[key] = found.group(1)
    keys = re.findall(r"'(data-[0-9a-fA-F]+)'", text)
    if keys:
        cfg["keys"] = keys[:3]
    return cfg


def resolve_streams(
    page_url: str,
    html: str,
    *,
    fetch,
    depth: int = 3,
    referer: str = "",
    limit: int = 6,
) -> list[dict[str, str]]:
    """Walk a watch page until a manifest or file URL turns up.

    ``fetch(url, referer)`` returns ``(status, body, location)``. The referer is
    the site that embeds the player: player hosts refuse a bare request, which
    is why a plain fetch of the iframe answers "embed restricted".
    """
    origin = referer or page_url
    candidates: list[dict[str, str]] = []

    def add(url: str, ref: str) -> None:
        if not any(item["url"] == url for item in candidates):
            candidates.append({"url": url, "referer": ref})

    for url in [*media_urls(html), *script_media(html)]:
        add(url, origin)
    if candidates:
        return candidates[:limit]

    queue: list[tuple[str, str, int]] = []
    for url in decode_blobs(html) + iframe_urls(html, page_url):
        queue.append((url, origin, 1))
    cfg = gateway_config(html)
    target = gateway_target(cfg, html) if cfg else ""
    if target:
        queue.append((target, origin, 1))

    seen: set[str] = set()
    while queue and len(candidates) < limit:
        url, ref, level = queue.pop(0)
        if url in seen or level > depth:
            continue
        seen.add(url)
        try:
            status, body, location = fetch(url, ref)
        except Exception:
            continue
        if status in (301, 302, 303, 307, 308) and location:
            queue.append((location, _site_root(ref) or ref, level + 1))
            continue
        for found in [*media_urls(body), *script_media(body)]:
            add(found, _site_root(url) or url)
        unpacked = unpack(body)
        if unpacked:
            for found in media_urls(unpacked):
                add(found, _site_root(url) or url)
        inner = gateway_target(gateway_config(body), body)
        if inner:
            queue.append((inner, ref, level + 1))
        for next_url in decode_blobs(body) + iframe_urls(body, url):
            queue.append((next_url, _site_root(url) or url, level + 1))
        if len(candidates) >= limit:
            break
    return candidates[:limit]


STRENCODE_RE = re.compile(
    r"""strencode2?\(\s*["']([^"']+)["']\s*,\s*["']([^"']*)["']\s*\)"""
)


def strencode(payload: str, key: str) -> list[str]:
    """Decode the ``strencode2(payload, key)`` obfuscation these players use.

    The payload is XORed with the repeating key, and the key may itself be
    empty (a single-byte shift). Both readings are returned so the caller can
    pick whichever comes out as a URL.
    """
    out: list[str] = []
    if not payload:
        return out
    for shift in (0, 1, 2):
        if key:
            decoded = "".join(
                chr(ord(char) ^ (ord(key[(index + shift) % len(key)]) & 0xFF))
                for index, char in enumerate(payload)
            )
        else:
            decoded = "".join(chr(ord(char) ^ shift) for char in payload)
        if "http" in decoded or decoded.startswith("/"):
            out.append(decoded)
    return out


def script_media(html: str) -> list[str]:
    """Media URLs a page keeps inside an obfuscated script call."""
    found: list[str] = []
    for payload, key in STRENCODE_RE.findall(html or ""):
        for decoded in strencode(payload, key):
            for url in media_urls(decoded):
                if url not in found:
                    found.append(url)
    return found


def _site_root(url: str) -> str:
    match = re.match(r"(https?://[^/]+)", url or "")
    return match.group(1) + "/" if match else ""


def candidates_from(value: Iterable[Any]) -> list[dict[str, str]]:
    """Normalise a resolution's candidates, which may be strings or dicts."""
    out: list[dict[str, str]] = []
    for item in value or []:
        if isinstance(item, dict):
            out.append({"url": str(item.get("url") or ""), "referer": str(item.get("referer") or "")})
        elif isinstance(item, str) and item:
            out.append({"url": item, "referer": ""})
    return [item for item in out if item["url"]]


def to_json(candidates: list[dict[str, str]]) -> str:
    return json.dumps(candidates, ensure_ascii=False)
