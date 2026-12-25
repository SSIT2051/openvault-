"""Universal downloader: adapter hints first, then yt-dlp, then direct HTTP."""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests

from . import page as html_page
from . import sites
from .config import Settings
from .db import Db
from .http import session
from .storage import human

ProgressFn = Callable[[dict[str, Any]], None]


class DownloadError(RuntimeError):
    pass


class DownloadCancelled(DownloadError):
    pass


@dataclass
class DownloadResult:
    path: Path
    size: int
    title: str = ""
    duration: float = 0.0
    thumb: str = ""
    method: str = ""
    referer: str = ""


def slugify(value: str, fallback: str = "video") -> str:
    text = re.sub(r"[^\w\s.-]", "", value or "", flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return (text[:120] or fallback)


class Downloader:
    def __init__(self, db: Db, settings: Settings, media_dir: str | Path):
        self.db = db
        self.settings = settings
        self.media_dir = Path(media_dir)

    # ---------------------------------------------------------------- helpers

    def _site(self, media: dict[str, Any]) -> dict[str, Any]:
        site_id = media.get("site_id")
        site = self.db.site(int(site_id)) if site_id else None
        return site or {"id": None, "url": media.get("page_url", ""), "adapter": "generic", "config": "{}"}

    def resolve(self, media: dict[str, Any]) -> dict[str, Any]:
        site = self._site(media)
        adapter = sites.get(site.get("adapter") or "generic")
        http = session(self.settings)
        ctx = sites.SiteContext(settings=self.settings, http=http, site=site)
        try:
            info = ctx.get(media["page_url"])
        except requests.RequestException as exc:
            raise DownloadError(f"cannot load page: {exc}") from exc
        data = adapter.resolve(ctx, media["page_url"], info)
        data.setdefault("candidates", [])
        if not data.get("title"):
            data["title"] = info.title or media.get("title") or ""
        if not data.get("thumb"):
            data["thumb"] = info.meta("og:image", "twitter:image", "poster")
        return data

    # -------------------------------------------------------------- download

    def download(
        self,
        media: dict[str, Any],
        *,
        progress: ProgressFn | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> DownloadResult:
        media_id = int(media["id"])
        base = self.media_dir / f"{media_id:06d}__{slugify(media.get('title') or '')}"
        max_bytes = self.settings.max_file_bytes()
        resolution: dict[str, Any] = {}
        errors: list[str] = []

        def report(payload: dict[str, Any]) -> None:
            if progress:
                progress(payload)

        def stop_check() -> None:
            if should_stop and should_stop():
                raise DownloadCancelled("stop requested")

        report({"status": "resolving", "filename": base.name})
        try:
            resolution = self.resolve(media)
        except DownloadError as exc:
            errors.append(str(exc))
            resolution = {"stream_url": "", "candidates": []}

        referer = resolution.get("referer") or media["page_url"]
        candidates = [url for url in [resolution.get("stream_url"), *resolution.get("candidates", [])] if url]
        ffmpeg = shutil.which("ffmpeg") is not None

        for url in candidates[:3]:
            stop_check()
            if url.endswith(".m3u8") and ffmpeg:
                try:
                    result = self._ytdlp(url, base, referer, report, stop_check, max_bytes)
                    return self._decorate(result, resolution, media)
                except DownloadError as exc:
                    errors.append(f"hls {url}: {exc}")
                    continue
            try:
                result = self._direct(url, base, referer, report, stop_check, max_bytes)
                return self._decorate(result, resolution, media)
            except DownloadError as exc:
                errors.append(f"direct {url}: {exc}")

        stop_check()
        try:
            result = self._ytdlp(media["page_url"], base, referer, report, stop_check, max_bytes)
            result.title = result.title or resolution.get("title") or media.get("title") or ""
            result.thumb = result.thumb or resolution.get("thumb", "")
            return result
        except DownloadError as exc:
            errors.append(f"yt-dlp: {exc}")

        raise DownloadError("; ".join(errors[-4:]) or "no downloadable stream found")

    @staticmethod
    def _decorate(
        result: DownloadResult, resolution: dict[str, Any], media: dict[str, Any]
    ) -> DownloadResult:
        """Fill page metadata that the downloader itself does not know."""
        result.title = result.title or resolution.get("title") or media.get("title") or ""
        result.thumb = result.thumb or resolution.get("thumb") or media.get("thumb_url") or ""
        result.duration = result.duration or float(resolution.get("duration") or 0)
        result.referer = result.referer or resolution.get("referer") or media.get("page_url") or ""
        return result

    # ------------------------------------------------------------------ yt-dlp

    def _ytdlp(
        self,
        url: str,
        base: Path,
        referer: str,
        report: ProgressFn,
        stop_check: Callable[[], None],
        max_bytes: int,
    ) -> DownloadResult:
        try:
            import yt_dlp
        except ImportError as exc:  # pragma: no cover - dependency is pinned
            raise DownloadError("yt-dlp not installed") from exc

        ffmpeg = shutil.which("ffmpeg") is not None

        def hook(data: dict[str, Any]) -> None:
            stop_check()
            if data.get("status") == "downloading":
                total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                if total and total > max_bytes:
                    raise DownloadCancelled(f"file exceeds max_file_gb ({human(total)})")
                report(
                    {
                        "status": "downloading",
                        "downloaded_bytes": data.get("downloaded_bytes") or 0,
                        "total_bytes": total,
                        "speed": data.get("speed") or 0,
                        "eta": data.get("eta") or 0,
                        "filename": data.get("filename") or base.name,
                        "method": "yt-dlp",
                    }
                )
            elif data.get("status") == "finished":
                report({"status": "postprocessing", "filename": data.get("filename") or base.name})

        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "noprogress": True,
            "outtmpl": {"default": f"{base}.%(ext)s"},
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": self.settings.int("http_timeout"),
            "max_filesize": max_bytes,
            "progress_hooks": [hook],
            "http_headers": {
                "User-Agent": self.settings.str("user_agent"),
                "Referer": referer,
            },
        }
        if ffmpeg:
            opts["format"] = "bv*+ba/b"
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = "b"
        proxy = self.settings.proxy_url()
        if proxy:
            opts["proxy"] = proxy

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except DownloadCancelled:
            raise
        except Exception as exc:  # yt-dlp raises a wide range of errors
            raise DownloadError(str(exc).splitlines()[0][:300]) from exc

        path = self._locate(base)
        if not path:
            raise DownloadError("yt-dlp produced no file")
        size = path.stat().st_size
        if max_bytes and size > max_bytes:
            path.unlink(missing_ok=True)
            raise DownloadCancelled(f"file exceeds max_file_gb ({human(size)})")
        return DownloadResult(
            path=path,
            size=size,
            title=(info or {}).get("title") or "",
            duration=float((info or {}).get("duration") or 0),
            thumb=(info or {}).get("thumbnail") or "",
            method="yt-dlp",
            referer=referer,
        )

    # ------------------------------------------------------------------ direct

    def _direct(
        self,
        url: str,
        base: Path,
        referer: str,
        report: ProgressFn,
        stop_check: Callable[[], None],
        max_bytes: int,
    ) -> DownloadResult:
        suffix = html_page.extension(url) or ".mp4"
        part = base.with_suffix(suffix + ".part")
        final = base.with_suffix(suffix)
        headers = {
            "User-Agent": self.settings.str("user_agent"),
            "Referer": referer,
            "Accept": "*/*",
        }
        proxy = self.settings.proxy_url()
        proxies = {"http": proxy, "https": proxy} if proxy else None
        try:
            with requests.get(
                url,
                headers=headers,
                stream=True,
                timeout=self.settings.int("http_timeout"),
                allow_redirects=True,
                proxies=proxies,
            ) as resp:
                if resp.status_code >= 400:
                    raise DownloadError(f"HTTP {resp.status_code}")
                total = int(resp.headers.get("content-length") or 0)
                if total and max_bytes and total > max_bytes:
                    raise DownloadCancelled(f"file exceeds max_file_gb ({human(total)})")
                received = 0
                started = time.monotonic()
                with open(part, "wb") as handle:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        stop_check()
                        if not chunk:
                            continue
                        received += len(chunk)
                        if max_bytes and received > max_bytes:
                            raise DownloadCancelled("file exceeds max_file_gb")
                        handle.write(chunk)
                        elapsed = max(0.001, time.monotonic() - started)
                        report(
                            {
                                "status": "downloading",
                                "downloaded_bytes": received,
                                "total_bytes": total,
                                "speed": int(received / elapsed),
                                "eta": int((total - received) / (received / elapsed)) if total else 0,
                                "filename": final.name,
                                "method": "direct",
                            }
                        )
                    handle.flush()
                    os.fsync(handle.fileno())
        except requests.RequestException as exc:
            part.unlink(missing_ok=True)
            raise DownloadError(str(exc)[:300]) from exc
        except DownloadCancelled:
            part.unlink(missing_ok=True)
            raise
        except OSError as exc:
            part.unlink(missing_ok=True)
            raise DownloadError(f"write failed: {exc}") from exc

        if received == 0:
            part.unlink(missing_ok=True)
            raise DownloadError("empty response")
        part.replace(final)
        return DownloadResult(
            path=final, size=received, method="direct", referer=referer
        )

    def _locate(self, base: Path) -> Path | None:
        best: Path | None = None
        for path in base.parent.glob(base.name + ".*"):
            if path.suffix == ".part":
                continue
            if best is None or path.stat().st_size > best.stat().st_size:
                best = path
        return best
