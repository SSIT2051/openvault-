"""Crawl coverage: what each site variant actually yields, measured.

The question this answers is not "does a regex exist for this site" but "given
this listing URL, how many media rows does the crawler find, can one of them be
resolved to a playable rendition, and how high is that rendition". A variant that
answers with a challenge or an error page is reported as such instead of quietly
counting as covered.

``python -m onionvault.coverage https://jav.guru/ https://www.pornhub.com/``
prints the report; the dashboard and tests use the same function.
"""

from __future__ import annotations

import re
import time
from typing import Any

import requests

from . import clearance, sites
from . import page as html_page
from .http import session


def _challenged(status: int, body: str, title: str = "") -> bool:
    return clearance.is_challenge(status, body) or clearance.challenged_title(title)


def site_for(db, url: str) -> dict[str, Any]:
    """The configured site row for a URL, so the audit uses the real adapter."""
    host = html_page.canonical_host(url)
    if db is not None:
        for row in db.sites():
            if html_page.canonical_host(row.get("url") or "") == host:
                return row
    return {"id": 0, "url": url, "adapter": sites.pick(url), "config": "{}"}


PREVIEW_RE = re.compile(r"(preview|sprite|thumb|poster|trailer|sample)", re.IGNORECASE)
MIN_HEIGHT = 480


def ytdlp_quality(settings, url: str, *, referer: str = "") -> dict[str, Any]:
    """The rendition yt-dlp would actually pick, without downloading it.

    The static markup can advertise a preview loop while the player itself
    offers 1080p, so the quality claim is checked with the same selector the
    downloader uses (``bv*+ba/b``, sorted by resolution).
    """
    try:
        import yt_dlp
    except ImportError:
        return {"available": False, "error": "yt-dlp not installed"}
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "format": "bv*+ba/b",
        "format_sort": ["res", "vcodec:h264", "acodec:aac", "br", "size"],
        "socket_timeout": settings.int("http_timeout"),
        "http_headers": {"User-Agent": settings.str("user_agent"), "Referer": referer or url},
    }
    proxy = settings.proxy_url()
    if proxy:
        opts["proxy"] = proxy
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        return {"available": True, "ok": False, "error": str(exc).splitlines()[0][:200]}
    formats = info.get("formats") or []
    heights = [int(f.get("height") or 0) for f in formats]
    requested = info.get("requested_formats") or []
    chosen = max([int(f.get("height") or 0) for f in requested] or [int(info.get("height") or 0)])
    return {
        "available": True,
        "ok": True,
        "chosen_height": chosen,
        "max_height": max(heights + [chosen, 0]),
        "formats": len(formats),
        "title": (info.get("title") or "")[:120],
        "duration": float(info.get("duration") or 0),
        "extractor": info.get("extractor_key") or "",
    }


def manifest_heights(settings, url: str, referer: str = "") -> list[int]:
    """Heights a master playlist advertises, read from its own manifest."""
    headers = {"User-Agent": settings.str("user_agent")}
    if referer:
        headers["Referer"] = referer
    try:
        resp = requests.get(url, timeout=settings.int("http_timeout"), headers=headers)
        resp.raise_for_status()
    except Exception:
        return []
    heights = sorted({int(match) for match in re.findall(r"RESOLUTION=\d+x(\d+)", resp.text)})
    return heights


def _wants_ytdlp(site: dict[str, Any]) -> bool:
    import json as _json

    raw = site.get("config") or "{}"
    try:
        config = _json.loads(raw) if isinstance(raw, str) else dict(raw)
    except ValueError:
        config = {}
    return bool(config.get("prefer_ytdlp")) or site.get("adapter") == "ytdlp"


def _quality_score(detail: dict[str, Any]) -> tuple[int, int, int]:
    """Playable beats announced-height: a master playlist ends in the top rendition."""
    return (
        1 if detail.get("usable") else 0,
        1 if detail.get("playlist") else 0,
        int(detail.get("best_height") or 0),
    )


def _best_stream(settings, adapter, ctx, item_url: str) -> dict[str, Any]:
    """Resolve one item and say how good its best rendition is.

    A comparison page or a preview loop is not coverage, so a stream that is
    obviously a preview, or shorter than 480p with no playlist behind it, is
    reported as such instead of counted as the site's quality.
    """
    detail = ctx.get(item_url)
    resolution = adapter.resolve(ctx, item_url, detail)
    candidates = html_page.rank_streams(
        [url for url in [resolution.get("stream_url"), *resolution.get("candidates", [])] if url]
    )
    best = candidates[0] if candidates else ""
    height = html_page.stream_height(best) if best else 0
    playlist = bool(re.search(r"\.(?:m3u8|mpd)(?:[?#]|$)", best, re.IGNORECASE))
    preview = bool(best and PREVIEW_RE.search(best) and not playlist)
    renditions: list[int] = []
    if playlist and best:
        renditions = manifest_heights(settings, best, item_url)
    return {
        "streams": len(candidates),
        "renditions": renditions,
        "top_height": max(renditions or [height]),
        "best": best,
        "best_height": height,
        "playlist": playlist,
        "preview": preview,
        "ytdlp": bool(resolution.get("ytdlp")) or bool(resolution.get("use_ytdlp")),
        "usable": bool(best) and not preview and (playlist or height >= MIN_HEIGHT or height == 0),
        "candidates": candidates[:5],
        "title": (detail.title or "")[:120],
        "duration": float(resolution.get("duration") or 0),
    }


