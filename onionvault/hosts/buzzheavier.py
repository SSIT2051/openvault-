"""Buzzheavier: a keyless host that still lets the file be read back.

GoFile took anonymous uploads but now answers ``notPremium`` on every contents
call, so a GoFile mirror is write-only: the bytes exist, nothing can fetch them
again. Buzzheavier accepts an anonymous ``PUT`` and serves the file to a browser
whose session passed its Cloudflare challenge, so the copy can be verified and
used to seed another hoster. That is what makes it a mirror rather than a
receipt.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import requests

from .. import clearance as cf
from .base import HostClient, HostError, UploadResult

UPLOAD_HOST = "https://w.buzzheavier.com"
DOWNLOAD_HOST = "https://buzzheavier.com"


class BuzzheavierClient(HostClient):
    host = "hoster3"
    label = "Buzzheavier"
    slot = 4
    timeout = 3600

    def configured(self) -> bool:
        return True

    def api(self) -> str:
        return self.settings.str("buzzheavier_api") or UPLOAD_HOST

    def domain(self) -> str:
        return self.settings.str("buzzheavier_domain") or "buzzheavier.com"

    def probe(self) -> dict[str, Any]:
        try:
            resp = requests.get(DOWNLOAD_HOST, timeout=20, headers={"User-Agent": "onionvault/1.0"})
        except requests.RequestException as exc:
            return {"configured": True, "ok": False, "detail": str(exc)[:160]}
        # A managed challenge still means the host is up; it is the upload that matters.
        return {"configured": True, "ok": resp.status_code < 500, "detail": f"HTTP {resp.status_code}"}

    def max_upload_bytes(self) -> int:
        return self.settings.int("hoster3_max_mb") * 1024 * 1024

    def upload(self, path, *, title: str = "", progress=None) -> UploadResult:
        path = Path(path)
        size = path.stat().st_size
        name = os.path.basename(path)
        target = f"{self.api().rstrip('/')}/{name}"
        with open(path, "rb") as handle:
            try:
                resp = requests.put(
                    target,
                    data=handle,
                    timeout=self.timeout,
                    headers={
                        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(size),
                    },
                )
            except requests.RequestException as exc:
                raise HostError(self.host, str(exc)[:200]) from exc
        if resp.status_code >= 400:
            raise HostError(self.host, f"upload failed: HTTP {resp.status_code}", status=resp.status_code)
        payload = (resp.json() or {}).get("data") or {}
        remote_id = str(payload.get("id") or "")
        if not remote_id:
            raise HostError(self.host, f"unexpected answer: {resp.text[:200]}")
        if progress:
            progress(size, size)
        page = f"{DOWNLOAD_HOST}/{remote_id}"
        return UploadResult(
            host=self.host,
            remote_id=remote_id,
            url=page,
            embed="",
            page=page,
            thumb="",
            extra={"size": size, "name": payload.get("name") or name},
        )

    def download_url(self, remote_id: str, db=None) -> str:
        """The link that returns the bytes, once the host's challenge is passed."""
        if not remote_id:
            return ""
        return f"{DOWNLOAD_HOST}/{remote_id}/download"

    def source_url(self, media: dict[str, Any], host_row: dict[str, Any], db=None) -> str | None:
        remote_id = (host_row or {}).get("remote_id") or ""
        if not remote_id:
            return None
        return self.download_url(remote_id, db)

    def fetch(self, url: str, db, settings, *, chunk: int = 1 << 20):
        """Open ``url`` with the host's clearance cookies attached."""
        session = requests.Session()
        session.headers.update({"Referer": f"{DOWNLOAD_HOST}/", "Accept": "*/*"})
        try:
            earned = cf.ensure(db, settings, f"{DOWNLOAD_HOST}/")
            cf.apply(session, earned)
        except Exception as exc:
            raise HostError(self.host, f"clearance: {exc}"[:200]) from exc
        resp = session.get(url, stream=True, timeout=self.timeout)
        if resp.status_code >= 400:
            raise HostError(self.host, f"HTTP {resp.status_code}", status=resp.status_code)
        return resp
