"""Doodstream (HD1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .base import HostClient, HostError, UploadResult, as_int


class DoodstreamClient(HostClient):
    host = "doodstream"
    label = "Doodstream"
    slot = 1

    def key(self) -> str:
        return self.settings.str("doodstream_key")

    def api(self) -> str:
        return self.settings.str("doodstream_api").rstrip("/")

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
        result = payload.get("result")
        if isinstance(result, str) and result:
            code = result
        elif isinstance(result, dict):
            code = result.get("filecode") or result.get("file_code") or ""
        else:
            code = payload.get("filecode") or payload.get("file_code") or ""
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
            url=f"{self.domain()}/e/{code}",
            embed=f"https://doodstream.com/e/{code}",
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
