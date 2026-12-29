"""Streamtape (HD2): multipart upload, ticket based direct links."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from .base import HostClient, HostError, UploadResult, as_int, with_scheme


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

    def domain(self) -> str:
        return with_scheme(self.settings.str("streamtape_domain"))

    def configured(self) -> bool:
        # The API accepts the key on its own (file/ul, file/dlticket); `login`
        # is only needed by a few account endpoints, so it is optional.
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
        domain = self.domain()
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

    def download_url(self, remote_id: str) -> str | None:
        """Direct link from the watch page.

        The API ticket endpoint answers "Too high server load" for most API
        accounts, but the page still assembles `get_video?...&token=` in JS.
        """
        if not remote_id:
            return None
        url = f"{self.domain()}/v/{remote_id}"
        try:
            resp = self.http.get(url, timeout=self.timeout)
        except Exception:
            return None
        if resp.status_code >= 400:
            return None
        match = re.search(
            r"robotlink'\)\.innerHTML\s*=\s*'([^']+)'\s*\+\s*\('([^']+)'\)\.substring\(1\)\.substring\(2\)",
            resp.text,
        )
        if not match:
            return None
        path = match.group(1) + match.group(2)[1:][2:]
        if path.startswith("//"):
            return "https:" + path
        if path.startswith("/"):
            return self.domain() + path
        return path or None

    def source_url(self, media: dict[str, Any], host_row: dict[str, Any]) -> str | None:
        """Resolve a direct download URL: API ticket, then the page scrape."""
        remote_id = (host_row or {}).get("remote_id") or media.get("streamtape_id") or ""
        if not remote_id or not self.configured():
            return None
        direct = self.download_url(remote_id)
        if direct:
            return direct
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
        url = payload.get("url") if isinstance(payload, dict) else None
        # The ticket endpoint also answers with a bare /get_video link, and that
        # one is refused with a JSON 500: only a token-signed link is playable.
        if not url:
            return None
        if "/get_video" in str(url) and "token=" not in str(url):
            return None
        return str(url)

    def copy_alive(self, remote_id: str) -> bool | None:
        if not remote_id or not self.configured():
            return None
        try:
            page = self.http.get(f"{self.domain()}/v/{remote_id}", timeout=self.timeout)
        except requests.RequestException:
            return None
        if page.status_code in (404, 410):
            return False
        if page.status_code >= 400:
            return None
        link = self.download_url(remote_id)
        return self._link_alive(link) if link else None

    def probe(self) -> dict[str, Any]:
        if not self.configured():
            return {"configured": False, "ok": False, "detail": "no api key"}
        # file/ul hands out a real upload slot and is the only call that proves
        # both the key and the upload path; file/list returns null for accounts
        # with no files listed.
        try:
            data = self._get_json(f"{self.api()}/file/ul", **self._auth())
        except HostError as exc:
            return {"configured": True, "ok": False, "detail": str(exc), "rate_limited": exc.rate_limited}
        result = data.get("result")
        ok = bool(result)
        detail = "reachable" if ok else f"auth rejected: {str(data)[:160]}"
        return {"configured": True, "ok": ok, "detail": detail, "sample": len(self.list_files(limit=1))}
