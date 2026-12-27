"""Headless Chromium resolver for players that only exist after JavaScript.

Some themes assemble the manifest in obfuscated JS (`decryptLink(...)`) or
hide it behind an anti-bot check. Nothing static sees that, so for sites whose
config sets `"browser": true` the adapter asks a real browser for the rendered
DOM as a last resort. Without a chromium binary the helper reports itself
unavailable and the adapter keeps its static result.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading

BINARIES = ("chromium", "chromium-browser", "google-chrome", "chrome", "headless_shell")

MEDIA_RE = re.compile(
    r"""https?://[^\s'"<>\\]+?\.(?:m3u8|mp4|m4v|webm)(?:\?[^\s'"<>\\]*)?""", re.IGNORECASE
)


def binary() -> str:
    for name in BINARIES:
        path = shutil.which(name)
        if path:
            return path
    return ""


def available() -> bool:
    return bool(binary())


def profile_dir() -> str:
    home = os.environ.get("OV_HOME") or os.path.join(os.path.dirname(__file__), "..", ".runtime", "ov")
    return os.path.abspath(os.path.join(home, "browser-profile"))


CHALLENGE_MARKERS = (
    "just a moment",
    "challenges.cloudflare.com",
    "checking your browser",
    "attention required",
    "cf-browser-verification",
)


def _challenged(dom: str) -> bool:
    """Whether the page is an anti-bot interstitial rather than the site."""
    if len(dom) < 800:
        # An empty or truncated body is as useless as an interstitial.
        return True
    lowered = dom[:4000].lower()
    return any(marker in lowered for marker in CHALLENGE_MARKERS)


# Chromium refuses a second instance on one profile directory and silently waits
# for the lock, which is how five download threads sat on jav.guru for hours.
_RENDER_LOCK = threading.Lock()
_RENDER_LOCK_WAIT = 30


def render_dom(url: str, *, wait_ms: int = 12000, timeout: int = 90) -> str:
    """Render a page in a real Chromium that keeps its cookies between runs.

    ``--dump-dom`` starts a browser with no history, and Cloudflare answers it
    with a challenge page every single time. A persistent profile keeps the
    clearance cookie the first pass earned, and the headed window on the console
    display is one the challenge accepts. Returns "" when Playwright is absent.
    """
    exe = binary()
    if not exe:
        return None
    if not _RENDER_LOCK.acquire(timeout=_RENDER_LOCK_WAIT):
        # Another render holds the profile; this fetch goes without a browser
        # rather than deadlocking the whole download queue behind it.
        return None
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        _RENDER_LOCK.release()
        return None
    try:
        directory = profile_dir()
        os.makedirs(directory, exist_ok=True)
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                directory,
                executable_path=exe,
                headless=not bool(os.environ.get("DISPLAY")),
                args=["--no-sandbox", "--disable-dev-shm-usage", "--mute-audio"],
                viewport={"width": 1280, "height": 900},
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                for attempt in range(3):
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
                    page.wait_for_timeout(min(wait_ms, 20000))
                    body = page.content()
                    if not _challenged(body):
                        return body
                    # A managed check clears itself once the browser has run for
                    # a few seconds; a reload too early is challenged again.
                    page.wait_for_timeout(6000 * (attempt + 1))
                return ""
            finally:
                context.close()
    except Exception:
        return None
    finally:
        _RENDER_LOCK.release()


def dump_dom(url: str, *, wait_ms: int = 12000, timeout: int = 60) -> str:
    """Render a page and return the settled DOM (empty string when unavailable)."""
    rendered = render_dom(url, wait_ms=wait_ms, timeout=max(60, timeout))
    if rendered is not None:
        # A challenge that survived the retries is the answer: the subprocess
        # fallback would only fetch the same interstitial without cookies.
        return rendered
    exe = binary()
    if not exe:
        return ""
    cmd = [
        exe,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--autoplay-policy=no-user-gesture-required",
        "--mute-audio",
        "--window-size=1280,720",
        f"--virtual-time-budget={wait_ms}",
        "--dump-dom",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout or ""


def media_urls(dom: str) -> list[str]:
    """Manifest/file URLs in a rendered DOM, best-looking first."""
    seen: list[str] = []
    for match in MEDIA_RE.findall(dom or ""):
        cleaned = match.replace("\\/", "/").replace("&amp;", "&")
        if cleaned not in seen:
            seen.append(cleaned)
    def rank(url: str) -> tuple[int, int]:
        low = url.lower()
        score = 0
        if low.endswith(".mp4") or ".mp4?" in low:
            score += 2
        for token in ("master", "index", "playlist", "720", "1080", "2160"):
            if token in low:
                score += 1
        if any(bad in low for bad in ("preview", "thumb", "sprite", "poster", "trailer")):
            score -= 3
        return (-score, len(url))
    return sorted(seen, key=rank)


def resolve(url: str, *, wait_ms: int = 12000, timeout: int = 60) -> list[str]:
    return media_urls(dump_dom(url, wait_ms=wait_ms, timeout=timeout))
