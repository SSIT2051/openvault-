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


def render_dom(url: str, *, wait_ms: int = 12000, timeout: int = 90) -> str:
    """Render a page in a real Chromium that keeps its cookies between runs.

    ``--dump-dom`` starts a browser with no history, and Cloudflare answers it
    with a challenge page every single time. A persistent profile keeps the
    clearance cookie the first pass earned, and the headed window on the console
    display is one the challenge accepts. Returns "" when Playwright is absent.
    """
    exe = binary()
    if not exe:
        return ""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return ""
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
                page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
                page.wait_for_timeout(min(wait_ms, 20000))
                return page.content()
            finally:
                context.close()
    except Exception:
        return ""


def dump_dom(url: str, *, wait_ms: int = 12000, timeout: int = 60) -> str:
    """Render a page and return the settled DOM (empty string when unavailable)."""
    rendered = render_dom(url, wait_ms=wait_ms, timeout=max(60, timeout))
    if rendered:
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
