"""Pipeline: local worker threads and the job protocol shared with remote workers."""

from __future__ import annotations

import inspect
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import curate, errors, hosts, links, rebalance, thumbs
from . import page as html_page
from .advisor import Advisor
from .config import Settings
from .crawler import Crawler, CrawlResult
from .db import Db, utcnow
from .download import (
    DownloadCancelled,
    Downloader,
    DownloadError,
    LoginRequired,
    OffsiteOnly,
    probe_video,
)
from .storage import human

NODE_LOCAL = "sandbox"


# A hoster slot that answered like this will not try again on its own.
SETTLED_FAILURES = ("deferred", "skipped", "failed", "lost", "dead", "removed", "invalid")


class Pipeline:
    def __init__(
        self,
        db: Db,
        settings: Settings,
        storage,
        media_dir: str | Path,
        *,
        stop_event: threading.Event | None = None,
        host_clients: dict[str, Any] | None = None,
        advisor: Advisor | None = None,
    ):
        self.db = db
        self.settings = settings
        self.advisor = advisor or Advisor(db, settings)
        self.storage = storage
        self.media_dir = Path(media_dir)
        self.home = self.media_dir.parent
        self.stop_event = stop_event or threading.Event()
        self.downloader = Downloader(db, settings, self.media_dir)
        self.crawler = Crawler(db, settings, stop_event=self.stop_event)
        self._threads: list[threading.Thread] = []
        self._crawl_lock = threading.Lock()
        self._upload_locks: dict[str, threading.Lock] = {}
        self._host_probe_lock = threading.Lock()
        self._last_probe: dict[str, Any] = {}
        self._last_probe_at = 0.0
        self.started_at = ""
        self._host_clients = host_clients

    def clients(self) -> dict[str, Any]:
        return self._host_clients if self._host_clients is not None else hosts.clients(self.settings)

    def targets(self, *, only: list[str] | None = None) -> list[str]:
        if self._host_clients is None:
            return hosts.upload_targets(self.settings, only=only)
        return hosts.upload_targets(self.settings, self._host_clients, only=only)

    # ------------------------------------------------------------- lifecycle

    @property
    def running(self) -> bool:
        return any(t.is_alive() for t in self._threads)

    def worker_counts(self) -> dict[str, int]:
        alive: dict[str, int] = {}
        for thread in self._threads:
            if not thread.is_alive():
                continue
            kind = thread.name.split("-")[0]
            alive[kind] = alive.get(kind, 0) + 1
        return alive

    def start(self) -> None:
        self.stop_event.clear()
        self.started_at = utcnow()
        counts = self._desired_counts()
        for kind, count in counts.items():
            target = {
                "crawl": self._crawl_loop,
                "download": self._download_loop,
                "upload": self._upload_loop,
                "monitor": self._monitor_loop,
                "rebalance": self._rebalance_loop,
            }[kind]
            for index in range(count):
                thread = threading.Thread(target=target, name=f"{kind}-{index + 1}", daemon=True)
                thread.start()
                self._threads.append(thread)
        self.db.event("pipeline", f"Pipeline started: {counts}", meta=counts)

    def stop(self) -> None:
        self.stop_event.set()
        for thread in self._threads:
            thread.join(timeout=3)
        self._threads = [t for t in self._threads if t.is_alive()]
        self.db.event("pipeline", "Pipeline stopped")

    def restart(self) -> None:
        self.stop()
        self.start()

    def _desired_counts(self) -> dict[str, int]:
        # Rebalancing copies between hosters, so it is not a crawl, download or
        # upload worker: a box that was told to stop taking new work still has
        # to be able to spread what it already published.
        spread = 1 if self.settings.bool("rebalance_enabled") else 0
        if not self.settings.bool("local_workers_enabled"):
            return {"crawl": 0, "download": 0, "upload": 0, "monitor": 1, "rebalance": spread}
        if self.settings.bool("sequential_mode"):
            return {"crawl": 1, "download": 1, "upload": 1, "monitor": 1, "rebalance": spread}
        return {
            "crawl": self.settings.int("crawl_workers"),
            "download": self.settings.int("download_workers"),
            "upload": self.settings.int("upload_workers"),
            "monitor": max(1, self.settings.int("monitor_workers")),
            "rebalance": 1 if self.settings.bool("rebalance_enabled") else 0,
        }

    # ----------------------------------------------------------------- loops

    def _download_loop(self) -> None:
        while not self.stop_event.is_set():
            # This is the local worker, so it may take the rows pinned to it: a
            # site behind Cloudflare only resolves with this box's fingerprint,
            # and without the flag those jobs were unclaimable by anyone.
            job = self.db.claim_job("download", NODE_LOCAL, local_only=True)
            if not job:
                self.stop_event.wait(2.0)
                continue
            try:
                self.run_download_job(job)
            except Exception as exc:  # a worker must never die on one bad job
                self.db.job_fail(
                    int(job["id"]),
                    f"worker error: {exc}",
                    max_attempts=self.settings.int("max_download_attempts"),
                )
                self.db.event("download", f"Job {job['id']} crashed: {exc}", level="error")

    def _upload_loop(self) -> None:
        while not self.stop_event.is_set():
            job = self.db.claim_job("upload", NODE_LOCAL, local_only=True)
            if not job:
                self.stop_event.wait(2.0)
                continue
            try:
                self.run_upload_job(job)
            except Exception as exc:
                self.db.job_fail(int(job["id"]), f"worker error: {exc}", retry=False)
                self.db.event("upload", f"Job {job['id']} crashed: {exc}", level="error")

    def _crawl_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                result = self.crawl_once()
            except Exception as exc:
                self.db.event("crawl", f"Crawl loop error: {exc}", level="error")
                result = None
            self.stop_event.wait(5.0 if result else 20.0)

    def _monitor_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                # The box running the pipeline is a worker like any other: it
                # claims jobs, so the node list must show it reporting rather
                # than listing it as silent beside the remote nodes.
                self.db.touch_node(NODE_LOCAL, "worker", {"phase": "pipeline", **self.worker_counts()})
                self.monitor_tick()
            except Exception as exc:
                self.db.event("monitor", f"Monitor error: {exc}", level="warn")
            self.stop_event.wait(max(10, self.settings.int("maintenance_interval_seconds")))

    def _rebalance_loop(self) -> None:
        """Spread titles onto the thin hosters, one pass at a time.

        The pass runs on this box because it already holds the hoster keys and
        the disk budget; it sleeps between passes so a queue of fresh uploads
        keeps the uplink first.
        """
        while not self.stop_event.is_set():
            if not self.settings.bool("rebalance_enabled"):
                self.stop_event.wait(60.0)
                continue
            try:
                outcome = self.rebalance_tick()
                if outcome.get("failed") or outcome.get("filled"):
                    self.db.event("rebalance", f"Pass: {outcome}", meta=outcome)
            except Exception as exc:
                self.db.event("rebalance", f"Rebalance pass failed: {exc}", level="warn")
            self.stop_event.wait(rebalance.sleep_seconds(self.settings))

    def rebalance_tick(self) -> dict[str, Any]:
        worker = rebalance.Rebalancer(
            self.db,
            self.settings,
            self.storage,
            clients=self.clients(),
            scratch_dir=self.media_dir,
        )
        return worker.tick()

    # ------------------------------------------------------------------ jobs

    def run_download_job(self, job: dict[str, Any], *, progress: Callable[[dict], None] | None = None) -> str:
        job_id = int(job["id"])
        media = self.db.media(int(job["media_id"])) if job.get("media_id") else None
        if not media:
            self.db.job_done(job_id)
            return "missing"

        payload = _payload(job)
        media_id = int(media["id"])
        # A repair fetches an old row back only to give it another mirror; the
        # row already plays, so nothing here may retire it.
        repair = payload.get("reason") == "repair"
        self.db.set_status(media_id, "downloading", "")
        self.db.heartbeat(job_id, job.get("lease_id", ""), "download")

        size_hint = int(media.get("size") or 0)
        inflight = self._inflight_bytes(job_id)
        max_file = self.settings.max_file_bytes()
        if size_hint and size_hint > max_file:
            # No amount of waiting makes this file fit in the capacity.
            self.db.set_status(media_id, "failed", "file is larger than the storage budget")
            self.db.job_fail(job_id, "file is larger than the storage budget", retry=False)
            self.db.event(
                "download",
                f"#{media_id} skipped: {human(size_hint)} does not fit the budget",
                level="warn",
                meta={"media_id": media_id, "bytes": size_hint},
            )
            return "failed"
        # The reservation is held until the file is on disk: a download whose
        # size is not known yet still occupies a slot, so the pool cannot all
        # start against the same free space. A measured row reserves what it will
        # really take, so a big film keeps the disk to itself; an unmeasured one
        # reserves its site average but no more than the cap, or two guesses of
        # whole-disk size keep every other worker idle.
        if size_hint:
            hold = max(min(size_hint, max_file), self.storage.reservation_floor())
        else:
            guess = min(self.db.size_estimate(media), self.storage.reservation_cap())
            hold = max(guess, self.storage.reservation_floor())
        # The hold is keyed on the job so a leak is findable: the maintenance
        # pass drops the holds of jobs that are no longer running.
        hold_key = f"download-{job_id}"
        admitted, reason = self.storage.try_reserve(hold, pending=inflight, key=hold_key)
        if not admitted:
            self.storage.evict_to_fit(hold or max_file)
            admitted, reason = self.storage.try_reserve(hold, pending=inflight, key=hold_key)
        if not admitted:
            # Waiting for space is not a failure, and a wide row comes straight
            # back once the small downloads that own the disk are gone.
            self.db.job_defer(job_id, reason, backoff_seconds=self.settings.int("storage_defer_seconds"))
            self.db.set_status(media_id, "downloaded" if media.get("local_path") else "pending", reason)
            return "deferred"

        try:

            def on_progress(info: dict[str, Any]) -> None:
                self.db.heartbeat(job_id, job.get("lease_id", ""), info.get("status", "download"))
                if info.get("downloaded_bytes"):
                    self.db.update_media(media_id, bytes_done=int(info["downloaded_bytes"]))
                if progress:
                    progress(info)

            mirrors: list[str] = []
            if payload.get("reason") == "repair":
                mirrors = hosts.mirror_sources(self.db, self.settings, media, self.clients())
            try:
                result = self.downloader.download(
                    media,
                    progress=on_progress,
                    should_stop=self.stop_event.is_set,
                    mirrors=mirrors,
                )
                # Doodstream answers "not a video file" for anything else, so an
                # error page or image bundle must never reach the hosters.
                floor = self.settings.int("min_video_kb") * 1024
                if floor and result.size < floor:
                    Path(result.path).unlink(missing_ok=True)
                    raise DownloadError(f"refusing {human(result.size)} as a video")
                probe = probe_video(Path(result.path))
                if probe and not probe.get("ok"):
                    Path(result.path).unlink(missing_ok=True)
                    raise DownloadError(f"not a video file ({probe.get('format') or 'unreadable'})")
                # Without ffprobe the file is the only witness. A CDN that hangs up
                # after the init segment leaves a container that looks intact, so the
                # size the page promised is what catches it.
                if not probe and size_hint > 20 * 1024**2 and result.size < size_hint * 0.25:
                    Path(result.path).unlink(missing_ok=True)
                    raise DownloadError(f"truncated download: {human(result.size)} of the {human(size_hint)} promised")
                if probe.get("duration") and not result.duration:
                    result.duration = probe["duration"]
                # A trailer passes ffprobe: it is a real video, just not the one
                # the row is about. Uploading those is what filled the hosters
                # with thirty-second clips.
                minutes_floor = self.settings.float("min_upload_seconds")
                bytes_floor = int(self.settings.float("min_upload_mb") * 1024**2)
                duration = float(result.duration or 0)
                # Pornhub also publishes interviews, photoshoots and trailers.
                # A short one is never the scene, so it is dropped before it
                # costs an upload rather than taken down afterwards.
                trailer = curate.is_pornhub(media) and duration > 0 and duration < curate.MIN_PORNHUB_SECONDS
                if (
                    (minutes_floor and duration and duration < minutes_floor)
                    or trailer
                    or (bytes_floor and result.size < bytes_floor)
                ):
                    Path(result.path).unlink(missing_ok=True)
                    if trailer:
                        reason = f"pornhub clip of {duration:.0f}s is a trailer, under {curate.MIN_PORNHUB_SECONDS}s"
                    else:
                        reason = (
                            f"a {duration:.0f}s clip is a preview, not the video"
                            if duration
                            else f"{human(result.size)} is a preview, not the video"
                        )
                    self.db.job_done(job_id)
                    self.db.event(
                        "download",
                        f"#{media_id} skipped, {reason}",
                        level="warn",
                        meta={"media_id": media_id, "seconds": duration, "bytes": result.size},
                    )
                    if repair:
                        self._repair_gave_up(media_id, payload, media, reason)
                        return "invalid"
                    self.db.set_status(media_id, "invalid", reason)
                    return "invalid"
                twin = self.db.find_content_duplicate(media_id, duration, int(result.size))
                if twin:
                    Path(result.path).unlink(missing_ok=True)
                    reason = f"already stored as #{twin['id']}"
                    self.db.job_done(job_id)
                    if repair:
                        self._repair_gave_up(media_id, payload, media, reason)
                        return "duplicate"
                    self.db.set_status(media_id, "duplicate", reason)
                    self.db.event(
                        "download",
                        f"#{media_id} duplicate of #{twin['id']}, not uploaded again",
                        level="info",
                        meta={"media_id": media_id, "duplicate_of": twin["id"]},
                    )
                    return "duplicate"
                if probe.get("height") and not getattr(result, "height", 0):
                    result.height = probe["height"]
            except DownloadCancelled as exc:
                self._drop_partials(media_id)
                self.db.job_defer(job_id, str(exc))
                self.db.set_status(media_id, "pending", str(exc))
                return "cancelled"
            except LoginRequired as exc:
                self.db.job_done(job_id)
                self.db.set_status(media_id, "account", str(exc)[:300])
                self.db.event(
                    "download",
                    f"#{media_id} needs an account on the source site",
                    level="warn",
                    meta={"media_id": media_id},
                )
                return "account"
            except OffsiteOnly as exc:
                self.db.job_done(job_id)
                self.db.set_status(media_id, "external", str(exc)[:300])
                self.db.event(
                    "download",
                    f"#{media_id} lives on an off-site host ({exc})",
                    level="warn",
                    meta={"media_id": media_id, "links": exc.links[:5]},
                )
                return "external"
            except DownloadError as exc:
                freed = self._drop_partials(media_id)
                if freed:
                    self.db.event(
                        "download",
                        f"#{media_id} dropped {human(freed)} of unfinished file",
                        meta={"media_id": media_id, "bytes": freed},
                    )
                attempts = int(job.get("attempts") or 1)
                max_attempts = self.settings.int("max_download_attempts")
                status = self.db.job_fail(job_id, str(exc), retry=attempts < max_attempts, max_attempts=max_attempts)
                # A retry leaves the row queued, but the reason still belongs on
                # the row: "downloading" with no error hides what went wrong.
                self.db.set_status(media_id, "failed" if status == "failed" else "pending", str(exc)[:300])
                if status == "failed":
                    verdict = self._triage(media_id, str(exc), media)
                    note = f"{verdict['source']}: {verdict['action']} ({verdict['reason']})"
                    self.db.event(
                        "download",
                        f"#{media_id} failed: {exc} — {note}",
                        level="error",
                        meta={"media_id": media_id, **verdict},
                    )
                    self._apply_verdict(media_id, verdict)
                return status

            if self.storage.used_bytes() > self.settings.budget_bytes():
                freed = self.storage.purge(str(result.path)) + self._drop_partials(media_id)
                self.db.update_media(media_id, local_path="", filename="", status="pending", error="storage budget")
                self.db.job_defer(job_id, "storage budget reached")
                self.db.event(
                    "storage",
                    f"#{media_id} discarded, budget reached ({human(freed)} freed)",
                    level="warn",
                    meta={"media_id": media_id, "bytes": freed},
                )
                return "deferred"

            # A fresh file invalidates whatever the previous copy of this row
            # produced; keeping those rows would let _maybe_purge drop the new file
            # before a single byte was uploaded. A repair is the exception: it
            # downloads *from* a mirror, so the surviving mirrors must stay.
            dropped = 0 if payload.get("reason") == "repair" else self.db.clear_hosts(media_id)
            if dropped:
                self.db.event(
                    "download",
                    f"#{media_id} re-downloaded, {dropped} stale mirror row(s) forgotten",
                    meta={"media_id": media_id, "rows": dropped},
                )
            filename = Path(result.path).name
            self.db.update_media(
                media_id,
                local_path=str(result.path),
                filename=filename,
                size=int(result.size),
                bytes_done=int(result.size),
                duration=float(result.duration or media.get("duration") or 0),
                title=_best_title(result.title, media.get("title") or "")[:300],
                thumb_url=result.thumb or media.get("thumb_url") or "",
                url=(result.referer and media.get("url")) or media.get("url") or "",
                tags=media.get("tags") or result.tags or "",
                raw=json.dumps(_quality(result), ensure_ascii=False),
                status="uploading",
                error="",
            )
            # A file really arrived, so the row starts again with a clean
            # repair budget for whatever mirror still needs it.
            self.db.clear_repairs(media_id)
            self.db.event(
                "download",
                f"#{media_id} downloaded {human(result.size)} via {result.method}",
                meta={"media_id": media_id, "size": result.size, "method": result.method},
            )
            # The source's own og:image is black often enough that the face of
            # the catalogue has to come from the file itself.
            if not thumbs.poster_path(self.home, media_id).exists():
                try:
                    thumbs.generate(self.home, media_id, result.path, duration=float(result.duration or 0))
                except Exception as exc:  # a poster is never worth failing a download
                    self.db.event("thumb", f"#{media_id} poster failed: {exc}", level="debug")
            self.queue_uploads(media_id, only=[payload["host"]] if payload.get("host") else None)
            self.db.job_done(job_id)
            self._maybe_purge(media_id)
            return "done"
        finally:
            self.storage.release(key=hold_key)

    def _repair_gave_up(self, media_id: int, payload: dict[str, Any], media: dict[str, Any], reason: str) -> None:
        """Restore the playable state a repair download took the row out of."""
        host = str(payload.get("host") or "")
        if host:
            self.db.note_host(media_id, host, status="failed", error=reason[:400])
        # Spend one repair from the row's own budget. The job table cannot hold
        # this: prune_jobs deletes old failures, which made every dead source
        # look untried and cost another full download each time.
        spent = self.db.note_repair(media_id)
        self.db.set_status(media_id, str(media.get("status") or "purged"), "")
        self.db.event(
            "download",
            f"#{media_id} repair {spent}/{self.settings.int('max_repairs')} gave up: {reason[:120]}",
            level="warn",
            meta={"media_id": media_id, "host": host},
        )

    def _rebuild_settled(self, media_id: int, host: str) -> bool:
        """Has this mirror's re-download already run to its end?

        Old rows often cannot be fetched again: the source page now serves a
        trailer, or the signed hoster link belongs to another address. One
        attempt is worth it; repeating it forever just re-downloads previews.
        """
        media = self.db.media(media_id)
        if media and int(media.get("repairs") or 0) >= self.settings.int("max_repairs"):
            return True
        waiting = self.db.one(
            "SELECT id FROM jobs WHERE kind = 'download' AND media_id = ? "
            "AND json_extract(payload, '$.host') = ? AND status IN ('queued', 'running')",
            (media_id, host),
        )
        if waiting:
            return False
        return bool(
            self.db.one(
                "SELECT id FROM jobs WHERE kind = 'download' AND media_id = ? "
                "AND json_extract(payload, '$.host') = ? AND status IN ('done', 'failed', 'cancelled')",
                (media_id, host),
            )
        )

    def run_upload_job(self, job: dict[str, Any]) -> str:
        """Upload one file to one hoster, one at a time per hoster.

        A hoster that is fetching the file itself holds its slot for minutes,
        so the lock is per hoster: a Byse pull must not stall the Doodstream
        and Streamtape uploads queued behind it.
        """
        host = str(_payload(job).get("host") or "")
        with self._upload_locks.setdefault(host, threading.Lock()):
            return self._run_upload_job(job)

    def _run_upload_job(self, job: dict[str, Any]) -> str:
        job_id = int(job["id"])
        payload = _payload(job)
        host = payload.get("host") or ""
        media = self.db.media(int(job["media_id"])) if job.get("media_id") else None
        if not media or not host:
            self.db.job_done(job_id)
            return "missing"

        media_id = int(media["id"])
        client = self.clients().get(host)
        if client is None or not client.configured():
            self.db.job_fail(job_id, f"{host} not configured", retry=False)
            return "skipped"
        if hosts.is_paused(self.settings, host):
            self.db.note_host(media_id, host, status="deferred", error=f"{host} paused")
            self.db.job_defer(job_id, f"{host} paused", backoff_seconds=900)
            return "deferred"
        if hosts.is_down(self.settings, host):
            self.db.note_host(media_id, host, status="deferred", error=f"{host} is down")
            self.db.job_defer(job_id, f"{host} is down", backoff_seconds=900)
            return "deferred"

        path = media.get("local_path") or ""
        if not path or not Path(path).exists():
            # The file was purged once enough mirrors existed, so this hoster
            # never got its turn: fetch the bytes back from a mirror instead of
            # writing the row off.
            sources = hosts.mirror_sources(self.db, self.settings, media, self.clients())
            pullable = hosts.pull_sources(self.db, self.settings, media, self.clients())
            if pullable and "remote_source" in inspect.signature(client.upload).parameters:
                # The hoster can pull the file itself, which costs no disk and
                # no second download of the whole video.
                try:
                    result = client.upload(path, title=_upload_title(media, path), remote_source=pullable)
                except Exception as exc:
                    hosts.note_failure(self.settings, host, exc)
                    self.db.event(
                        "upload",
                        f"#{media_id}: {host} could not pull the file ({str(exc)[:120]})",
                        level="warn",
                        meta={"media_id": media_id, "host": host},
                    )
                else:
                    hosts.note_success(self.settings, host)
                    self._record_upload(media_id, host, result)
                    self.db.job_done(job_id)
                    self._maybe_purge(media_id)
                    return "done"
            if sources and not self._rebuild_settled(media_id, host):
                self.db.note_host(media_id, host, status="deferred", error="file purged, re-downloading")
                self.db.job_defer(job_id, "local file purged, repair queued", backoff_seconds=600)
                # One fetch per row: the refill pass may already have queued a
                # plain download, and a second job would download the same
                # video twice into the same file.
                busy = self.db.one(
                    "SELECT id FROM jobs WHERE kind = 'download' AND media_id = ? AND status IN ('queued', 'running')",
                    (media_id,),
                )
                if not busy:
                    self.db.enqueue("download", media_id, {"host": host, "reason": "repair"})
                    # Said once per repair, not on every wake-up: a row held back
                    # by a full disk used to log this same line every ten minutes.
                    self.db.event(
                        "upload",
                        f"#{media_id}: {host} waits for a re-download, the file was purged",
                        level="warn",
                        meta={"media_id": media_id, "host": host},
                    )
                return "deferred"
            self.db.job_fail(job_id, "local file missing", retry=False)
            self.db.event("upload", f"#{media_id}: local file missing for {host}", level="warn")
            self.db.note_host(media_id, host, status="failed", error="local file missing")
            return "failed"

        ceiling = client.max_upload_bytes()
        if ceiling:
            size = Path(path).stat().st_size
            if size > ceiling:
                self.db.set_host(
                    media_id,
                    host,
                    status="skipped",
                    error=f"{human(size)} is over the {human(ceiling)} limit",
                )
                self.db.job_done(job_id)
                self.db.event(
                    "upload",
                    f"#{media_id}: {host} skipped, {human(size)} over the limit",
                    meta={"media_id": media_id, "host": host, "bytes": size},
                )
                self._maybe_purge(media_id)
                return "skipped"

        self.db.heartbeat(job_id, job.get("lease_id", ""), "upload")
        extra: dict[str, Any] = {}
        if "remote_source" in inspect.signature(client.upload).parameters:
            extra["remote_source"] = self._pull_url(media_id, media, host)
        try:
            result = client.upload(
                path,
                title=_upload_title(media, path),
                progress=lambda sent, total: self.db.heartbeat(job_id, job.get("lease_id", ""), "upload"),
                **extra,
            )
        except Exception as exc:
            if _content_rejected(str(exc)):
                # A hoster that calls the bytes invalid will say so again.
                self.db.set_host(media_id, host, status="skipped", error=str(exc))
                self.db.job_done(job_id)
                self.db.event(
                    "upload",
                    f"#{media_id}: {host} refused the file as not a video",
                    level="warn",
                    meta={"media_id": media_id, "host": host},
                )
                self._maybe_purge(media_id)
                return "skipped"
            hosts.note_failure(self.settings, host, exc)
            if _transport_flake(str(exc)):
                # A reset part is the upload node's fault, not this file's: wait
                # and try again instead of spending one of its three attempts.
                self.db.note_host(media_id, host, status="deferred", error=str(exc)[:200])
                self.db.job_defer(job_id, str(exc), backoff_seconds=180)
                self.db.event(
                    "upload",
                    f"#{media_id} -> {host} connection hiccup, retrying: {exc}",
                    level="info",
                    meta={"media_id": media_id, "host": host},
                )
                return "deferred"
            self.db.note_host(media_id, host, status="failed", error=str(exc))
            status = self.db.job_fail(job_id, str(exc))
            self.db.event("upload", f"#{media_id} -> {host} failed: {exc}", level="warn", meta={"media_id": media_id})
            if status == "failed":
                self.db.set_status(media_id, "downloaded", str(exc))
                self._maybe_purge(media_id)
            return status

        verdict = client.confirm(result)
        unverified = verdict is None
        if verdict is False:
            message = "upload could not be read back from the hoster"
            hosts.note_failure(self.settings, host, RuntimeError(message))
            self.db.note_host(media_id, host, status="failed", error=message)
            status = self.db.job_fail(job_id, message)
            self.db.event(
                "upload",
                f"#{media_id} -> {host} uploaded but unreadable: {message}",
                level="warn",
                meta={"media_id": media_id, "host": host},
            )
            if status == "failed":
                self.db.set_status(media_id, "downloaded", message)
                self._maybe_purge(media_id)
            return status

        # A pull that reports no progress runs past the lease, and the pass that
        # reclaims it hands the same job to another worker: both then upload the
        # same film and the slower copy is orphaned on the hoster for ever.
        current = self.db.job(job_id)
        if current and (
            current.get("status") != "running"
            or (job.get("lease_id") and current.get("lease_id") != job.get("lease_id"))
        ):
            self.discard_mirror(
                media_id,
                host,
                str(getattr(result, "remote_id", "") or ""),
                reason="the upload finished after its job was reclaimed",
            )
            return "stale"

        hosts.note_success(self.settings, host)
        self._record_upload(media_id, host, result, unverified=unverified)
        self.db.job_done(job_id)
        self._maybe_purge(media_id)
        return "done"

    def _triage(self, media_id: int, error: str, media: dict[str, Any]) -> dict[str, Any]:
        """Ask the advisor what kind of failure this is; it never raises."""
        try:
            return self.advisor.triage(
                error=error,
                title=str(media.get("title") or ""),
                url=str(media.get("page_url") or ""),
                site=str(media.get("source") or ""),
            )
        except Exception as exc:
            return {"action": "retry", "reason": errors.scrub(exc), "confidence": 0.0, "source": "off"}

    def _apply_verdict(self, media_id: int, verdict: dict[str, Any]) -> None:
        """Park a row that no retry can save.

        A dead link and an account wall are answers, not waits: left in
        "failed", the retry button and the repair pass pick them up for ever and
        the dashboard cannot tell them from a passing timeout.
        """
        action = str(verdict.get("action") or "")
        reason = errors.scrub(verdict.get("reason") or "", limit=200)
        if action == "dead_link":
            self.db.set_status(media_id, "invalid", f"gone: {reason}" if reason else "gone")
        elif action == "needs_account":
            self.db.set_status(media_id, "account", f"login wall: {reason}" if reason else "login wall")
        elif action == "site_broken":
            # "Expecting value: line 1 column 1" is what a player that answered
            # HTML to a playlist looks like, and it comes back on its own often
            # enough to be worth another go -- but only from a row's own repair
            # budget, or a site that is truly gone is downloaded for ever.
            media = self.db.media(media_id) or {}
            if int(media.get("repairs") or 0) < self.settings.int("max_repairs"):
                self.db.note_repair(media_id)
                self.db.set_status(media_id, "pending", f"player returned nothing: {reason}"[:300])
                self.db.event(
                    "download",
                    f"#{media_id} player gave no playlist, back in the queue",
                    level="warn",
                    meta={"media_id": media_id, **verdict},
                )
            else:
                self.db.set_status(media_id, "failed", f"player stays broken: {reason}"[:300])

    def _drop_partials(self, media_id: int) -> int:
        """Delete what a download left behind when it did not finish.

        yt-dlp writes fragments beside the finished file, and a run that dies in
        the merge leaves both with no row pointing at them. The orphan sweep only
        takes files an hour old, so between them they filled the disk and the
        download side stopped admitting work.
        """
        freed = 0
        for path in self.storage.media_dir.glob(f"{media_id:06d}__*"):
            if path.is_file():
                freed += self.storage.purge(path)
        return freed

    def _pull_url(self, media_id: int, media: dict[str, Any], host: str) -> list[str]:
        """Links this host can pull the file from when it cannot take the bytes.

        Byse's upload node refuses connections from some addresses; its remote
        upload accepts any link, so the copy already made on another hoster (or
        the page the video came from) stands in for the local file.
        """
        client = self.clients().get(host)
        if client is not None and hasattr(client, "set_media"):
            client.set_media(media, self.db)
        if client is None or "remote_source" not in inspect.signature(client.upload).parameters:
            return []
        urls: list[str] = []
        # Our own copy first: a signed link on this origin is the one address
        # the hoster can always fetch, at the quality the pipeline downloaded.
        if links.local_file(media):
            signed = links.pull_url(self.settings, media_id)
            if signed:
                urls.append(signed)
        # Only addresses that serve bytes. A page or a bare .m3u8 is not a file
        # the hoster can pull: it filled Byse's queue with failed downloads
        # named after master.m3u8 and the pages it came from.
        for url in hosts.mirror_sources(self.db, self.settings, media, self.clients()):
            if url and _direct_file(url) and url not in urls:
                urls.append(url)
        return urls

    def queue_uploads(self, media_id: int, *, only: list[str] | None = None) -> list[str]:
        targets = self.targets(only=only)
        existing = self.db.hosts_for(media_id)
        queued: list[str] = []
        for host in targets:
            row = existing.get(host)
            if row and row.get("status") in ("uploaded", "skipped"):
                continue
            if self.db.enqueue("upload", media_id, {"host": host}):
                queued.append(host)
        if not targets:
            self.db.update_media(media_id, status="downloaded", error="no hoster configured")
        else:
            self._queue_fallback(media_id, existing)
        return queued

    def _queue_fallback(self, media_id: int, rows: dict[str, dict[str, Any]] | None = None) -> list[str]:
        """Hand a row to Doodstream, but only once the clean mirrors gave up.

        The four clean hosters are tried first; this runs each time one of their
        jobs settles, and queues Doodstream when the row still cannot reach the
        minimum number of copies and nothing else is in flight.
        """
        mirrors = self.targets()
        floor = max(1, self.settings.int("min_mirror_copies"))
        rows = rows if rows is not None else self.db.hosts_for(media_id)
        held = [host for host in mirrors if (rows.get(host) or {}).get("status") in ("uploaded", "skipped")]
        if len(held) >= floor:
            return []
        busy = self.db.one(
            "SELECT id FROM jobs WHERE kind = 'upload' AND media_id = ? AND status IN ('queued', 'running')",
            (media_id,),
        )
        if busy:
            return []
        settled = {str((rows.get(host) or {}).get("status") or "") for host in mirrors}
        # Nothing queued and a mirror still unaccounted for means the order has
        # not finished yet: wait for its own job rather than paying for Dood.
        if "" in settled or "deferred" in settled:
            return []
        queued: list[str] = []
        for host in hosts.fallback_hosts(self.settings, self.clients()):
            if (rows.get(host) or {}).get("status") in ("uploaded", "skipped"):
                continue
            if self.db.enqueue("upload", media_id, {"host": host, "reason": "fallback"}):
                queued.append(host)
        if queued:
            self.db.event(
                "upload",
                f"#{media_id} clean mirrors came up short, asking {', '.join(queued)}",
                level="warn",
                meta={"media_id": media_id, "hosts": queued},
            )
        return queued

    def upload_to_hosts(self, media_id: int, path: str | Path, *, only: list[str] | None = None) -> dict[str, str]:
        """Upload one local file now (used by the remote-worker completion path)."""
        out: dict[str, str] = {}
        media = self.db.media(media_id) or {"id": media_id}
        # A node that timed out and retried the same completion must not pay for
        # a second copy on every hoster: the old copies stay live and orphaned.
        held = {
            host
            for host, row in self.db.hosts_for(media_id).items()
            if (row or {}).get("status") in ("uploaded", "skipped")
        }
        for host in self.targets(only=only):
            if host in held:
                out[host] = "already there"
                continue
            client = self.clients()[host]
            if hosts.is_paused(self.settings, host):
                out[host] = "paused"
                continue
            extra: dict[str, Any] = {}
            if "remote_source" in inspect.signature(client.upload).parameters:
                extra["remote_source"] = self._pull_url(media_id, media, host)
            try:
                result = client.upload(path, title=_upload_title(media, path), **extra)
            except Exception as exc:
                hosts.note_failure(self.settings, host, exc)
                self.db.note_host(media_id, host, status="failed", error=str(exc))
                out[host] = f"failed: {exc}"
                continue
            hosts.note_success(self.settings, host)
            self._record_upload(media_id, host, result)
            out[host] = "ok"
        self._maybe_purge(media_id)
        return out

    def discard_mirror(self, media_id: int, host: str, remote_id: str, *, reason: str = "") -> None:
        """Delete a copy that finished uploading after the row was taken down.

        Curation removes rows while uploads are in flight, and an upload that
        lands afterwards would put the links back on the catalogue.
        """
        reason = reason or "curation removed it"
        client = self.clients().get(host)
        deleted = False
        try:
            if client is not None and remote_id:
                deleted = bool(client.delete(remote_id))
        except Exception as exc:
            self.db.event(
                "curation",
                f"#{media_id}: {host} copy {remote_id} could not be deleted ({errors.scrub(exc)})",
                level="warn",
                meta={"media_id": media_id, "host": host},
            )
        self.db.note_host(media_id, host, status="skipped", error=reason)
        self.db.event(
            "curation",
            f"#{media_id}: {host} copy dropped ({reason})"
            if deleted
            else f"#{media_id}: {host} copy {remote_id} may still be live",
            level="info" if deleted else "warn",
            meta={"media_id": media_id, "host": host, "remote_id": remote_id},
        )

    def _record_upload(self, media_id: int, host: str, result, *, unverified: bool = False) -> None:
        if (self.db.media(media_id) or {}).get("status") == "rejected":
            self.discard_mirror(media_id, host, str(getattr(result, "remote_id", "") or ""))
            return
        # An unconfirmed copy is recorded, not hidden: the hoster answered with
        # a code, and the sweep in hosts.verify_pending asks again later. The
        # note is what tells the dashboard the mirror is still on probation.
        self.db.set_host(
            media_id,
            host,
            remote_id=result.remote_id,
            url=result.url,
            embed=result.embed,
            page=result.page,
            thumb=result.thumb,
            status="uploaded",
            error="unverified" if unverified else "",
        )
        self.db.event(
            "upload",
            f"#{media_id} -> {host} {result.remote_id}",
            meta={"media_id": media_id, "host": host, "remote_id": result.remote_id},
        )

    def _inflight_bytes(self, job_id: int) -> int:
        """Bytes promised to downloads running somewhere else right now.

        Local workers hold a reservation for the same bytes, so counting their
        hints here as well made the pass refuse work on a half-empty disk: three
        2 GB rows read as 4 GB of promise each.
        """
        rows = self.db.query(
            "SELECT m.size FROM jobs j JOIN media m ON m.id = j.media_id "
            "WHERE j.kind = 'download' AND j.status = 'running' AND j.id != ? "
            "AND j.node != ?",
            (job_id, NODE_LOCAL),
        )
        return sum(int(row.get("size") or 0) for row in rows)

    def media_mirror_state(self, media_id: int) -> tuple[bool, dict[str, Any]]:
        """Is the row safe to purge?

        Every target must hold a verified copy. A hoster that is down, paused or
        over its size limit does not block the disk: once the minimum number of
        copies exists, the row is purged and the missing mirror is queued by the
        repair pass, which re-downloads from a live hoster later.
        """
        targets = self.targets()
        rows = self.db.hosts_for(media_id)
        held = [host for host in targets if rows.get(host, {}).get("status") in ("uploaded", "skipped")]
        if not targets:
            return False, rows
        if len(held) == len(targets):
            return True, rows
        # A fallback hoster's copy is a copy: Doodstream is never a target, so
        # counting only targets called a row with Streamtape and Doodstream one
        # copy short of the floor and kept its file for good, which is how
        # twenty gigabytes of finished films filled a twenty-five gigabyte disk.
        copies = sum(1 for row in rows.values() if (row or {}).get("status") == "uploaded")
        missing = [host for host in targets if host not in held]
        # A mirror that answered "failed", "dead" or "lost" is not going to
        # appear on its own; waiting for it kept the local file forever.
        excused = all(
            hosts.is_down(self.settings, host)
            or hosts.is_paused(self.settings, host)
            or rows.get(host, {}).get("status") in SETTLED_FAILURES
            for host in missing
        )
        floor = max(1, self.settings.int("min_mirror_copies"))
        return bool(excused and copies >= floor), rows

    def _mirror_upload_pending(self, media_id: int, rows: dict[str, Any]) -> bool:
        """Is a mirror that still needs a copy mid-upload right now?

        Purging then sends the row straight back to the download queue for a
        fresh copy of the whole film, which is what turned one slow UpVid upload
        into a download every ten minutes. The wait is bounded: once the disk is
        over its budget the file goes anyway and the repair pass takes over.
        """
        if self.storage.used_bytes() >= self.settings.budget_bytes():
            return False
        live = self.db.query(
            "SELECT payload FROM jobs WHERE kind = 'upload' AND media_id = ? "
            "AND status IN ('queued', 'running', 'deferred')",
            (media_id,),
        )
        wanted = {str(json.loads(row["payload"] or "{}").get("host") or "") for row in live}
        # A paused or dead hoster will not finish its upload by waiting, so its
        # job must not hold the local file.
        wanted = {
            host
            for host in wanted
            if host and not hosts.is_paused(self.settings, host) and not hosts.is_down(self.settings, host)
        }
        missing = {host for host, entry in rows.items() if (entry or {}).get("status") not in ("uploaded", "skipped")}
        return bool(wanted & missing)

    def _maybe_purge(self, media_id: int) -> None:
        if (self.db.media(media_id) or {}).get("status") == "rejected":
            return
        complete, rows = self.media_mirror_state(media_id)
        if complete and self._mirror_upload_pending(media_id, rows):
            self.db.mark_uploading(media_id)
            return
        if complete:
            self.db.update_media(media_id, status="uploaded", error="")
            media = self.db.media(media_id)
            if media and self.settings.bool("delete_after_upload") and media.get("local_path"):
                freed = self.storage.purge_media(media)
                self.db.event(
                    "purge",
                    f"#{media_id} purged after upload ({human(freed)})",
                    meta={"media_id": media_id, "bytes": freed},
                )
        else:
            self.db.mark_uploading(media_id)
            try:
                self._queue_fallback(media_id, rows)
            except Exception as exc:  # a full queue must not kill the worker
                self.db.event("upload", f"fallback check for #{media_id} failed: {exc}", level="warn")

    # ----------------------------------------------------------------- crawl

    def settle_local_files(self) -> dict[str, int]:
        """Finish rows whose live mirrors are complete but were left behind.

        A row is only settled by the upload that completes it, so a host that
        dies between two uploads (UpVid) used to strand its file on disk
        forever. Re-checking is what keeps the disk from filling up.
        """
        settled = 0
        dropped = 0
        rows = self.db.query(
            "SELECT id, local_path FROM media WHERE local_path != '' "
            "AND status IN ('downloaded', 'uploading') ORDER BY id"
        )
        for row in rows:
            media_id = int(row["id"])
            path = Path(row["local_path"])
            if not path.exists():
                self.db.update_media(media_id, local_path="", filename="", status="pending", error="local file lost")
                dropped += 1
                continue
            complete, _ = self.media_mirror_state(media_id)
            if complete:
                self._maybe_purge(media_id)
                settled += 1
        # A row can lose its path while its copies live on -- a crash between
        # the upload and the write, or a purge that cleared the path first. It
        # still has mirrors, so it belongs in the catalogue rather than sitting
        # half finished for ever with nothing left to do.
        for row in self.db.query(
            "SELECT id FROM media WHERE local_path = '' AND status IN ('downloaded', 'uploading') ORDER BY id"
        ):
            media_id = int(row["id"])
            complete, _ = self.media_mirror_state(media_id)
            if complete:
                self.db.update_media(media_id, status="uploaded", error="")
                settled += 1
        return {"settled": settled, "requeued": dropped}

    def crawl_once(self) -> CrawlResult | None:
        if not self._crawl_lock.acquire(blocking=False):
            return None
        try:
            sites = self.db.sites_due(self.settings.int("crawl_interval_minutes") * 60)
            if not sites:
                return None
            site = sites[0]
            return self.crawler.crawl_site(site)
        finally:
            self._crawl_lock.release()

    # --------------------------------------------------------------- monitor

    def monitor_tick(self) -> dict[str, Any]:
        interval = max(60, self.settings.int("auto_repair_minutes") * 60)
        if time.time() - self._last_probe_at < interval:
            return self._last_probe
        if not self._host_probe_lock.acquire(blocking=False):
            return self._last_probe
        try:
            host_clients = hosts.clients(self.settings)
            for key, client in host_clients.items():
                if not client.configured():
                    continue
                try:
                    probe = client.probe()
                except Exception as exc:
                    probe = {"ok": False, "detail": str(exc)}
                previous = self._last_probe.get(key, {})
                if previous.get("ok") != probe.get("ok"):
                    self.db.event(
                        "host",
                        f"{hosts.HOSTS[key].label}: {'ok' if probe.get('ok') else 'problem'} "
                        f"({probe.get('detail', '')})",
                        level="info" if probe.get("ok") else "warn",
                        meta={"host": key},
                    )
                self._last_probe[key] = probe
            self._last_probe_at = time.time()
            return self._last_probe
        finally:
            self._host_probe_lock.release()

    # ---------------------------------------------------------------- status

    def status(self) -> dict[str, Any]:
        counts = self.db.media_counts()
        return {
            "running": self.running,
            "started_at": self.started_at,
            "workers": self.worker_counts(),
            "local_workers_enabled": self.settings.bool("local_workers_enabled"),
            "sequential_mode": self.settings.bool("sequential_mode"),
            "storage": self.storage.overview(),
            "media": counts,
            "queues": self.db.job_counts(),
            "hosts": {
                key: {
                    "configured": client.configured(),
                    "paused": hosts.is_paused(self.settings, key),
                }
                for key, client in hosts.clients(self.settings).items()
            },
        }


