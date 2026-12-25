"""Headless Chromium resolver for players that only exist after JavaScript.

Some themes assemble the manifest in obfuscated JS (`decryptLink(...)`) or
hide it behind an anti-bot check. Nothing static sees that, so for sites whose
config sets `"browser": true` the adapter asks a real browser for the rendered
DOM as a last resort. Without a chromium binary the helper reports itself
unavailable and the adapter keeps its static result.
"""

from __future__ import annotations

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


def dump_dom(url: str, *, wait_ms: int = 12000, timeout: int = 60) -> str:
    """Render a page and return the settled DOM (empty string when unavailable)."""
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
