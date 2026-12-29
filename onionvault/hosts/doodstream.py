"""Doodstream (HD1)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .base import HostClient, HostError, UploadResult, as_int


class DoodstreamClient(HostClient):
    host = "doodstream"
    label = "Doodstream"
    slot = 1

    def key(self) -> str:
        return self.settings.str("doodstream_key")

    def api(self) -> str:
        return self.settings.str("doodstream_api").rstrip("/")

    def max_upload_bytes(self) -> int:
        """Dood answers "not a video file" for files past its gateway limit."""
        return self.settings.int("doodstream_max_mb") * 1024 * 1024

    def domain(self) -> str:
        return self.settings.str("doodstream_domain").rstrip("/")

    def configured(self) -> bool:
        return bool(self.key())

    def upload(
        self,
        path: str | Path,
        *,
        title: str = "",
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        if not self.configured():
            raise HostError(self.host, "api key not configured")
        server = self._get_json(f"{self.api()}/upload/server", key=self.key())
        upload_url = server.get("result") or ""
        if not isinstance(upload_url, str) or not upload_url.startswith("http"):
            raise HostError(self.host, f"no upload server: {server}")
        payload = self._post_file(
            upload_url,
            path,
            field_name="file",
            data={"api_key": self.key()},
            progress=progress,
        )
        code, embed = _parse_upload(payload)
        if not code:
            raise HostError(self.host, f"upload rejected: {str(payload)[:200]}")

        folder = self.settings.str("doodstream_folder_id")
        if folder:
            try:
                self._get_json(
                    f"{self.api()}/file/move", key=self.key(), file_code=code, fld_id=folder
                )
            except HostError:
                pass  # the file exists; a folder move failure is not fatal

        return UploadResult(
            host=self.host,
            remote_id=code,
            url=embed or f"{self.domain()}/e/{code}",
            embed=embed or f"https://doodstream.com/e/{code}",
            page=f"{self.domain()}/d/{code}",
        )

    def delete(self, remote_id: str) -> bool:
        if not self.configured() or not remote_id:
            return False
        try:
            self._get_json(f"{self.api()}/file/delete", key=self.key(), file_code=remote_id)
        except HostError:
            return False
        return True

    def list_files(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.configured():
            return []
        data = self._get_json(f"{self.api()}/file/list", key=self.key(), page=1, per_page=limit)
        result = data.get("result") or {}
        files = result.get("files") if isinstance(result, dict) else None
        if files is None and isinstance(result, list):
            files = result
        out = []
        for item in files or []:
            if not isinstance(item, dict):
                continue
            code = item.get("file_code") or item.get("filecode") or ""
            if code:
                out.append(
                    {
                        "remote_id": code,
                        "name": item.get("title") or item.get("name") or "",
                        "size": as_int(item.get("size")),
                    }
                )
        return out

    def probe(self) -> dict[str, Any]:
        if not self.configured():
            return {"configured": False, "ok": False, "detail": "no api key"}
        try:
            files = self.list_files(limit=1)
        except HostError as exc:
            return {"configured": True, "ok": False, "detail": str(exc), "rate_limited": exc.rate_limited}
        return {"configured": True, "ok": True, "detail": "reachable", "sample": len(files)}


def _parse_upload(payload: dict[str, Any]) -> tuple[str, str]:
    """Dood answers either a dict or a one-item list, and may hand back a play domain."""
    result = payload.get("result")
    items = result if isinstance(result, list) else [result]
    candidates = [item for item in items if isinstance(item, dict)]
    if isinstance(result, str) and result:
        return result, ""
    for item in candidates:
        code = item.get("filecode") or item.get("file_code") or ""
        if code:
            return code, str(item.get("protected_embed") or item.get("embed") or "")
    fallback = payload.get("filecode") or payload.get("file_code") or ""
    return str(fallback or ""), ""
