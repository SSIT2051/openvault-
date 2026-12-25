"""Streamtape (HD2): multipart upload, ticket based direct links."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from .base import HostClient, HostError, UploadResult, as_int


class StreamtapeClient(HostClient):
    host = "streamtape"
    label = "Streamtape"
    slot = 2

    def login(self) -> str:
        return self.settings.str("streamtape_login")

    def key(self) -> str:
        return self.settings.str("streamtape_key")

    def api(self) -> str:
        return self.settings.str("streamtape_api").rstrip("/")

    def configured(self) -> bool:
        return bool(self.login() and self.key())

    def _auth(self) -> dict[str, str]:
        return {"login": self.login(), "key": self.key()}

    def upload(
        self,
        path: str | Path,
        *,
        title: str = "",
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        if not self.configured():
            raise HostError(self.host, "login/key not configured")
        data = self._get_json(f"{self.api()}/file/ul", **self._auth())
        result = data.get("result")
        url = ""
        if isinstance(result, str):
            url = result
        elif isinstance(result, dict):
            url = result.get("url") or ""
        if not url.startswith("http"):
            raise HostError(self.host, f"no upload url: {str(data)[:200]}")
        payload = self._post_file(url, path, field_name="file", progress=progress)
        result = payload.get("result")
        remote_id = ""
        if isinstance(result, dict):
            remote_id = str(result.get("id") or result.get("linkid") or "")
        elif isinstance(result, str):
            remote_id = result
        if not remote_id:
            raise HostError(self.host, f"upload rejected: {str(payload)[:200]}")
        domain = self.settings.str("streamtape_domain").rstrip("/")
        return UploadResult(
            host=self.host,
            remote_id=remote_id,
            url=f"{domain}/v/{remote_id}",
            embed=f"{domain}/e/{remote_id}",
            page=f"{domain}/v/{remote_id}",
            extra={"login": self.login()},
        )

    def delete(self, remote_id: str) -> bool:
        if not self.configured() or not remote_id:
            return False
        try:
            self._get_json(f"{self.api()}/file/delete", file=remote_id, **self._auth())
        except HostError:
            return False
        return True

    def list_files(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.configured():
            return []
        data = self._get_json(f"{self.api()}/file/list", page=1, per_page=limit, **self._auth())
        result = data.get("result") or {}
        files = result.get("files") if isinstance(result, dict) else result
        out = []
        for item in files or []:
            if not isinstance(item, dict):
                continue
            remote_id = str(item.get("linkid") or item.get("id") or "")
            if remote_id:
                out.append(
                    {
                        "remote_id": remote_id,
                        "name": item.get("name") or "",
                        "size": as_int(item.get("size")),
                    }
                )
        return out

    def source_url(self, media: dict[str, Any], host_row: dict[str, Any]) -> str | None:
        """Resolve a direct download URL through the ticket API."""
        remote_id = (host_row or {}).get("remote_id") or media.get("streamtape_id") or ""
        if not remote_id or not self.configured():
            return None
        try:
            ticket = self._get_json(f"{self.api()}/file/dlticket", file=remote_id, **self._auth())
            result = ticket.get("result") or {}
            token = result.get("ticket") if isinstance(result, dict) else ""
            wait = as_int(result.get("wait_time")) if isinstance(result, dict) else 0
            if not token:
                return None
            time.sleep(min(5, wait))
            link = self._get_json(f"{self.api()}/file/dl", file=remote_id, ticket=token)
        except HostError:
            return None
        payload = link.get("result") or {}
        return payload.get("url") if isinstance(payload, dict) else None

    def probe(self) -> dict[str, Any]:
        if not self.configured():
            return {"configured": False, "ok": False, "detail": "no login/key"}
        try:
            files = self.list_files(limit=1)
        except HostError as exc:
            return {"configured": True, "ok": False, "detail": str(exc), "rate_limited": exc.rate_limited}
        return {"configured": True, "ok": True, "detail": "reachable", "sample": len(files)}
