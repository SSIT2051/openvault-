"""Universal downloader: adapter hints first, then yt-dlp, then direct HTTP."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import requests

from . import http as http_mod
from . import page as html_page
from . import sites
from . import tools
from .config import Settings
from .db import Db, utcnow
from . import clearance
from . import browser as browser_mod
from . import resolve as stream_resolve
from . import sniffer
from .http import session
from .storage import human

ProgressFn = Callable[[dict[str, Any]], None]


def _fresh(stamp: str, seconds: int) -> bool:
    if not stamp:
        return False
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() < seconds


class DownloadError(RuntimeError):
    pass


def probe_video(path: Path) -> dict[str, Any]:
    """What the file really is, according to ffprobe.

    Empty when ffprobe is not installed: the pipeline then trusts the download
    rather than blocking every job on a missing tool.
    """
    exe = tools.which("ffprobe")
    if not exe:
        return {}
    try:
        proc = subprocess.run(
            [exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {"ok": False, "format": "", "duration": 0.0, "height": 0}
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return {}
    streams = data.get("streams") or []
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    fmt = data.get("format") or {}
    return {
        "ok": video is not None,
        "format": fmt.get("format_name") or "",
        "duration": float(fmt.get("duration") or 0),
        "height": int(video.get("height") or 0) if video else 0,
    }


# A master playlist carries every rendition, so yt-dlp can pick the best one.
# The page's own `stream_url` is often the cheapest thing its player offered
# (pornhub hands out 180p), so a master is always tried before it.
# "288376947_240p", "master", "index-f1-v1-a1": a rendition name, not a title.
PLAYLIST_NAME = re.compile(r"^[\w.-]*_\d{3,4}p\b|^(master|index[\w-]*|playlist|manifest|video)$", re.IGNORECASE)

MASTER_HINT = re.compile(r"(master|_TPL_|index\.m3u8|playlist\.m3u8|manifest)", re.IGNORECASE)


def hls_playlist_duration(url: str, http: requests.Session, headers: dict[str, str],
                          depth: int = 0) -> float:
    """Seconds of video an HLS playlist promises, or 0 when it is not HLS.

    A generic extractor reports no duration for a bare `.m3u8`, which used to
    leave the completeness check with nothing to compare against: a CDN that
    hung up after nine seconds still looked like a finished download.
    """
    if depth > 1 or ".m3u8" not in url:
        return 0.0
    try:
        response = http.get(url, headers=headers, timeout=15)
    except requests.RequestException:
        return 0.0
    body = response.text if response.status_code == 200 else ""
    if "#EXTM3U" not in body[:200]:
        return 0.0
    total = sum(float(value) for value in re.findall(r"#EXTINF:\s*([0-9.]+)", body))
    if total:
        return total
    lines = body.splitlines()
    best, best_bandwidth = "", -1
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        match = re.search(r"BANDWIDTH=(\d+)", line)
        bandwidth = int(match.group(1)) if match else 0
        target = next((row.strip() for row in lines[index + 1:] if row.strip() and not row.startswith("#")), "")
        if target and bandwidth > best_bandwidth:
            best, best_bandwidth = target, bandwidth
    return hls_playlist_duration(urljoin(url, best), http, headers, depth + 1) if best else 0.0


def rank_candidates(urls: list[str]) -> list[str]:
    """Master playlists first, everything else in the order the page gave it."""
    unique = list(dict.fromkeys(url for url in urls if url))
    return sorted(unique, key=lambda url: 0 if MASTER_HINT.search(url) else 1)


class DownloadCancelled(DownloadError):
    pass


class LoginRequired(DownloadError):
    """The site will not serve a stream to a visitor without an account."""


class OffsiteOnly(DownloadError):
    """The page points at a file host instead of playing the video itself."""

    def __init__(self, links: list[dict[str, Any]]):
        kinds = sorted({str(link.get("kind") or "?") for link in links})
        super().__init__("offsite host only: " + ", ".join(kinds))
        self.links = links


# Below this share of the expected length a file is a preview, not a short cut.
PREVIEW_FLOOR = 0.5


@dataclass
class DownloadResult:
    path: Path
    size: int
    title: str = ""
    duration: float = 0.0
    thumb: str = ""
    method: str = ""
    referer: str = ""
    width: int = 0
    height: int = 0
    vcodec: str = ""
    acodec: str = ""
    tags: str = ""
    source_duration: float = 0.0


def slugify(value: str, fallback: str = "video") -> str:
    text = re.sub(r"[^\w\s.-]", "", value or "", flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return (text[:120] or fallback)


STREAM_TITLES = frozenset({"master", "index", "playlist", "video", "untitled", "hls", "stream"})


def clean_title(title: str, stream_url: str = "") -> str:
    """Drop a title that only repeats the stream's file name.

    yt-dlp's generic extractor names a bare HLS stream after its URL ("master"),
    which would replace the page's real title in the catalogue.
    """
    text = (title or "").strip()
    stem = Path(stream_url.split("?")[0]).stem.lower()
    if text and Path(text).stem.lower() in STREAM_TITLES | {stem}:
        return ""
    return text


def _looks_like_a_page(path: Path) -> bool:
    """A CDN that answers with HTML has rotated, expired or blocked the link."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(512).lstrip()
    except OSError:
        return False
    return head[:1] == b"<" or head[:5].lower() in (b"<?xml", b"<!doc")


