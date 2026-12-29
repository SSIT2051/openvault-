"""Last resort for players that only exist inside a running browser.

Static parsing sees the markup and a rendered DOM sees what JavaScript built,
but neither sees the manifest a player *requests*: obfuscated decryption, an
interstitial the page clicks through itself, a stream that only starts after the
press of a fake "play" button. This module loads the page in the installed
Chromium, presses the buttons a viewer would press, and reports the media URLs
the page actually asked the network for.

It solves no challenge. A managed Cloudflare check returns nothing here, and the
caller says so instead of retrying a page that will never answer.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

MEDIA_RE = re.compile(
    r"""https?://[^\s'"<>\\]+?\.(?:m3u8|mp4|m4v|webm)(?:\?[^\s'"<>\\]*)?""", re.IGNORECASE
)
# Clicking: the buttons a person would try, in the order that usually works.
CLICK_TEXTS = ("stream", "play", "watch", "video", "download", "continue", "skip")
# Elements that look like a player switcher on the tube sites this runs against.
CLICK_SELECTORS = (
    "a.wp-btn-iframe__shortcode",
    "[class*='player'] button",
    "[id*='player'] a",
    "[class*='tab'] a",
)
CHALLENGE_MARKERS = (
    "challenges.cloudflare.com",
    "/cdn-cgi/challenge-platform/",
    "just a moment",
    "checking your browser",
    "attention required",
)
# Ad and tracker noise that would otherwise win the ranking below.
# A master playlist carries every rendition, so yt-dlp can pick the best one;
# a single-rendition playlist locks the copy to whatever the page offered first.
MASTER_HINT = re.compile(r"(master|_tpl_|index\.m3u8|playlist\.m3u8|manifest)", re.IGNORECASE)
NOISE = re.compile(
    r"(doubleclick|googlesyndication|googletagmanager|google-analytics|/ads?[/.]|"
    r"popunder|preview|trailer|sample|pixel\.gif|smartpop|\.jpg|\.png|\.webp)",
    re.IGNORECASE,
)


def available() -> bool:
    try:
        import playwright  # noqa: F401
    except Exception:
        return False
    from . import browser as dom_browser

    return bool(dom_browser.binary())


def media_like(url: str) -> bool:
    return bool(url) and bool(MEDIA_RE.search(url)) and not NOISE.search(url)


def rank(urls: Iterable[str]) -> list[str]:
    """Deduplicate media URLs, playlists first, page-host noise last.

    A player usually asks for the same manifest from several CDN hosts and for a
    poster or a preview next to it; taking the first hit would often mean the
    thumbnail.
    """
    seen: set[str] = set()
    playlists: list[str] = []
    files: list[str] = []
    for url in urls:
        if not media_like(url) or url in seen:
            continue
        seen.add(url)
        path = url.split("?", 1)[0].lower()
        (playlists if path.endswith(".m3u8") else files).append(url)
    playlists.sort(key=lambda url: 0 if MASTER_HINT.search(url) else 1)
    return playlists + files


def _driver(
    page_url: str, *, wait_ms: int, timeout_ms: int, driver: Callable[..., list[str]] | None = None
) -> tuple[list[str], bool]:
    """Return (media urls, challenge seen) from one browser run."""
    if driver is not None:
        return driver(page_url, wait_ms, timeout_ms), False
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return [], False
    from . import browser as dom_browser

    exe = dom_browser.binary()
    if not exe:
        return [], False

    found: list[str] = []
    frames: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=exe,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--mute-audio"],
        )
        try:
            page = browser.new_page(
                viewport={"width": 1280, "height": 720},
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            page.on("request", lambda request: found.append(request.url))
            page.goto(page_url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(min(wait_ms, 5000))
            frames = [frame.url for frame in page.frames]
            for selector in CLICK_SELECTORS:
                try:
                    elements = page.query_selector_all(selector)
                except Exception:
                    elements = []
                for element in elements[:3]:
                    try:
                        element.click(timeout=4000)
                        page.wait_for_timeout(2500)
                    except Exception:
                        continue
            for text in CLICK_TEXTS:
                if found and rank(found):
                    break
                try:
                    locator = page.get_by_text(re.compile(text, re.IGNORECASE)).first
                    locator.click(timeout=3000)
                    page.wait_for_timeout(2500)
                except Exception:
                    continue
            page.wait_for_timeout(min(wait_ms, 6000))
            # A player often lives in a frame, and the frame URL is itself worth
            # handing to yt-dlp when the manifest never surfaced.
            found.extend(frame.url for frame in page.frames)
            body = (page.content() or "")[:400000].lower()
        finally:
            browser.close()

    seen = " ".join(frames + [page_url]).lower() + body
    challenge = any(marker in seen for marker in CHALLENGE_MARKERS)
    return found, challenge


def sniff(
    page_url: str,
    *,
    wait_ms: int = 15000,
    timeout_ms: int = 45000,
    driver: Callable[..., list[str]] | None = None,
) -> dict[str, Any]:
    """Media URLs the page asked for, plus whether a bot check blocked it."""
    if not page_url:
        return {"urls": [], "challenge": False, "error": "no page"}
    if driver is None and not available():
        return {"urls": [], "challenge": False, "error": "browser unavailable"}
    try:
        urls, challenge = _driver(page_url, wait_ms=wait_ms, timeout_ms=timeout_ms, driver=driver)
    except Exception as exc:  # a browser failure is never a download failure
        return {"urls": [], "challenge": False, "error": str(exc)[:200]}
    return {"urls": rank(urls)[:6], "challenge": challenge, "error": ""}
