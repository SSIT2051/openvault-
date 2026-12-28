"""Make a picture out of the video when the source site's own is unusable.

Sites publish a black or grey ``og:image`` often enough that the catalogue
looks empty, and the file is long gone by the time anyone notices. A frame of
the video always shows something, so one is grabbed with ffmpeg and kept beside
the state as ``thumbs/gen-<id>.jpg``; the thumb route serves that file first.

A remote source is fetched as a head of the file first: ffmpeg's HTTP reader
crashes on these hosters' responses, while a ranged chunk decodes fine.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

from . import tools

# A frame darker than this is black, and one whose luma barely moves is a flat
# colour: neither tells a visitor what the video is.
DARK = 22.0
FLAT = 24.0
POSTER_WIDTH = 640
PREFIX_BYTES = 6 * 1024 * 1024
TIMEOUT = 45


def directory(home: str | Path) -> Path:
    path = Path(home) / "thumbs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def poster_path(home: str | Path, media_id: int) -> Path:
    return directory(home) / f"gen-{int(media_id)}.jpg"


def _run(argv: list[str], timeout: int = TIMEOUT) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def measure(path: str | Path) -> dict[str, float] | None:
    """Signal statistics for one frame: YAVG is brightness, YMAX-YMIN contrast."""
    ffmpeg = tools.which("ffmpeg")
    if not ffmpeg or not Path(path).exists():
        return None
    done = _run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            "signalstats,metadata=print:file=-",
            "-f",
            "null",
            "-",
        ],
        timeout=25,
    )
    if done is None or done.returncode != 0:
        return None
    values: dict[str, float] = {}
    for line in (done.stdout or "").splitlines():
        if "signalstats." not in line:
            continue
        key, _, raw = line.strip().partition("=")
        try:
            values.setdefault(key.rsplit(".", 1)[-1], float(raw))
        except ValueError:
            pass
    return values or None


def usable(path: str | Path) -> bool:
    """True when the picture shows something: not black and not one colour."""
    stats = measure(path)
    if not stats:
        return False
    average = stats.get("YAVG", 0.0)
    contrast = stats.get("YMAX", 0.0) - stats.get("YMIN", 0.0)
    return average >= DARK and contrast >= FLAT


def grab(source: str, out: Path, at: float | None = None) -> bool:
    """Write one frame of ``source`` to ``out``.

    ``thumbnail`` scores a run of frames and keeps the most representative, so
    a fade-in or a title card does not become the poster.
    """
    ffmpeg = tools.which("ffmpeg")
    if not ffmpeg:
        return False
    out.parent.mkdir(parents=True, exist_ok=True)
    seek = ["-ss", f"{max(0.0, float(at)):.2f}"] if at else []
    done = _run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            *seek,
            "-i",
            source,
            "-frames:v",
            "1",
            "-vf",
            f"thumbnail=100,scale={POSTER_WIDTH}:-2",
            "-q:v",
            "4",
            str(out),
        ]
    )
    return done is not None and done.returncode == 0 and out.exists() and out.stat().st_size > 2048


def _head(url: str, out: Path, limit: int = PREFIX_BYTES) -> bool:
    """Save the first few megabytes of a remote file."""
    try:
        with requests.get(
            url, headers={"Range": f"bytes=0-{limit}"}, stream=True, timeout=60
        ) as resp:
            if resp.status_code >= 400:
                return False
            out.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with open(out, "wb") as handle:
                for chunk in resp.iter_content(1 << 16):
                    handle.write(chunk)
                    written += len(chunk)
                    if written >= limit:
                        break
    except requests.RequestException:
        return False
    return out.exists() and out.stat().st_size > 256 * 1024


def _first_usable(source: str, out: Path, offsets: list[float | None]) -> bool:
    """Grab each offset and keep a bright enough frame.

    A video that opens on a dark room or a fade gives every offset a dim frame.
    Failing there would leave the card blank, so the brightest candidate wins as
    long as it is not one flat colour.
    """
    dimmest = out.with_suffix(".pick.jpg")
    best = -1.0
    for at in offsets:
        if not grab(source, out, at):
            continue
        stats = measure(out)
        if not stats:
            continue
        if stats.get("YMAX", 0.0) - stats.get("YMIN", 0.0) < FLAT:
            continue
        average = stats.get("YAVG", 0.0)
        if average >= DARK:
            dimmest.unlink(missing_ok=True)
            return True
        if average > best:
            best = average
            shutil.copyfile(out, dimmest)
    if best >= 0 and dimmest.exists():
        shutil.move(str(dimmest), str(out))
        return True
    dimmest.unlink(missing_ok=True)
    out.unlink(missing_ok=True)
    return False


def generate(home: str | Path, media_id: int, source: str | Path, *, duration: float = 0.0) -> bool:
    """Write a poster for ``media_id`` from a local file or a hoster's link."""
    if not str(source):
        return False
    out = poster_path(home, media_id)
    if out.exists() and usable(out):
        return True

    offsets: list[float | None] = [None]
    if duration and duration > 20:
        offsets += [max(1.0, duration * 0.25), max(1.0, duration * 0.5)]

    if str(source).startswith(("http://", "https://")):
        head = out.with_suffix(".head.mp4")
        try:
            if _head(str(source), head) and _first_usable(str(head), out, [2.0, 8.0, 16.0]):
                return True
        finally:
            head.unlink(missing_ok=True)
    elif _first_usable(str(source), out, offsets):
        return True

    # A frame that ffmpeg wrote but that is black or one colour is worse than
    # no picture: the page then draws the initial-letter fallback instead.
    if out.exists() and not usable(out):
        out.unlink(missing_ok=True)
    return False


