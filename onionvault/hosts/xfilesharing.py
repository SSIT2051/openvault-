"""XFileSharing-style hosts: upload server + sess_id multipart, embed template."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .base import HostClient, HostError, UploadResult, as_int, with_scheme


class XFileSharingClient(HostClient):
    embed_template = ""
    domain_setting = ""

    def key(self) -> str:
        return self.settings.str(f"{self.host}_key")

    def login(self) -> str:
        return self.settings.str(f"{self.host}_user")

    def api(self) -> str:
        return self.settings.str(f"{self.host}_api").rstrip("/")

    def domain(self) -> str:
        return with_scheme(self.settings.str(self.domain_setting))

    def configured(self) -> bool:
        return bool(self.key())

    def _auth(self) -> dict[str, str]:
        params = {"key": self.key()}
        if self.login():
            params["login"] = self.login()
        return params

    def upload(
        self,
        path: str | Path,
        *,
        title: str = "",
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        if not self.configured():
            raise HostError(self.host, "api key not configured")
        data = self._get_json(f"{self.api()}/upload/server", **self._auth())
        result = data.get("result")
        sess_id = ""
        server = ""
        if isinstance(result, str):
            server = result
        elif isinstance(result, dict):
            server = result.get("upload_server") or result.get("url") or ""
        sess_id = data.get("sess_id") or (result.get("sess_id") if isinstance(result, dict) else "") or ""
        if not server.startswith("http"):
            raise HostError(self.host, f"no upload server: {str(data)[:200]}")

        form = {"utype": "prem", "sess_id": sess_id}
        payload = self._post_file(server, path, field_name="file", data=form, progress=progress)
        code = payload.get("file_code") or ""
        if not code and isinstance(payload.get("result"), dict):
            code = payload["result"].get("file_code") or ""
        if not code:
            raise HostError(self.host, f"upload rejected: {str(payload)[:200]}")
        domain = self.domain()
        return UploadResult(
            host=self.host,
            remote_id=code,
            url=self.embed_template.format(domain=domain, code=code),
            embed=self.embed_template.format(domain=domain, code=code),
            page=self.embed_template.format(domain=domain, code=code),
        )

    def delete(self, remote_id: str) -> bool:
        if not self.configured() or not remote_id:
            return False
        try:
            self._get_json(f"{self.api()}/file/delete", file_code=remote_id, **self._auth())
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
            code = str(item.get("file_code") or item.get("code") or "")
            if code:
                out.append(
                    {
                        "remote_id": code,
                        "name": item.get("name") or item.get("title") or "",
                        "size": as_int(item.get("size")),
                    }
                )
        return out

    def source_url(self, media: dict[str, Any], host_row: dict[str, Any]) -> str | None:
        direct = (host_row or {}).get("url") or ""
        # CDN links on these hosts are short lived, so only an explicit direct
        # URL that is not the embed page is usable for a restore.
        if direct and "/e/" not in direct and "/embed" not in direct:
            return direct
        return None

    def probe(self) -> dict[str, Any]:
        if not self.configured():
            return {"configured": False, "ok": False, "detail": "no api key"}
        try:
            files = self.list_files(limit=1)
        except HostError as exc:
            return {"configured": True, "ok": False, "detail": str(exc), "rate_limited": exc.rate_limited}
        return {"configured": True, "ok": True, "detail": "reachable", "sample": len(files)}
