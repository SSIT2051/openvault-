"""Disk budget: admission checks, purge and ordered eviction."""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Db


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"


class Storage:
    def __init__(self, db: Db, settings: Settings, media_dir: str | Path):
        self.db = db
        self.settings = settings
        self.media_dir = Path(media_dir)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        # Bytes promised to downloads that have started but whose files are not
        # complete yet. Without it two workers both see free space, both start,
        # and the pair overshoots the budget by a whole file each.
        #
        # Each hold is kept under the key of the job that took it. A hold whose
        # job is gone can then be dropped by ``reap``: a plain counter leaked
        # one reservation whenever a thread died between taking it and entering
        # its ``finally``, and because the widest hold was remembered for ever,
        # a single leak refused every download with "a wide download owns the
        # disk" while the disk stood empty.
        self._holds: dict[str, tuple[int, float]] = {}
        self._reserve_lock = threading.RLock()

    def try_reserve(self, size: int, *, pending: int = 0, key: str = "") -> tuple[bool, str]:
        """Admit and hold in one step, so two workers cannot both pass the check."""
        with self._reserve_lock:
            admitted, reason = self.can_admit(size, pending=pending)
            if admitted:
                self._holds[key or f"anon-{time.time_ns()}"] = (max(0, int(size)), time.time())
            return admitted, reason

    def release(self, size: int | None = None, *, key: str = "") -> None:
        """Drop one hold: by key when given, else the oldest of that size."""
        with self._reserve_lock:
            if key:
                self._holds.pop(key, None)
                return
            if size is None:
                return
            for held_key, (held, _stamp) in sorted(self._holds.items(), key=lambda item: item[1][1]):
                if held == max(0, int(size)):
                    self._holds.pop(held_key, None)
                    return
            # No matching hold: the ledger is already short by this much, so
            # there is nothing to give back.

    def reap(self, active_keys: set[str] | None = None, *, max_age_seconds: int = 0) -> int:
        """Forget holds whose job no longer exists. Returns how many were dropped.

        Only ``download-`` holds are matched against ``active_keys``: those name
        a job row that can be asked about. A relay hold belongs to the pass that
        took it and has no job row, so it is retired by age alone.
        """
        with self._reserve_lock:
            dropped = 0
            now = time.time()
            for held_key, (_bytes, stamp) in list(self._holds.items()):
                job_gone = (
                    active_keys is not None
                    and held_key.startswith("download-")
                    and held_key not in active_keys
                )
                too_old = bool(max_age_seconds) and (now - stamp) > max_age_seconds
                if job_gone or too_old:
                    self._holds.pop(held_key, None)
                    dropped += 1
            return dropped

    def reserved_bytes(self) -> int:
        with self._reserve_lock:
            return sum(size for size, _stamp in self._holds.values())

    def reservation_floor(self) -> int:
        return int(self.settings.float("download_reserve_mb") * 1024 * 1024)

    def reservation_cap(self) -> int:
        """The most an unmeasured row may hold while it downloads.

        The estimate for a row the index never measured is the mean of its site,
        which on a site of full-length films is many gigabytes. Two of those
        reservations filled the budget and left seven download workers idle with
        the disk almost empty, so a guess is capped while a measured size is not.
        """
        cap = int(self.settings.float("reservation_cap_gb") * 1024 * 1024 * 1024)
        return max(cap, self.reservation_floor())

    # ----------------------------------------------------------------- basics

    def used_bytes(self) -> int:
        total = 0
        for root, _dirs, files in os.walk(self.media_dir):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    continue
        return total

    def disk(self) -> shutil._ntuple_diskusage:
        return shutil.disk_usage(self.media_dir)

    def free_bytes(self) -> int:
        return int(self.disk().free)

    def active_bytes(self) -> int:
        """Bytes held by files the pipeline still needs (downloaded, not yet mirrored)."""
        return int(
            self.db.scalar(
                "SELECT IFNULL(SUM(size), 0) FROM media WHERE local_path != '' "
                "AND status IN ('downloading','downloaded','uploading')",
                default=0,
            )
        )

    def capacity_bytes(self) -> int:
        return self.settings.capacity_bytes()

    def wide_bytes(self) -> int:
        """From here a download is a wide one and runs alone."""
        share = self.settings.float("wide_download_share")
        return int(self.capacity_bytes() * min(1.0, max(0.0, share)))

    def can_admit(self, size: int, *, pending: int = 0) -> tuple[bool, str]:
        """May a download of ``size`` bytes start, given ``pending`` reservations?

        The concurrency follows from the arithmetic instead of a worker count:
        three 20 MB rows fit at once, two 8 GiB rows do not, and an 18 GiB row
        only ever runs alone.
        """
        capacity = self.capacity_bytes()
        used = self.used_bytes() + max(0, pending) + self.reserved_bytes()
        wide = self.wide_bytes()
        if size > capacity:
            return False, f"{human(size)} is larger than the {human(capacity)} capacity"
        if self.reserved_bytes() > 0 and self._widest_running() >= wide:
            return False, "a wide download owns the disk"
        if size >= wide and self.reserved_bytes() > 0:
            return False, "a wide download needs the disk to itself"
        if used >= capacity:
            return False, f"storage capacity {human(capacity)} reached"
        if size > 0 and used + size > capacity:
            return False, f"storage capacity {human(capacity)} would be exceeded"
        free = self.free_bytes()
        if size > 0 and free - size < self.settings.min_free_bytes():
            return False, f"disk free space below min_free_gb ({human(free)} free)"
        return True, ""

    def _widest_running(self) -> int:
        """The largest reservation still outstanding, so a wide job can be seen."""
        with self._reserve_lock:
            return max((size for size, _stamp in self._holds.values()), default=0)

    # ----------------------------------------------------------------- action

    def path_for(self, media: dict[str, Any], suffix: str = ".mp4") -> Path:
        media_id = int(media["id"])
        return self.media_dir / f"{media_id:06d}{suffix}"

    def purge(self, path: str | Path | None) -> int:
        if not path:
            return 0
        target = Path(path)
        # Only ever delete inside the media directory. A local_path can arrive
        # from a restored bundle or a hand-edited row, and this method runs on a
        # timer with no operator watching: pointed at ov.db it would take the
        # catalogue with it.
        try:
            if not target.resolve().is_relative_to(self.media_dir.resolve()):
                return 0
        except OSError:
            return 0
        try:
            if not target.exists():
                return 0
            size = target.stat().st_size
            target.unlink()
            return size
        except OSError:
            return 0

    def purge_media(self, media: dict[str, Any]) -> int:
        freed = self.purge(media.get("local_path"))
        self.db.update_media(int(media["id"]), local_path="", filename="")
        return freed

    def purge_uploaded(self, limit: int = 100) -> tuple[int, int]:
        """Delete local files whose media is fully mirrored. Returns (files, bytes).

        A file an upload is still waiting for is skipped: deleting it sent the
        row back to the download queue for a source that is already dead. The
        ``uploading`` rows are in the list because a mirror that stopped
        answering leaves the row parked there with its file on disk, and on a
        small disk those strays were what filled the box.
        """
        busy = self.db.uploading_media_ids()
        rows = self.db.query(
            "SELECT id, local_path, size FROM media "
            "WHERE status IN ('uploaded','failed','uploading') "
            "AND local_path != '' ORDER BY id",
        )
        files = 0
        freed = 0
        for row in rows:
            if files >= int(limit):
                break
            if int(row["id"]) in busy:
                continue
            freed += self.purge(row["local_path"])
            self.db.update_media(int(row["id"]), local_path="", filename="")
            files += 1
        return files, freed

    def evict_to_fit(self, need_bytes: int) -> int:
        """Purge oldest uploaded files until ``need_bytes`` fits. Returns bytes freed."""
        freed = 0
        busy = self.db.uploading_media_ids()
        rows = self.db.query(
            "SELECT id, local_path, size FROM media WHERE local_path != '' "
            "AND status IN ('uploaded', 'uploading') ORDER BY id ASC"
        )
        for row in rows:
            if freed >= need_bytes:
                break
            if int(row["id"]) in busy:
                continue
            freed += self.purge(row["local_path"])
            self.db.update_media(int(row["id"]), local_path="", filename="")
        return freed

    def orphans(self, older_than_seconds: int = 3600) -> list[Path]:
        """Files on disk that no media row references."""
        known = {
            row["local_path"]
            for row in self.db.query("SELECT local_path FROM media WHERE local_path != ''")
        }
        now = time.time()
        out: list[Path] = []
        for path in self.media_dir.rglob("*"):
            if not path.is_file() or str(path) in known:
                continue
            residue = ".temp." in path.name or path.suffix in (".part", ".ytdl")
            try:
                age = now - path.stat().st_mtime
            except OSError:
                continue
            # A .part file that was written a moment ago is a download in
            # progress, not litter; only settle-residues past the ghost window
            # may be dropped, and never anything touched in the last 10 min.
            if residue:
                limit = max(600, self.settings.int("ghost_part_hours") * 3600)
            else:
                limit = max(600, older_than_seconds) if older_than_seconds < 600 else older_than_seconds
            if age >= limit:
                out.append(path)
        return out

    def overview(self) -> dict[str, Any]:
        disk = self.disk()
        used = self.used_bytes()
        return {
            "used_bytes": used,
            "used_human": human(used),
            "active_bytes": self.active_bytes(),
            "budget_bytes": self.settings.budget_bytes(),
            "capacity_human": human(self.capacity_bytes()),
            "budget_human": human(self.settings.budget_bytes()),
            "free_bytes": int(disk.free),
            "free_human": human(disk.free),
            "disk_total_human": human(disk.total),
            "used_pct": round(100 * used / disk.total, 1) if disk.total else 0,
            "max_file_human": human(self.settings.max_file_bytes()),
        }