def _best_title(downloaded: str | None, crawled: str) -> str:
    """Keep the crawled name when the downloader only echoed a blob id.

    An obfuscated HLS file makes yt-dlp return the 256-character file stem as
    its title, which is worse than the name the site already gave us.
    """
    candidate = html_page.clean_title(downloaded or "")
    if candidate and " " in candidate:
        return candidate
    if candidate and len(candidate) < 60:
        return candidate
    return html_page.clean_title(crawled or "") or candidate


def _quality(result: Any) -> dict[str, Any]:
    """Resolution/codec facts kept on the row so the site can label a stream."""
    return {
        key: value
        for key, value in {
            "width": getattr(result, "width", 0),
            "height": getattr(result, "height", 0),
            "vcodec": getattr(result, "vcodec", ""),
            "acodec": getattr(result, "acodec", ""),
            "method": getattr(result, "method", ""),
        }.items()
        if value
    }


def _direct_file(url: str) -> bool:
    """Is this a link to bytes rather than to a page or a playlist?"""
    path = url.split("?", 1)[0].lower()
    return path.endswith((".mp4", ".m4v", ".webm", ".mkv", ".mov"))


def _upload_title(media: dict[str, Any], path: str | Path) -> str:
    """A title every hoster accepts: Byse rejects anything under two characters."""
    title = str(media.get("title") or "").strip()
    if len(title) >= 2:
        return title
    stem = Path(str(path)).stem.strip()
    return stem if len(stem) >= 2 else "video"


CONTENT_REJECTIONS = (
    "not a video file",
    "invalid video",
    "unsupported video",
    "file type not allowed",
)


def _content_rejected(message: str) -> bool:
    lowered = message.lower()
    return any(needle in lowered for needle in CONTENT_REJECTIONS)


TRANSPORT_FLAKES = (
    "connection reset",
    "connection aborted",
    "connection refused",
    "remote end closed",
    "broken pipe",
    "timed out",
    "timeout",
    "temporary failure",
    "eof occurred",
)


def _transport_flake(message: str) -> bool:
    """Whether the error is the network dropping, not the file being wrong."""
    lowered = message.lower()
    return any(needle in lowered for needle in TRANSPORT_FLAKES)


def _payload(job: dict[str, Any]) -> dict[str, Any]:
    raw = job.get("payload") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def now_stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
