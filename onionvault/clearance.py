"""Cloudflare clearance: let a real browser pass the challenge, keep its cookie.

A managed challenge ("Just a moment...") is a JavaScript puzzle, not a CAPTCHA:
the page runs it and Cloudflare hands back ``cf_clearance``. Requests with a
browser TLS fingerprint still fail, because the check happens inside the page,
so the honest way through is to run a browser once per host and reuse the cookie
it earns. This module does that with the installed Chromium (through Playwright
when present, otherwise through ``--dump-dom``), caches the cookie per host in
SQLite, and seeds ordinary sessions with it.

Nothing here solves a CAPTCHA or forces an interactive check: when the page keeps
asking, the caller gets the reason instead of a fake success.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from . import browser as dom_browser

CLEARANCE_COOKIES = ("cf_clearance", "__cf_bm")
CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "attention required",
    "cf-mitigated",
)


@dataclass
class Clearance:
    host: str
    cookies: dict[str, str] = field(default_factory=dict)
    user_agent: str = ""
    obtained_at: float = 0.0

    def fresh(self, ttl_seconds: int) -> bool:
        return bool(self.cookies) and (time.time() - self.obtained_at) < ttl_seconds

    def header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())


def host_key(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def is_challenge(status: int, body: str) -> bool:
    if status not in (403, 429, 503):
        return False
    lowered = (body or "")[:4000].lower()
    return any(marker in lowered for marker in CHALLENGE_MARKERS)


def challenged_title(title: str) -> bool:
    lowered = (title or "").lower()
    return any(marker in lowered for marker in CHALLENGE_MARKERS)


def chrome_version(executable: str = "") -> str:
    exe = executable or dom_browser.binary()
    if not exe:
        return ""
    try:
        output = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"(\d+\.\d+\.\d+\.\d+)", output)
    return match.group(1) if match else ""


def user_agent(executable: str = "") -> str:
    """A Chrome UA that matches the installed binary, so the two agree."""
    version = chrome_version(executable)
    if not version:
        version = "120.0.0.0"
    return (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{version} Safari/537.36"
    )


STEALTH_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
"""


def playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:
        return False
    return True


def visit(url: str, *, wait_ms: int = 30000, executable: str = "", headless: bool = True) -> dict[str, Any]:
    """Open ``url`` in Chromium and report cookies, title, final URL and DOM."""
    exe = executable or dom_browser.binary() or "/usr/bin/chromium"
    if playwright_available():
        return _visit_playwright(url, wait_ms=wait_ms, executable=exe, headless=headless)
    return _visit_dump_dom(url, wait_ms=wait_ms, executable=exe)


def _visit_playwright(url: str, *, wait_ms: int, executable: str, headless: bool) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    agent = user_agent(executable)
    with sync_playwright() as runner:
        instance = runner.chromium.launch(
            executable_path=executable,
            headless=headless,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--disable-features=Translate,BackForwardCache",
            ],
        )
        try:
            context = instance.new_context(
                user_agent=agent,
                viewport={"width": 1366, "height": 900},
                locale="en-US",
                extra_http_headers={"accept-language": "en-US,en;q=0.9"},
            )
            context.add_init_script(STEALTH_SCRIPT)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=wait_ms)
            waited = 0
            while waited < wait_ms and challenged_title(page.title()):
                page.wait_for_timeout(1500)
                waited += 1500
            title = page.title()
            return {
                "cookies": {cookie["name"]: cookie["value"] for cookie in context.cookies()},
                "user_agent": agent,
                "title": title,
                "url": page.url,
                "html": page.content(),
                "challenged": challenged_title(title),
            }
        finally:
            instance.close()


def _visit_dump_dom(url: str, *, wait_ms: int, executable: str) -> dict[str, Any]:
    """Fallback without Playwright: no cookie jar, only the settled DOM."""
    html = dom_browser.dump_dom(url, wait_ms=wait_ms)
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.IGNORECASE | re.DOTALL)
    if match:
        title = match.group(1).strip()
    return {
        "cookies": {},
        "user_agent": user_agent(executable),
        "title": title,
        "url": url,
        "html": html,
        "challenged": challenged_title(title) or not html,
    }


def solve(url: str, *, executable: str = "", wait_ms: int = 30000) -> Clearance:
    """Run the challenge once and return the clearance it earns."""
    result = visit(url, wait_ms=wait_ms, executable=executable)
    earned = {
        name: value for name, value in result["cookies"].items() if name in CLEARANCE_COOKIES
    }
    if not earned:
        raise RuntimeError(
            f"{host_key(url)}: no clearance cookie (title={result['title'][:60]!r})"
        )
    return Clearance(
        host=host_key(url),
        cookies=result["cookies"],
        user_agent=result["user_agent"],
        obtained_at=time.time(),
    )


def stored(db, url: str, ttl_seconds: int) -> Clearance | None:
    row = db.clearance(host_key(url))
    if not row:
        return None
    clearance = Clearance(
        host=row["host"],
        cookies=json.loads(row["cookies"] or "{}"),
        user_agent=row["user_agent"] or "",
        obtained_at=float(row["obtained_at"] or 0),
    )
    return clearance if clearance.fresh(ttl_seconds) else None


def ensure(db, settings, url: str) -> Clearance:
    """A fresh clearance for the host, solved now when the cached one is cold."""
    ttl = settings.int("clearance_minutes") * 60
    cached = stored(db, url, ttl)
    if cached:
        return cached
    clearance = solve(url, executable=settings.str("chromium_path"))
    db.save_clearance(clearance.host, clearance.cookies, clearance.user_agent, clearance.obtained_at)
    return clearance


def apply(session, clearance: Clearance) -> None:
    """Seed a requests/curl_cffi session with the earned cookies and UA."""
    for name, value in clearance.cookies.items():
        session.cookies.set(name, value)
    if clearance.user_agent:
        session.headers["User-Agent"] = clearance.user_agent
