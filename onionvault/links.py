"""Short-lived links that let another hoster pull a local file.

Byse cannot take the bytes from this machine (its upload node drops the
connection) and its remote upload only accepts a direct file link, so the file
is offered on our own origin for as long as the transfer needs. The link is
signed with the app secret and expires, so it is not a public door: without a
valid signature the route answers 404.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from pathlib import Path
from typing import Any


def _secret(settings: Any) -> bytes:
    return str(settings.str("auth_secret") or settings.str("backup_passphrase") or "onionvault").encode()


def sign(settings: Any, media_id: int, expires: int) -> str:
    message = f"pull:{int(media_id)}:{int(expires)}".encode()
    return hmac.new(_secret(settings), message, hashlib.sha256).hexdigest()[:40]


def verify(settings: Any, media_id: int, expires: int, signature: str) -> bool:
    try:
        if int(expires) < int(time.time()):
            return False
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(sign(settings, media_id, int(expires)), str(signature or ""))


def pull_url(settings: Any, media_id: int, *, ttl_minutes: int | None = None) -> str:
    """The link a hoster can fetch, or ``""`` when no public address is set."""
    base = str(settings.str("public_base_url") or "").strip().rstrip("/")
    if not base:
        return ""
    minutes = ttl_minutes if ttl_minutes is not None else int(settings.int("pull_ttl_minutes") or 180)
    expires = int(time.time()) + max(5, minutes) * 60
    return f"{base}/api/public/pull/{int(media_id)}?e={expires}&s={sign(settings, media_id, expires)}"


def local_file(media: dict[str, Any] | None) -> Path | None:
    if not media:
        return None
    path = Path(str(media.get("local_path") or ""))
    return path if path.is_file() else None
