"""Encrypted third-party players.

Some sites do not serve a media URL at all: they embed a player that only
answers when the request carries the site's Referer, and the real playlist is
handed out encrypted. Cossora (used by cosplaytele) does exactly that:

    page      -> <iframe src="https://cossora.stream/embed/<uuid>">
    embed     -> videoURL = '<base64>'  and  decryptLink(videoURL, '<32 hex>')
    plaintext -> https://cossora.stream/api-embed/<uuid>/index.m3u8?token=<jwt>

The cipher is AES-256-CBC seeded with the hex key as raw bytes and a zero IV;
the first 16 bytes of the plaintext are the previous block's noise, the URL
follows. The token is IP-bound and expires, so it must be minted per download.
"""

from __future__ import annotations

import base64
import re
from typing import Any

URL_RE = re.compile(r"https?://[^\s'\"<>\\\x00-\x1f]+")
EMBED_RE = {
    "cossora": re.compile(r"https?://(?:www\.)?cossora\.stream/embed/([0-9a-fA-F-]{36})"),
}
VIDEO_RE = re.compile(r"videoURL\s*=\s*'([^']+)'")
KEY_RE = re.compile(r"decryptLink\(\s*videoURL\s*,\s*'([0-9a-fA-F]{32})'\s*\)")


def embeds(text: str) -> list[dict[str, str]]:
    """Encrypted players embedded in a page, in page order."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for kind, pattern in EMBED_RE.items():
        for match in pattern.finditer(text or ""):
            token = match.group(1)
            if token in seen:
                continue
            seen.add(token)
            out.append({"kind": kind, "id": token, "url": match.group(0)})
    return out


def _decrypt(blob: str, key: str) -> str:
    from Crypto.Cipher import AES

    blob = blob.strip().rstrip("=")
    raw = base64.b64decode(blob + "=" * (-len(blob) % 4))
    plain = AES.new(key.encode(), AES.MODE_CBC, b"\x00" * 16).decrypt(raw)
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
        plain = plain[:-pad]
    text = plain[16:].decode("utf-8", "replace")
    match = URL_RE.search(text)
    if not match:
        # a different block layout: look at the whole plaintext
        text = plain.decode("utf-8", "replace")
        match = URL_RE.search(text)
    if not match:
        raise ValueError("no media url in decrypted payload")
    return match.group(0).rstrip("\\")


def cossora(embed_id: str, http, *, referer: str) -> dict[str, Any]:
    """Signed playlist behind a cossora embed; needs the page as Referer."""
    url = f"https://cossora.stream/embed/{embed_id}"
    headers = {"Referer": referer, "Origin": _origin(referer)}
    try:
        resp = http.get(url, headers=headers, timeout=45)
    except Exception as exc:
        return {"urls": [], "error": f"cossora embed: {exc}"[:200]}
    if resp.status_code != 200:
        return {"urls": [], "error": f"cossora embed: HTTP {resp.status_code}"}
    html = resp.text
    blob = VIDEO_RE.search(html)
    key = KEY_RE.search(html)
    if not blob or not key:
        return {"urls": [], "error": "cossora embed: no encrypted payload"}
    try:
        stream = _decrypt(blob.group(1), key.group(1))
    except Exception as exc:
        return {"urls": [], "error": f"cossora decrypt: {exc}"[:200]}
    return {"urls": [stream], "error": "", "referer": referer, "headers": headers}


def resolve(text: str, http, *, referer: str) -> dict[str, Any]:
    """First working encrypted player on a page."""
    errors: list[str] = []
    for item in embeds(text):
        if item["kind"] == "cossora":
            found = cossora(item["id"], http, referer=referer)
            if found.get("urls"):
                return found
            errors.append(found.get("error") or "cossora failed")
    return {"urls": [], "error": "; ".join(errors)[:200]}


def _origin(url: str) -> str:
    match = re.match(r"(https?://[^/]+)", url or "")
    return match.group(1) if match else ""