class StallWatch:
    """A transfer that stops moving is a dead transfer, not a slow one.

    The HLS hosts hand out a manifest, send a few fragments and then hold the
    socket open forever; without this the job occupies a worker for hours.
    """

    def __init__(self, seconds: int, clock: Callable[[], float] = time.monotonic):
        self.seconds = max(30, int(seconds or 0))
        self.clock = clock
        self._last = -1
        self._moved_at = 0.0

    def check(self, downloaded: int) -> None:
        now = self.clock()
        if downloaded != self._last:
            self._last, self._moved_at = downloaded, now
            return
        if self._moved_at and now - self._moved_at > self.seconds:
            raise DownloadError(f"stalled at {human(downloaded)} for {self.seconds}s")



def _fetch_for_resolver(http, url: str, referer: str, settings) -> tuple[int, str, str]:
    """One hop of the resolver walk, without following redirects by hand."""
    headers = {"Referer": referer} if referer else {}
    response = http.get(
        url, timeout=settings.int("http_timeout"), headers=headers, allow_redirects=False
    )
    body = response.text if hasattr(response, "text") else ""
    return response.status_code, body, response.headers.get("location") or ""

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

    @staticmethod
    def _wants_browser(site: dict[str, Any]) -> bool:
        try:
            return bool(json.loads(site.get("config") or "{}").get("browser"))
        except (json.JSONDecodeError, AttributeError):
            return False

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
        if self._wants_browser(site) and browser_mod._challenged(info.html or ""):
            # The crawl already passes this site's check in the console browser,
            # so the download asks the same browser for the page it cannot fetch.
            rendered = browser_mod.render_dom(media["page_url"])
            if rendered:
                info.html = rendered
        if self.settings.bool("resolver_enabled"):
            # The adapter names what it can see; this walks the player chain for
            # pages no extractor understands. Each candidate keeps the referer
            # its player demands, because a bare request answers "embed
            # restricted".
            try:
                found = stream_resolve.resolve_streams(
                    info.url or media["page_url"],
                    info.html,
                    fetch=lambda url, ref: _fetch_for_resolver(http, url, ref, self.settings),
                    depth=self.settings.int("resolver_depth"),
                    limit=6,
                )
            except Exception as exc:  # a resolver miss must not lose the adapter's work
                found = []
                data["resolver_error"] = str(exc)[:200]
            data["candidates"] = [*found, *data["candidates"]]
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
        mirrors: list[str] | None = None,
        max_bytes: int | None = None,
    ) -> DownloadResult:
        result = self._download(
            media, progress=progress, should_stop=should_stop, mirrors=mirrors, max_bytes=max_bytes
        )
        return self._normalize(result)

    def _normalize(self, result: DownloadResult) -> DownloadResult:
        """Put the file in an MP4 box when its container is the problem.

        Doodstream answers "not a video file" to a bare transport stream, and a
        browser cannot play Matroska either, so a cheap stream copy pays for
        itself twice. The streams themselves are never re-encoded here.
        """
        path = Path(result.path)
        if path.suffix.lower() not in {".ts", ".mkv", ".flv", ".avi", ".wmv", ".mpg", ".mpeg"}:
            return result
        ffmpeg = tools.which("ffmpeg")
        if not ffmpeg:
            return result
        target = path.with_suffix(".mp4")
        try:
            proc = subprocess.run(
                [ffmpeg, "-v", "error", "-y", "-i", str(path), "-c", "copy",
                 "-movflags", "+faststart", "-f", "mp4", str(target)],
                capture_output=True,
                timeout=1800,
            )
        except (OSError, subprocess.SubprocessError):
            target.unlink(missing_ok=True)
            return result
        if proc.returncode != 0 or not target.exists() or target.stat().st_size == 0:
            target.unlink(missing_ok=True)
            return result
        path.unlink(missing_ok=True)
        result.path = target
        result.size = target.stat().st_size
        result.method = f"{result.method}+mp4"
        return result

    def _download(
        self,
        media: dict[str, Any],
        *,
        progress: ProgressFn | None = None,
        should_stop: Callable[[], bool] | None = None,
        mirrors: list[str] | None = None,
        max_bytes: int | None = None,
    ) -> DownloadResult:
        media_id = int(media["id"])
        base = self.media_dir / f"{media_id:06d}__{slugify(media.get('title') or '')}"
        max_bytes = max_bytes or self.settings.max_file_bytes()
        resolution: dict[str, Any] = {}
        errors: list[str] = []

        def report(payload: dict[str, Any]) -> None:
            if progress:
                progress(payload)

        def stop_check() -> None:
            if should_stop and should_stop():
                raise DownloadCancelled("stop requested")

        mirrors = [url for url in (mirrors or []) if url]
        report({"status": "resolving", "filename": base.name})
        if mirrors:
            # A repair only needs the bytes: the hoster link is already final.
            try:
                return self._from_mirror(media, mirrors, base, report, stop_check, max_bytes)
            except DownloadError as exc:
                errors.append(f"mirror: {exc}")
        try:
            resolution = self.resolve(media)
        except DownloadError as exc:
            errors.append(str(exc))
            resolution = {"stream_url": "", "candidates": []}

        # A login-gated page often still plays its stream to a visitor; only the
        # download link needs the account, which is exactly what xhamster does.
        # So the browser gets one chance before the row is parked as "account".
        needed_account = bool(resolution.get("login_required")) and not self.settings.str(
            "ytdlp_cookies"
        ).strip()
        if needed_account:
            sniffed = self._sniff(media, report, stop_check, ignore_cache=True)
            if sniffed.get("urls"):
                resolution["stream_url"] = ""
                resolution["candidates"] = sniffed["urls"]
                needed_account = False
            else:
                raise LoginRequired(
                    "account needed: the site hides its stream from anonymous visitors"
                    + (", and the player is behind a browser check" if sniffed.get("challenge") else "")
                )

        referer = resolution.get("referer") or media["page_url"]
        extra = dict(resolution.get("headers") or {})
        # Candidates may carry the referer their player insists on; a bare
        # request to a player host answers "embed restricted".
        candidates = stream_resolve.candidates_from(
            [resolution.get("stream_url"), *resolution.get("candidates", [])]
        )
        for item in candidates:
            item["referer"] = item["referer"] or referer
        candidates.sort(key=lambda item: 0 if MASTER_HINT.search(item["url"]) else 1)
        ffmpeg = bool(tools.which("ffmpeg"))

        # A master manifest lists every rendition, so it outranks whatever the
        # page's own player offered (jav.guru hands out a 240p rendition of a
        # four-hour film). Sending yt-dlp to the manifest itself keeps the
        # page-level guess from locking the job onto the cheap stream.
        master_item = next((item for item in candidates if MASTER_HINT.search(item["url"])), None)
        master = master_item["url"] if master_item else ""
        if master and ffmpeg:
            stop_check()
            try:
                result = self._ytdlp(
                    master, base, master_item["referer"], report, stop_check, max_bytes, extra
                )
                self._reject_preview(result, resolution, media)
                self._check_duration(result, float(resolution.get("duration") or 0))
                return self._decorate(result, resolution, media)
            except DownloadError as exc:
                errors.append(f"master: {exc}")

        if self._prefer_ytdlp(media, candidates):
            stop_check()
            try:
                result = self._ytdlp(media["page_url"], base, referer, report, stop_check, max_bytes, extra)
                self._check_duration(result, float(resolution.get("duration") or 0))
                return self._decorate(result, resolution, media)
            except DownloadError as exc:
                errors.append(f"yt-dlp first: {exc}")
                if "Unsupported URL" in str(exc):
                    self._unsupported_pages.add(
                        html_page.canonical_host(media.get("page_url") or "")
                    )

        for item in candidates[:4]:
            url = item["url"]
            ref = item["referer"] or referer
            stop_check()
            if re.search(r"\.m3u8(?:[?#]|$)", url) and not ffmpeg:
                errors.append(f"hls {url[:60]}: ffmpeg missing, a playlist is not a video")
                continue
            if re.search(r"\.m3u8(?:[?#]|$)", url) and ffmpeg:
                try:
                    result = self._ytdlp(url, base, ref, report, stop_check, max_bytes, extra)
                    self._reject_preview(result, resolution, media)
                    self._check_duration(result, float(resolution.get("duration") or 0))
                    return self._decorate(result, resolution, media)
                except DownloadError as exc:
                    errors.append(f"hls {url}: {exc}")
                    continue
            try:
                result = self._direct(url, base, ref, report, stop_check, max_bytes, extra)
                self._reject_preview(result, resolution, media)
                self._check_duration(result, float(resolution.get("duration") or 0))
                return self._decorate(result, resolution, media)
            except DownloadError as exc:
                errors.append(f"direct {url}: {exc}")

        if needed_account and not candidates:
            raise LoginRequired(
                "account needed: the site hides its stream from anonymous visitors"
            )

        if resolution.get("offsite") and not candidates:
            raise OffsiteOnly(list(resolution["offsite"]))

        sniffed = self._sniff(media, report, stop_check)
        if sniffed["urls"]:
            for url in sniffed["urls"]:
                stop_check()
                try:
                    if re.search(r"\.m3u8(?:[?#]|$)", url):
                        result = self._ytdlp(url, base, referer, report, stop_check, max_bytes, extra)
                    else:
                        result = self._direct(url, base, referer, report, stop_check, max_bytes, extra)
                        self._reject_preview(result, resolution, media)
                    self._check_duration(result, float(resolution.get("duration") or 0))
                    return self._decorate(result, resolution, media)
                except DownloadError as exc:
                    errors.append(f"sniffed {url[:70]}: {exc}")
        elif sniffed["challenge"]:
            errors.append("the player is behind a browser check; open the page in /console once")

        stop_check()
        try:
            result = self._ytdlp(media["page_url"], base, referer, report, stop_check, max_bytes, extra)
            self._check_duration(result, float(resolution.get("duration") or 0))
            result.title = result.title or resolution.get("title") or media.get("title") or ""
            result.thumb = result.thumb or resolution.get("thumb", "")
            return result
        except DownloadError as exc:
            errors.append(f"yt-dlp: {exc}")

        raise DownloadError("; ".join(errors[-4:]) or "no downloadable stream found")

    def _sniff(
        self,
        media: dict[str, Any],
        report: ProgressFn,
        stop_check: Callable[[], None],
        *,
        ignore_cache: bool = False,
    ) -> dict[str, Any]:
        """Ask a browser for the manifest when every static path came up empty.

        Runs last and once: it costs seconds and a Chromium start, so it is not
        worth paying when an earlier candidate already produced a file.
        """
        if not self.settings.bool("sniffer_enabled") or not sniffer.available():
            return {"urls": [], "challenge": False}
        host = urlsplit(media["page_url"]).netloc.lower()
        # A whole site that answers with a bot check would otherwise cost a
        # browser start per row, so remember the last empty answer per host.
        marker = f"sniff_empty_{host}"
        last = self.settings.str(marker)
        # The account-gated path asks directly: an empty answer cached for a page
        # that was never really tried must not block it for hours.
        if not ignore_cache and last and _fresh(last, self.settings.int("sniffer_retry_hours") * 3600):
            return {"urls": [], "challenge": False, "skipped": True}
        stop_check()
        report({"status": "sniffing", "page": media["page_url"]})
        found = sniffer.sniff(
            media["page_url"],
            wait_ms=self.settings.int("sniffer_wait_ms"),
            timeout_ms=self.settings.int("sniffer_timeout_ms"),
        )
        if not found.get("urls"):
            self.settings.set(marker, utcnow())
        if found.get("urls"):
            self.db.event(
                "download",
                f"#{int(media['id'])} browser sniff found {len(found['urls'])} stream(s)",
                meta={"media_id": int(media["id"]), "urls": found["urls"][:3]},
            )
        return found

    def _from_mirror(
        self,
        media: dict[str, Any],
        mirrors: list[str],
        base: Path,
        report: ProgressFn,
        stop_check: Callable[[], None],
        max_bytes: int,
    ) -> DownloadResult:
        errors: list[str] = []
        for url in mirrors[:2]:
            stop_check()
            try:
                result = self._direct(url, base, media["page_url"], report, stop_check, max_bytes, {})
            except DownloadError as exc:
                errors.append(f"{url[:60]}: {exc}")
                continue
            result.title = result.title or media.get("title") or ""
            result.thumb = result.thumb or media.get("thumb_url") or ""
            result.referer = result.referer or media["page_url"]
            return result
        raise DownloadError("; ".join(errors) or "no mirror link")

    TUBE_HOSTS = (
        "pornhub.com",
        "pornhubpremium.com",
        "xvideos.com",
        "xnxx.com",
        "xhamster.com",
        "xhamster.desi",
        "spankbang.com",
        "txxx.com",
        "eporner.com",
        "youporn.com",
        "beeg.com",
    )

    # Sites yt-dlp refuses at the page level ("ERROR: Unsupported URL"). It keeps
    # a blocklist, and jav.guru is on it, so every big row of that site burned an
    # attempt on a request that cannot succeed before the manifest was tried.
    _unsupported_pages: set[str] = set()

    def _prefer_ytdlp(self, media: dict[str, Any], candidates: list[str]) -> bool:
        """Tube sites serve a 360p file inline; yt-dlp negotiates the real ladder."""
        host = html_page.canonical_host(media.get("page_url") or "")
        if host in self._unsupported_pages:
            return False
        if any(host == name or host.endswith("." + name) for name in self.TUBE_HOSTS):
            return True
        site = self._site(media)
        try:
            config = json.loads(site.get("config") or "{}")
        except json.JSONDecodeError:
            config = {}
        if config.get("prefer_ytdlp"):
            return True
        # A fixed rendition below 720p is a compromise: let yt-dlp ask the site
        # for the real ladder instead of shipping what the markup happened to hold.
        low = re.compile(r"(?:^|[._/-])(?:180|240|270|360|480|540)\s*p(?:[._/-]|$)", re.IGNORECASE)
        return any(
            low.search((item["url"] if isinstance(item, dict) else item).split("?")[0])
            for item in candidates
        )

    @staticmethod
    def _reject_preview(
        result: DownloadResult, resolution: dict[str, Any], media: dict[str, Any]
    ) -> None:
        """Tube pages embed a 9-second preview; that is not the video."""
        expected = float(resolution.get("duration") or 0)
        if expected and result.duration and result.duration < expected * PREVIEW_FLOOR:
            raise DownloadError(
                f"preview only ({result.duration:.1f}s of {expected:.1f}s)"
            )
        hint = int(media.get("size") or 0)
        if hint and result.size and result.size * 4 < hint:
            raise DownloadError(f"undersized file ({human(result.size)} of {human(hint)})")

    @staticmethod
    def _decorate(
        result: DownloadResult, resolution: dict[str, Any], media: dict[str, Any]
    ) -> DownloadResult:
        """Fill page metadata that the downloader itself does not know."""
        result.title = result.title or resolution.get("title") or media.get("title") or ""
        result.thumb = result.thumb or resolution.get("thumb") or media.get("thumb_url") or ""
        # The file knows how long it is; a scraped duration on a tube page often
        # belongs to a related video, so it only fills a gap.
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
        extra_headers: dict[str, str] | None = None,
    ) -> DownloadResult:
        try:
            import yt_dlp
        except ImportError as exc:  # pragma: no cover - dependency is pinned
            raise DownloadError("yt-dlp not installed") from exc

        ffmpeg = bool(tools.which("ffmpeg"))
        watch = StallWatch(self.settings.int("download_stall_seconds"))

        def hook(data: dict[str, Any]) -> None:
            stop_check()
            if data.get("status") == "downloading":
                watch.check(int(data.get("downloaded_bytes") or 0))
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
            opts["format_sort"] = ["res", "vcodec:h264", "acodec:aac", "br", "size"]
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = "b"
        if extra_headers:
            opts.setdefault("http_headers", {}).update(extra_headers)
        # A four-hour film has a 1080p rendition over the cap; letting yt-dlp
        # filter by size makes it pick the best rendition that still fits
        # instead of downloading for ten minutes and then failing.
        if max_bytes:
            opts["max_filesize"] = int(max_bytes)
        opts["concurrent_fragment_downloads"] = 8
        opts["continuedl"] = True
        opts["retries"] = 10
        opts["fragment_retries"] = 10
        impersonate = http_mod.impersonation(self.settings)
        if impersonate:
            try:
                from yt_dlp.networking.impersonate import ImpersonateTarget

                opts["impersonate"] = ImpersonateTarget(impersonate)
            except Exception:
                pass
        proxy = self.settings.proxy_url()
        if proxy:
            opts["proxy"] = proxy
        cookies = self._cookie_file()
        if cookies:
            opts["cookiefile"] = str(cookies)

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
        info = info or {}
        expected = float(info.get("duration") or 0) or hls_playlist_duration(
            url, session(self.settings), {"Referer": referer}
        )
        probe = self._verify(path, expected)
        tags = info.get("tags") or []
        if isinstance(tags, list):
            tags = ", ".join(str(tag) for tag in tags[:20])
        return DownloadResult(
            path=path,
            size=size,
            title=self._usable_title(str(info.get("title") or ""), url, base),
            duration=probe.get("duration") or expected,
            thumb=info.get("thumbnail") or "",
            method="yt-dlp",
            referer=referer,
            width=int(probe.get("width") or 0),
            height=int(probe.get("height") or 0),
            vcodec=str(probe.get("vcodec") or ""),
            acodec=str(probe.get("acodec") or ""),
            tags=str(tags or ""),
            source_duration=expected,
        )

    def _cookie_file(self) -> Path | None:
        """Tube sites hand anonymous visitors a trailer; an account ends that.

        The operator pastes a Netscape cookie file in Settings, so it lands in
        the home directory with owner-only permissions, never in the repo.
        """
        text = self.settings.str("ytdlp_cookies").strip()
        if not text:
            return None
        path = Path(self.media_dir).parent / "cookies.txt"
        if not path.exists() or path.read_text(errors="replace") != text:
            path.write_text(text)
            path.chmod(0o600)
        return path

    def _open(self, url: str, headers: dict[str, str], proxies: dict[str, str] | None):
        """GET ``url``, passing the host's Cloudflare challenge once when needed.

        A managed challenge answers 403 with a JavaScript page; the browser run
        earns the clearance cookie and the request is retried with it.
        """
        resp = requests.get(
            url,
            headers=headers,
            stream=True,
            timeout=self.settings.int("http_timeout"),
            allow_redirects=True,
            proxies=proxies,
        )
        if resp.status_code < 400 or not self.settings.bool("clearance_enabled"):
            return resp
        status = resp.status_code
        try:
            body = resp.text[:4000]
        except requests.RequestException:
            body = ""
        resp.close()
        if not clearance.is_challenge(status, body) and status not in (403, 503):
            raise DownloadError(f"HTTP {status}")
        try:
            earned = clearance.ensure(self.db, self.settings, url)
        except Exception as exc:
            raise DownloadError(f"cleared challenge failed: {exc}"[:220]) from exc
        session = requests.Session()
        clearance.apply(session, earned)
        retry = session.get(
            url,
            headers=headers,
            stream=True,
            timeout=self.settings.int("http_timeout"),
            allow_redirects=True,
            proxies=proxies,
        )
        if retry.status_code >= 400:
            retry.close()
            raise DownloadError(f"HTTP {retry.status_code} after clearance")
        return retry

    # ------------------------------------------------------------------ direct

    def _direct(
        self,
        url: str,
        base: Path,
        referer: str,
        report: ProgressFn,
        stop_check: Callable[[], None],
        max_bytes: int,
        extra_headers: dict[str, str] | None = None,
    ) -> DownloadResult:
        suffix = html_page.extension(url) or ".mp4"
        part = base.with_suffix(suffix + ".part")
        final = base.with_suffix(suffix)
        headers = {
            "User-Agent": self.settings.str("user_agent"),
            "Referer": referer,
            "Accept": "*/*",
            **(extra_headers or {}),
        }
        proxy = self.settings.proxy_url()
        proxies = {"http": proxy, "https": proxy} if proxy else None
        resp = None
        try:
            resp = self._open(url, headers, proxies)
            with resp:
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
        if _looks_like_a_page(part):
            part.unlink(missing_ok=True)
            raise DownloadError("the link served a web page, not a video")
        if total and received < total:
            part.unlink(missing_ok=True)
            raise DownloadError(f"truncated transfer {human(received)} of {human(total)}")
        part.replace(final)
        probe = self._verify(final, 0.0)
        return DownloadResult(
            path=final,
            size=received,
            method="direct",
            referer=referer,
            duration=float(probe.get("duration") or 0),
            width=int(probe.get("width") or 0),
            height=int(probe.get("height") or 0),
            vcodec=str(probe.get("vcodec") or ""),
            acodec=str(probe.get("acodec") or ""),
        )

    def _ffprobe(self, path: Path) -> dict[str, Any]:
        ffprobe = tools.which("ffprobe")
        if not ffprobe:
            return {}
        try:
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        if proc.returncode != 0:
            return {"error": (proc.stderr or "ffprobe failed").strip()[:200]}
        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            return {"error": "ffprobe json"}
        video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
        audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
        duration = 0.0
        try:
            duration = float((data.get("format") or {}).get("duration") or video.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        return {
            "duration": duration,
            "width": int(video.get("width") or 0),
            "height": int(video.get("height") or 0),
            "vcodec": str(video.get("codec_name") or ""),
            "acodec": str(audio.get("codec_name") or ""),
            "has_video": bool(video),
        }

    def _verify(self, path: Path, expected: float) -> dict[str, Any]:
        """Reject corrupt or half-written files before they reach the hosters."""
        if not self.settings.bool("validate_downloads"):
            return {}
        probe = self._ffprobe(path)
        if probe.get("error"):
            path.unlink(missing_ok=True)
            raise DownloadError(f"corrupt download: {probe['error']}")
        if probe and not probe.get("has_video"):
            path.unlink(missing_ok=True)
            raise DownloadError("downloaded file has no video stream")
        self._check_duration(probe, expected, path)
        return probe

    def _check_duration(
        self, result: DownloadResult | dict[str, Any], expected: float, path: Path | None = None
    ) -> None:
        probe = result if isinstance(result, dict) else {"duration": result.duration}
        got = float(probe.get("duration") or 0)
        ratio = self.settings.float("min_duration_ratio") or 0.95
        # yt-dlp compares the file with the player's own metadata, so its
        # duration is a trustworthy reference. A scraped duration can belong to a
        # related video, so it only rules out an obvious preview, never a
        # slightly short file.
        if isinstance(result, DownloadResult) and result.source_duration:
            expected = result.source_duration
        else:
            ratio = min(ratio, PREVIEW_FLOOR)
        if not expected or not got:
            return
        if got < expected * ratio:
            target = path or (result.path if isinstance(result, DownloadResult) else None)
            if target:
                target.unlink(missing_ok=True)
            raise DownloadError(
                f"incomplete video: {got:.0f}s of {expected:.0f}s expected "
                f"(min {ratio * 100:.0f}%)"
            )

    @staticmethod
    def _usable_title(raw: str, url: str, base: Path) -> str:
        """A bare playlist name is not a title: ``288376947_240p`` says nothing.

        yt-dlp names a generic m3u8 after the rendition, and the row already
        carries the page title (it is the base name's slug), so keep that.
        """
        title = clean_title(raw, url)
        if not title or PLAYLIST_NAME.search(title):
            return Path(base.name.split("__", 1)[-1]).stem or title
        return title

    def _locate(self, base: Path) -> Path | None:
        best: Path | None = None
        for path in base.parent.glob(base.name + ".*"):
            if path.suffix == ".part":
                continue
            if best is None or path.stat().st_size > best.stat().st_size:
                best = path
        return best