def source_cache(home: str | Path, media_id: int, url: str) -> Path:
    suffix = Path(urlparse(url).path).suffix or ".jpg"
    return directory(home) / f"{int(media_id)}{suffix}"


def tried_marker(home: str | Path, media_id: int) -> Path:
    """A source image that failed is not asked for again this hour."""
    return directory(home) / f".failed-{int(media_id)}"


def ensure(home: str | Path, row: dict) -> Path | None:
    """A card picture for this row, fetched and shrunk at most once.

    The thumb route used to fetch on demand, so the first visitor after a
    deploy waited on the source site for every card on the page. The answer is
    kept beside the state and served immutable after that.
    """
    media_id = int(row["id"])
    poster = poster_path(home, media_id)
    if poster.exists():
        return poster
    url = str(row.get("thumb_url") or "")
    if not url:
        return None
    cache = source_cache(home, media_id, url)
    if cache.exists():
        return cache
    marker = tried_marker(home, media_id)
    try:
        if marker.exists() and time.time() - marker.stat().st_mtime < 3600:
            return None
    except OSError:
        pass
    if store(url, cache):
        marker.unlink(missing_ok=True)
        return cache
    try:
        marker.write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass
    return None


def store(url: str, cache: Path, *, width: int = POSTER_WIDTH) -> str:
    """Copy a source image into the cache, shrunk to card size.

    Source sites hand out the full-size capture (often 1280 px, 100 kB) for a
    320 px card. One re-encode here saves that on every page view, and the
    cache is served immutable afterwards.
    """
    tmp = cache.with_suffix(".src")
    try:
        with requests.get(url, stream=True, timeout=25) as resp:
            if resp.status_code >= 400:
                return ""
            cache.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with open(tmp, "wb") as handle:
                for chunk in resp.iter_content(1 << 16):
                    handle.write(chunk)
                    written += len(chunk)
                    if written > 8 * 1024 * 1024:
                        break
        ffmpeg = tools.which("ffmpeg")
        done = None
        if ffmpeg:
            done = _run(
                [
                    ffmpeg,
                    "-v",
                    "error",
                    "-y",
                    "-i",
                    str(tmp),
                    "-vf",
                    f"scale='min({width},iw)':-2",
                    "-q:v",
                    "5",
                    str(cache),
                ]
            )
        if done is None or done.returncode != 0 or not cache.exists() or cache.stat().st_size < 1024:
            shutil.move(str(tmp), str(cache))
        return "image/jpeg"
    except requests.RequestException:
        return ""
    finally:
        tmp.unlink(missing_ok=True)
