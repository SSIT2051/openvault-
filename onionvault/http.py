"""HTTP helpers: one session factory that honours proxy and user-agent settings."""

from __future__ import annotations

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def session(settings, *, retries: int = 2, pool: int = 16) -> requests.Session:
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
    adapter = HTTPAdapter(max_retries=retry, pool_connections=pool, pool_maxsize=pool)
    sess.mount("http://", adapter)
    sess.mount("https://", adapter)
    proxies = {}
    proxy = settings.proxy_url()
    if proxy:
        proxies = {"http": proxy, "https": proxy}
    sess.proxies.update(proxies)
    sess.request_timeout = settings.int("http_timeout")
    return sess


def get_text(sess: requests.Session, url: str, *, timeout: int | None = None) -> tuple[int, str, str]:
    resp = sess.get(url, timeout=timeout or getattr(sess, "request_timeout", 30), allow_redirects=True)
    resp.encoding = resp.encoding or "utf-8"
    return resp.status_code, resp.text, str(resp.url)