def audit_one(settings, url: str, *, db=None, pages: int = 3, depth: int = 1) -> dict[str, Any]:
    """Crawl ``url`` like the crawler does, then judge one real item from it."""
    from .crawler import Crawler

    started = time.monotonic()
    site = dict(site_for(db, url))
    site["url"] = url
    # Every alias redirects to one canonical host, and only that host has a
    # configured adapter, so the audit follows the redirect before crawling.
    redirect = ""
    try:
        landing = sites.SiteContext(settings=settings, http=session(settings), site=site).get(url)
        if landing.url and html_page.canonical_host(landing.url) != html_page.canonical_host(url):
            site = dict(site_for(db, landing.url))
            site["url"] = landing.url
            url = landing.url
            redirect = landing.url
    except Exception:
        redirect = ""
    configured = bool(site.get("id"))
    report: dict[str, Any] = {
        "url": url,
        "adapter": site["adapter"],
        "configured": configured,
        "canonical": redirect,
        "ok": False,
        "items": 0,
        "item_urls": [],
        "resolved": {},
        "error": "",
    }
    crawler = Crawler(db, settings) if db is not None else Crawler.__new__(Crawler)
    if db is None:
        crawler.db, crawler.settings = None, settings
        crawler.stop_event = None
    try:
        found = crawler.discover_items(site, max_pages=pages, depth=depth)
        report["pages"] = found["pages"]
        report["listings_skipped"] = found["listings_skipped"]
        report["visited"] = found["visited"][:6]
        if found["challenge"]:
            report["error"] = f"cloudflare challenge: {found['challenge'][:60]}"
        if found["errors"]:
            report["errors"] = found["errors"][:3]
        report["items"] = len(found["items"])
        report["item_urls"] = [item.page_url for item in found["items"][:5]]
        if not found["items"]:
            report["error"] = report["error"] or "no media rows found from this entry point"
            report["ms"] = int((time.monotonic() - started) * 1000)
            return report

        http = session(settings)
        ctx = sites.SiteContext(settings=settings, http=http, site=site)
        adapter = sites.get(site["adapter"])
        best_seen: dict[str, Any] = {}
        prefer_ytdlp = bool(found["items"]) and _wants_ytdlp(site)
        for item in found["items"][:2]:
            try:
                detail = _best_stream(settings, adapter, ctx, item.page_url)
            except Exception:
                detail = {}
            quality = ytdlp_quality(settings, item.page_url) if prefer_ytdlp or not detail.get("usable") else {}
            if quality:
                detail = dict(detail)
                detail["ytdlp_quality"] = quality
                # yt-dlp saw the player itself: trust it only when it names a real rendition.
                if quality.get("ok") and quality.get("max_height", 0) >= MIN_HEIGHT:
                    detail["best_height"] = max(detail.get("best_height") or 0, quality["max_height"])
                    detail["top_height"] = max(detail.get("top_height") or 0, quality["max_height"])
                    detail["usable"] = True
                    detail["preview"] = False
            if not detail:
                continue
            if _quality_score(detail) > _quality_score(best_seen):
                best_seen = detail
        report["resolved"] = best_seen
        report["ok"] = bool(best_seen.get("usable"))
        if not report["ok"] and not report["error"]:
            report["error"] = (
                "only preview renditions" if best_seen.get("preview") else "no playable rendition"
            )
    except Exception as exc:
        report["error"] = f"crawl failed: {exc}"[:200]
    report["ms"] = int((time.monotonic() - started) * 1000)
    return report


VARIANTS = ("", "www.", "m.")


def variants(host: str, path: str = "") -> list[str]:
    """The URL shapes a site is reached by: bare, www and m.

    A site configured as ``www.example.com/some/path`` is also reachable at
    ``example.com/some/path``; the variant that answers is the one to crawl.
    """
    raw = host.split("://")[-1].strip("/")
    bare_host, _, rest = raw.partition("/")
    tail = path or (f"/{rest}" if rest else "/")
    base = bare_host[4:] if bare_host.startswith("www.") else bare_host[2:] if bare_host.startswith("m.") else bare_host
    return [f"https://{prefix}{base}{tail}" for prefix in VARIANTS]


def audit(settings, urls: list[str], *, db=None, pages: int = 3, depth: int = 1) -> dict[str, Any]:
    reports = [audit_one(settings, url, db=db, pages=pages, depth=depth) for url in urls]
    return {
        "reports": reports,
        "covered": sum(1 for row in reports if row["ok"]),
        "total": len(reports),
        "highest": max(
            ((row.get("resolved") or {}).get("top_height") or 0 for row in reports), default=0
        ),
    }


def main(argv: list[str] | None = None) -> int:
    """``python -m onionvault.coverage URL ...`` — print the report as JSON."""
    import argparse
    import json
    from pathlib import Path

    from .api import AppState

    parser = argparse.ArgumentParser(prog="onionvault.coverage", description=__doc__)
    parser.add_argument("urls", nargs="+")
    parser.add_argument("--home", default="")
    parser.add_argument("--pages", type=int, default=3)
    parser.add_argument("--depth", type=int, default=1)
    parser.add_argument("--variants", action="store_true", help="expand each host to bare, www and m")
    args = parser.parse_args(argv)

    home = Path(args.home) if args.home else None
    state = AppState(home=home)
    urls: list[str] = []
    for url in args.urls:
        urls.extend(variants(url) if args.variants else [url])
    result = audit(state.settings, urls, db=state.db, pages=args.pages, depth=args.depth)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["covered"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
