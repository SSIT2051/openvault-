"""Maintenance loop: queue bounds, purge, storage pressure, repair and sync."""

from __future__ import annotations

import threading
import time
from typing import Any

from . import backup, hosts
from .config import Settings
from .db import Db, utcnow
from .storage import human


class Maintenance:
    def __init__(self, db: Db, settings: Settings, storage, *, pipeline=None, cloud=None):
        self.db = db
        self.settings = settings
        self.storage = storage
        self.pipeline = pipeline
        self.cloud = cloud
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_repair = 0.0
        self._last_sync = 0.0
        self._last_backup = 0.0
        self.last_run: dict[str, Any] = {}

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="maintenance", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.last_run = self.tick()
            except Exception as exc:
                self.db.event("maintenance", f"Maintenance error: {exc}", level="error")
            self.stop_event.wait(max(15, self.settings.int("maintenance_interval_seconds")))

    # ------------------------------------------------------------------ pass

    def tick(self, *, force: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {"at": utcnow()}
        out["stale_jobs"] = self.db.reset_stale_jobs(self.settings.int("job_lease_seconds"))
        out["queued_downloads"] = self.refill_downloads()
        out["queued_uploads"] = self.refill_uploads()
        out["settled"] = self.settle_files()
        out["purged"] = self.purge_uploads()
        out["trimmed"] = self.db.trim_jobs("download", self.settings.int("max_download_queue"))
        out["orphans"] = self.clean_orphans()
        out["storage"] = self.storage_pressure()
        out["repair"] = self.repair(force=force)
        out["backup"] = self.backup()
        out["sync"] = self.sync(force=force)
        self.db.prune_events(5000)
        return out

    def backup(self) -> dict[str, Any]:
        """Hourly encrypted snapshot; the interval is enforced by backup.due()."""
        if self._last_backup and (time.time() - self._last_backup) < 300:
            return {"skipped": "recent"}
        if not backup.due(self.settings):
            return {"skipped": "not due"}
        self._last_backup = time.time()
        result = backup.run(self.db, self.settings)
        if result.get("error"):
            self.db.event("backup", result["error"], level="warn")
        return result

    # ---------------------------------------------------------------- refill

    def refill_downloads(self) -> int:
        limit = self.settings.int("max_download_queue")
        jobs = self.db.job_counts().get("download", {})
        capacity = limit - int(jobs.get("queued", 0))
        if capacity <= 0:
            return 0
        queued = 0
        for media in self.db.pending_media(capacity):
            if self.db.enqueue("download", int(media["id"])):
                queued += 1
        if queued:
            self.db.event("maintenance", f"Queued {queued} downloads", meta={"queued": queued})
        return queued

    def settle_files(self) -> dict[str, int]:
        if self.pipeline is None:
            return {"settled": 0, "requeued": 0}
        return self.pipeline.settle_local_files()

    def refill_uploads(self) -> int:
        """Recreate upload jobs lost across restarts for fully downloaded media."""
        targets = hosts.upload_targets(self.settings)
        if not targets:
            return 0
        if self.pipeline is None:
            return 0
        queued = 0
        for media in self.db.downloaded_without_upload_jobs(targets, 50):
            media_id = int(media["id"])
            path = media.get("local_path") or ""
            if not path:
                continue
            from pathlib import Path

            if not Path(path).exists():
                self.db.update_media(media_id, local_path="", status="pending", error="local file lost")
                continue
            queued += len(self.pipeline.queue_uploads(media_id))
        return queued

    # ----------------------------------------------------------------- purge

    def purge_uploads(self) -> dict[str, int]:
        if not self.settings.bool("delete_after_upload"):
            return {"files": 0, "bytes": 0}
        files, freed = self.storage.purge_uploaded(limit=50)
        if files:
            self.db.event("purge", f"Purged {files} files ({human(freed)})", meta={"bytes": freed})
        return {"files": files, "bytes": freed}

    def clean_orphans(self) -> int:
        freed = 0
        for path in self.storage.orphans(older_than_seconds=3600):
            freed += self.storage.purge(path)
        if freed:
            self.db.event("purge", f"Removed orphan files ({human(freed)})")
        return freed

    # --------------------------------------------------------------- storage

    def storage_pressure(self) -> dict[str, Any]:
        overview = self.storage.overview()
        budget = self.settings.budget_bytes()
        used = overview["used_bytes"]
        if used <= budget:
            return {"ok": True, **overview}
        freed = 0
        need = used - budget
        for _ in range(5):
            if need <= 0:
                break
            step = self.storage.evict_to_fit(need)
            freed += step
            remaining = self.storage.used_bytes()
            if step == 0 or remaining >= used:
                used = remaining
                break
            used = remaining
            need = used - budget
        overview = self.storage.overview()
        self.db.event(
            "storage",
            f"Over budget: freed {human(freed)}; {overview['used_human']}/{overview['budget_human']}",
            level="warn",
            meta={"freed": freed},
        )
        return {"ok": overview["used_bytes"] <= budget, "freed": freed, **overview}

    # ---------------------------------------------------------------- repair

    def repair(self, *, force: bool = False) -> dict[str, int]:
        interval = max(60, self.settings.int("auto_repair_minutes") * 60)
        if not force and time.time() - self._last_repair < interval:
            return {}
        self._last_repair = time.time()
        if not hosts.configured_hosts(self.settings):
            return {}
        queued = hosts.queue_repairs(self.db, self.settings)
        if any(queued.values()):
            self.db.event("host", f"Repair queued: {queued}", meta=queued)
        return queued

    # ------------------------------------------------------------------ sync

    def sync(self, *, force: bool = False) -> dict[str, Any]:
        if self.cloud is None or not self.cloud.configured():
            return {}
        interval = max(60, self.settings.int("sync_interval_minutes") * 60)
        if not force and time.time() - self._last_sync < interval:
            return {}
        self._last_sync = time.time()
        try:
            result = self.cloud.sync(self.db)
        except Exception as exc:
            self.db.event("sync", f"Cloud sync failed: {exc}", level="warn")
            return {"ok": False, "detail": str(exc)[:300]}
        if result.get("pushed"):
            self.db.event("sync", f"Synced {result['pushed']} rows to cloud", meta=result)
        return result
