"""Shared hoster client behaviour: results, errors, HTTP helpers, progress."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from ..config import Settings


class HostError(RuntimeError):
    def __init__(self, host: str, message: str, *, status: int = 0, rate_limited: bool = False):
        super().__init__(f"{host}: {message}")
        self.host = host
        self.status = status
        self.rate_limited = rate_limited


@dataclass
class UploadResult:
    host: str
    remote_id: str
    url: str = ""
    embed: str = ""
    page: str = ""
    thumb: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class ProgressReader:
    """File wrapper that reports multipart upload progress."""

    def __init__(self, path: str | Path, total: int, callback: Callable[[int, int], None] | None):
        self._handle = open(path, "rb")
        self._total = total
        self._sent = 0
        self._callback = callback

    def read(self, size: int = -1) -> bytes:
        chunk = self._handle.read(size)
        self._sent += len(chunk)
        if self._callback:
            self._callback(self._sent, self._total)
        return chunk

    def __len__(self) -> int:
        return self._total

    def close(self) -> None:
        self._handle.close()

    def __enter__(self) -> ProgressReader:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class HostClient:
    host = ""
    label = ""
    slot = 0

    def __init__(self, settings: Settings, http: requests.Session | None = None):
        self.settings = settings
        self.http = http or requests.Session()
        self.http.headers.setdefault("User-Agent", settings.str("user_agent"))
        self.timeout = settings.int("http_timeout")

    # ------------------------------------------------------------- interface

    def configured(self) -> bool:
        return False

    def max_upload_bytes(self) -> int:
        """Largest file this hoster accepts from us, 0 when there is no limit."""
        return 0

    def verify(self, result: UploadResult, *, timeout: int = 30) -> bool | None:
        """Re-read the upload before the local copy is dropped.

        True means the file answers; False means the hoster says it is not
        there; None means the check could not decide (network, proxy, timeout)
        and the upload must not be punished for it.
        """
        target = result.url or result.page or result.embed
        if not target:
            return False
        return self._link_alive(target, timeout=timeout)

    def _link_alive(self, url: str, *, timeout: int = 30) -> bool | None:
        """True when the file answers, False when the hoster says it is gone."""
        try:
            probe = self.http.head(url, timeout=timeout, allow_redirects=True)
            if probe.status_code in (200, 206):
                return True
            if probe.status_code in (404, 410):
                return False
            probe = self.http.get(
                url, timeout=timeout, allow_redirects=True, stream=True,
                headers={"Range": "bytes=0-1023"},
            )
            try:
                if probe.status_code in (404, 410):
                    return False
                if probe.status_code in (200, 206):
                    return bool(probe.headers.get("content-length") or probe.raw.read(1))
                return None
            finally:
                probe.close()
        except requests.RequestException:
            return None

    def confirm(self, result: UploadResult, *, attempts: int = 3) -> bool | None:
        """Is the copy really there? Ask again, then ask the account listing.

        One probe that timed out used to be recorded as "inconclusive", which
        left a mirror in the catalogue that nobody had seen answer. The page is
        probed a few times with a growing pause, and when the link still will
        not say, the hoster's own listing is the second witness.
        """
        for attempt in range(max(1, attempts)):
            verdict = self.verify(result)
            if verdict is not None:
                return verdict
            if attempt + 1 < attempts:
                time.sleep(2 ** attempt)
        return self.copy_alive(result.remote_id)

    def copy_alive(self, remote_id: str) -> bool | None:
        """Is a published copy still there? None when the check cannot tell."""
        return None

    def upload(
        self,
        path: str | Path,
        *,
        title: str = "",
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        raise NotImplementedError

    def delete(self, remote_id: str) -> bool:
        raise NotImplementedError

    def list_files(self, limit: int = 100) -> list[dict[str, Any]]:
        raise NotImplementedError

    def source_url(self, media: dict[str, Any], host_row: dict[str, Any]) -> str | None:
        """Resolvable direct URL for restoring this file from the host, if any."""
        return None

    def probe(self) -> dict[str, Any]:
        """Cheap credential check used by the host audit."""
        raise NotImplementedError

    # --------------------------------------------------------------- helpers

    def _get_json(self, url: str, *, params: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        # A query parameter can be called "url" (Doodstream's remote upload),
        # which a bare **kwargs signature would collide with.
        query = dict(params or {})
        query.update(kw)
        try:
            resp = self.http.get(url, params=query, timeout=self.timeout)
        except requests.RequestException as exc:
            raise HostError(self.host, str(exc)[:200]) from exc
        if resp.status_code == 429:
            raise HostError(self.host, "rate limited", status=429, rate_limited=True)
        if resp.status_code >= 400:
            raise HostError(self.host, f"HTTP {resp.status_code}", status=resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise HostError(self.host, "non-JSON response") from exc
        return data if isinstance(data, dict) else {"result": data}

    def _post_file(
        self,
        url: str,
        path: str | Path,
        field_name: str = "file",
        data: dict[str, Any] | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        size = os.path.getsize(path)
        filename = Path(path).name
        with ProgressReader(path, size, progress) as reader:
            files = {field_name: (filename, reader, "video/mp4")}
            try:
                floor = max(self.timeout, 120, self.settings.int("upload_timeout_seconds"))
                resp = self.http.post(url, data=data or {}, files=files, timeout=floor)
            except requests.RequestException as exc:
                raise HostError(self.host, str(exc)[:200]) from exc
        if resp.status_code == 429:
            raise HostError(self.host, "rate limited", status=429, rate_limited=True)
        if resp.status_code >= 400:
            raise HostError(self.host, f"upload HTTP {resp.status_code}", status=resp.status_code)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise HostError(self.host, f"upload returned non-JSON: {resp.text[:120]}") from exc
        if isinstance(payload, list) and payload:
            payload = payload[0]
        return payload if isinstance(payload, dict) else {"result": payload}


def with_scheme(domain: str) -> str:
    """Settings hold bare hosts (`streamtape.com`); links need a scheme."""
    domain = (domain or "").strip().rstrip("/")
    if not domain:
        return ""
    if not domain.startswith(("http://", "https://")):
        domain = "https://" + domain
    return domain


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default
