"""GoFile: the keyless mirror that fills the third slot while no key is set.

Every other survivor of the Vidmoly/UpVid collapse wants an account key, so the
third slot would stay empty until someone pasted one. GoFile takes anonymous
uploads, which keeps the "three copies before the local file is deleted" rule
true today; the slot switches back to a keyed XFileSharing host the moment
``hoster3_key`` is filled in.

An anonymous GoFile file lives as long as it is being fetched, so a row points
at ``downloadPage`` and is treated as a seed source rather than a player.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import requests

from .base import HostClient, HostError, UploadResult

SERVERS_URL = "https://api.gofile.io/servers"
UPLOAD_URL = "https://{server}.gofile.io/contents/uploadfile"


class GofileClient(HostClient):
    host = "hoster3"
    label = "GoFile"
    slot = 4
    timeout = 1800

    def configured(self) -> bool:
        return True

    def probe(self) -> dict[str, Any]:
        try:
            resp = self.http.get(SERVERS_URL.format(), timeout=20)
        except requests.RequestException as exc:
            return {"configured": True, "ok": False, "detail": str(exc)[:160]}
        if resp.status_code >= 400:
            return {"configured": True, "ok": False, "detail": f"HTTP {resp.status_code}"}
        return {"configured": True, "ok": True, "detail": "reachable"}

    def max_upload_bytes(self) -> int:
        """Anonymous GoFile drops multi-gigabyte writes, so the slot bows out.

        The file still reaches Doodstream and Streamtape; marking the slot
        skipped (instead of failing it) keeps the row purgeable.
        """
        return self.settings.int("hoster3_max_mb") * 1024 * 1024

    def token(self) -> str:
        return self.settings.str("gofile_token")

    def server(self) -> str:
        resp = requests.get(SERVERS_URL, timeout=30)
        if resp.status_code >= 400:
            raise HostError(self.host, f"server list failed: HTTP {resp.status_code}", status=resp.status_code)
        servers = ((resp.json() or {}).get("data") or {}).get("servers") or []
        if not servers:
            raise HostError(self.host, "no GoFile server available")
        return str(servers[0].get("name") or "")

    def upload(self, path, *, title: str = "", progress=None) -> UploadResult:
        path = Path(path)
        size = path.stat().st_size
        server = self.server()
        data = {"token": self.token()} if self.token() else {}
        with open(path, "rb") as handle:
            resp = requests.post(
                UPLOAD_URL.format(server=server),
                data=data,
                files={"file": (os.path.basename(path), handle, "application/octet-stream")},
                timeout=self.timeout,
            )
        if resp.status_code >= 400:
            raise HostError(self.host, f"upload failed: HTTP {resp.status_code}", status=resp.status_code)
        payload = (resp.json() or {}).get("data") or {}
        if not payload.get("id") and not payload.get("downloadPage"):
            raise HostError(self.host, f"unexpected answer: {str(resp.text)[:200]}")
        page = str(payload.get("downloadPage") or "")
        remote_id = str(payload.get("id") or "")
        if progress:
            progress(size, size)
        return UploadResult(
            host=self.host,
            remote_id=remote_id,
            url=page,
            embed="",
            page=page,
            thumb="",
            extra={"size": size, "server": server, "parent": payload.get("parentFolder") or ""},
        )
