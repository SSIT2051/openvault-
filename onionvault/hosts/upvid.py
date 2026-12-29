"""UpVid (HD4): S3-style multipart upload over upvid.io's JSON API.

The key is a Bearer token (`upk_…`). An upload is three calls: start, PUT each
part to its presigned URL keeping the ETag, complete. The file is then processed
server-side, and only a "live" file is worth publishing. UpVid answers the
player with a plain CDN mp4 whose page cannot be framed, so the media URL is
what the site plays — there is no hoster page in the way.
"""

from __future__ import annotations

import mimetypes
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from .base import HostClient, HostError, UploadResult, as_int, with_scheme


class UpVidClient(HostClient):
    host = "upvid"
    label = "UpVid"

    def api(self) -> str:
        return with_scheme(self.settings.str("upvid_api") or "https://upvid.io/api").rstrip("/")

    def domain(self) -> str:
        return with_scheme(self.settings.str("upvid_domain") or "upvid.io")

    def key(self) -> str:
        return self.settings.str("upvid_key")

    def configured(self) -> bool:
        return bool(self.key())

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key()}"}

    def _json(
        self, method: str, path: str, *, payload: dict[str, Any] | None = None, timeout: int | None = None
    ) -> dict[str, Any]:
        url = f"{self.api()}{path}"
        try:
            resp = self.http.request(
                method, url, json=payload, headers=self._headers(), timeout=timeout or self.timeout
            )
        except requests.RequestException as exc:
            raise HostError(self.host, str(exc)[:200]) from exc
        if resp.status_code == 429:
            raise HostError(self.host, "rate limited", status=429, rate_limited=True)
        if resp.status_code == 401:
            raise HostError(self.host, "api key rejected", status=401)
        if resp.status_code >= 400:
            raise HostError(self.host, f"HTTP {resp.status_code}: {resp.text[:160]}", status=resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise HostError(self.host, f"non-JSON response: {resp.text[:120]}") from exc
        if not isinstance(data, dict):
            raise HostError(self.host, "unexpected response shape")
        return data

    def _part_etags(
        self,
        path: str | Path,
        parts: list[dict[str, Any]],
        part_size: int,
        progress: Callable[[int, int], None] | None,
    ) -> list[dict[str, Any]]:
        total = os.path.getsize(path)
        sent = 0
        etags: list[dict[str, Any]] = []
        floor = max(self.timeout, 120, self.settings.int("upload_timeout_seconds"))
        with open(path, "rb") as handle:
            for part in sorted(parts, key=lambda item: int(item.get("partNumber") or 0)):
                number = int(part.get("partNumber") or 0)
                if number < 1 or not part.get("url"):
                    raise HostError(self.host, f"bad part {part}")
                handle.seek((number - 1) * part_size)
                chunk = handle.read(part_size)
                resp = self._put_part(number, part["url"], chunk, floor)
                if resp.status_code >= 400:
                    raise HostError(self.host, f"part {number} HTTP {resp.status_code}", status=resp.status_code)
                etag = resp.headers.get("ETag") or resp.headers.get("etag") or ""
                if not etag:
                    raise HostError(self.host, f"part {number} returned no ETag")
                sent += len(chunk)
                if progress:
                    progress(sent, total)
                etags.append({"partNumber": number, "etag": etag})
        return etags

    def _put_part(self, number: int, url: str, chunk: bytes, timeout: int):
        """Send one part, retrying a dropped connection before giving up.

        A 2.5 GiB upload is a thousand parts, so one reset part used to throw the
        whole transfer away and send the row back to the download queue. A part
        that fails three times still raises, and the pipeline defers the job.
        """
        last: Exception | None = None
        for attempt in range(3):
            try:
                return self.http.put(url, data=chunk, timeout=timeout)
            except requests.RequestException as exc:
                last = exc
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        raise HostError(self.host, f"part {number}: {str(last)[:160]}") from last

    def _await_live(self, public_id: str) -> None:
        deadline = time.time() + max(60, self.settings.int("upvid_process_minutes") * 60)
        pause = max(2, self.settings.int("upvid_poll_seconds"))
        while time.time() < deadline:
            state = self._json("GET", f"/files/{public_id}/status")
            status = str(state.get("status") or "")
            if status == "live":
                return
            if status == "rejected":
                raise HostError(self.host, f"rejected: {state.get('reason') or 'no reason given'}")
            time.sleep(pause)
        raise HostError(self.host, "still processing, giving up for now")

    def upload(
        self,
        path: str | Path,
        *,
        title: str = "",
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        if not self.configured():
            raise HostError(self.host, "api key not configured")
        size = os.path.getsize(path)
        if not size:
            raise HostError(self.host, "empty file")
        started = self._json(
            "POST",
            "/uploads",
            payload={
                "name": Path(path).name,
                "size": size,
                "mime": mimetypes.guess_type(str(path))[0] or "video/mp4",
            },
        )
        upload_id = str(started.get("uploadId") or "")
        public_id = str(started.get("publicId") or "")
        part_size = as_int(started.get("partSize"))
        parts = started.get("parts") or []
        if not upload_id or not public_id or not part_size or not parts:
            raise HostError(self.host, f"bad upload ticket: {str(started)[:200]}")
        etags = self._part_etags(path, parts, part_size, progress)
        self._json("POST", f"/uploads/{upload_id}/complete", payload={"parts": etags})
        self._await_live(public_id)
        meta = self._json("GET", f"/files/{public_id}")
        media = str(meta.get("url") or "")
        page = str(meta.get("pageUrl") or f"{self.domain()}/f/{public_id}")
        return UploadResult(
            host=self.host,
            remote_id=public_id,
            url=media or page,
            page=page,
            # embedUrl is null on a live file; the CDN mp4 is the playable thing.
            embed=str(meta.get("embedUrl") or media or page),
            thumb=str(meta.get("thumbnailUrl") or ""),
        )

    def copy_alive(self, remote_id: str) -> bool | None:
        if not remote_id:
            return None
        try:
            resp = self.http.get(
                f"{self.api()}/files/{remote_id}/status", headers=self._headers(), timeout=self.timeout
            )
        except requests.RequestException:
            return None
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            return None
        try:
            status = str(resp.json().get("status") or "")
        except ValueError:
            return None
        if status == "live":
            return True
        if status == "rejected":
            return False
        return None

    def delete(self, remote_id: str) -> bool:
        if not self.configured() or not remote_id:
            return False
        try:
            self._json("DELETE", f"/files/{remote_id}")
        except HostError:
            return False
        return True

    def list_files(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.configured():
            return []
        data = self._json("GET", f"/me/files?page=1&pageSize={max(1, min(200, int(limit)))}")
        out = []
        for item in data.get("files") or []:
            if not isinstance(item, dict):
                continue
            public_id = str(item.get("publicId") or "")
            if public_id:
                out.append(
                    {
                        "remote_id": public_id,
                        "name": str(item.get("name") or ""),
                        "size": as_int(item.get("sizeBytes")),
                        "status": str(item.get("status") or ""),
                    }
                )
        return out

    def source_url(self, media: dict[str, Any], host_row: dict[str, Any]) -> str | None:
        url = str((host_row or {}).get("url") or "")
        if url.startswith("http") and "/f/" not in url:
            return url
        return None

    def probe(self) -> dict[str, Any]:
        if not self.configured():
            return {"configured": False, "ok": False, "detail": "no api key"}
        try:
            files = self.list_files(limit=1)
        except HostError as exc:
            return {"configured": True, "ok": False, "detail": str(exc), "rate_limited": exc.rate_limited}
        return {"configured": True, "ok": True, "detail": "reachable", "sample": len(files)}
