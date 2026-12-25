"""HTTP helpers: one session factory that honours proxy, UA and TLS impersonation.

Cloudflare-protected tube sites only answer requests whose TLS fingerprint looks
like a browser, so the session prefers curl_cffi and falls back to requests.
"""

from __future__ import annotations

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def impersonation(settings) -> str:
    """Chrome fingerprint name, or "" to disable impersonation."""
    value = settings.str("impersonate").strip().lower()
    if value in ("", "off", "false", "0", "none"):
        return ""
    if value in ("on", "true", "1", "yes"):
        return "chrome"
    return value


def session(settings, *, retries: int = 2, pool: int = 16):
    sess = requests.Session()
    impersonate = impersonation(settings)
    if impersonate:
        try:
            from curl_cffi import requests as curl_requests

            sess = curl_requests.Session(impersonate=impersonate)
        except Exception:  # curl_cffi optional: plain requests still works
            sess = requests.Session()

    sess.headers.update(
        {
            "User-Agent": settings.str("user_agent"),
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    retry = Retry(
        total=retries,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD", "POST"}),
        raise_on_status=False,
    )
    if isinstance(sess, requests.Session):
        adapter = HTTPAdapter(max_retries=retry, pool_connections=pool, pool_maxsize=pool)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
    proxy = settings.proxy_url()
    if proxy:
        sess.proxies.update({"http": proxy, "https": proxy})
    sess.request_timeout = settings.int("http_timeout")
    # A crawl that announces itself can be let through; one that does not gets
    # the challenge page. Signing is skipped until a public https base exists.
    from . import botauth

    return botauth.wrap(sess, settings)


def get_text(sess, url: str, *, timeout: int | None = None) -> tuple[int, str, str]:
    resp = sess.get(url, timeout=timeout or getattr(sess, "request_timeout", 30), allow_redirects=True)
    resp.encoding = resp.encoding or "utf-8"
    return resp.status_code, resp.text, str(resp.url)
