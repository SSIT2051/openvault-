"""AnonMP4 (HD3): one anonymous multipart POST, no key to keep, 20 GB a file."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

import requests

from .base import HostClient, HostError, UploadResult, with_scheme

LIMIT_BYTES = 20 * 1024 ** 3


class AnonMp4Client(HostClient):
    host = "anonmp4"
    label = "AnonMP4"

    def api(self) -> str:
        return with_scheme(self.settings.str("anonmp4_api") or "https://anonmp4api.xyz")

    def domain(self) -> str:
        return with_scheme(self.settings.str("anonmp4_domain") or "anonmp4.to")

    def configured(self) -> bool:
        return self.settings.bool("anonmp4_enabled")

    def max_upload_bytes(self) -> int:
        return LIMIT_BYTES

    def upload(
        self,
        path: str | Path,
        *,
        title: str = "",
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        size = os.path.getsize(path)
        if not size:
            raise HostError(self.host, "empty file")
        if size > LIMIT_BYTES:
            raise HostError(self.host, f"{size} bytes is over the 20 GB limit")
        payload = self._post_file(f"{self.api()}/upload", path, field_name="file", progress=progress)
        if not payload.get("success"):
            raise HostError(self.host, f"upload rejected: {str(payload)[:160]}")
        video_id = str(payload.get("video_id") or "")
        if not video_id:
            raise HostError(self.host, f"no video_id in response: {str(payload)[:160]}")
        domain = self.domain()
        page = str(payload.get("url") or f"{domain}/v/{video_id}")
        return UploadResult(
            host=self.host,
            remote_id=video_id,
            url=page,
            page=page,
            embed=str(payload.get("embed") or f"{domain}/embed/{video_id}"),
            extra={"delete_token": str(payload.get("delete_token") or "")},
        )

    def copy_alive(self, remote_id: str) -> bool | None:
        if not remote_id:
            return None
        try:
            resp = self.http.get(f"{self.api()}/info/{remote_id}", timeout=self.timeout)
        except requests.RequestException:
            return None
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return True if data.get("success", True) else False

    def delete(self, remote_id: str) -> bool:
        return False

    def list_files(self, limit: int = 100) -> list[dict[str, Any]]:
        return []

    def probe(self) -> dict[str, Any]:
        if not self.configured():
            return {"configured": False, "ok": False, "detail": "off in settings"}
        # An id that cannot exist: a JSON "not found" proves the API answers.
        try:
            resp = self.http.get(f"{self.api()}/info/00000000", timeout=self.timeout)
        except requests.RequestException as exc:
            return {"configured": True, "ok": False, "detail": str(exc)[:120]}
        if resp.status_code in (200, 404):
            return {"configured": True, "ok": True, "detail": "reachable"}
        return {"configured": True, "ok": False, "detail": f"HTTP {resp.status_code}"}
