"""Maintenance loop: queue bounds, purge, storage pressure, repair and sync."""

from __future__ import annotations

import json
import os
import re
import signal
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import backup, curate, errors, hosts, keeper, posters, sites, thumbs, vps
from . import page as html_page
from .config import Settings
from .db import Db, utcnow
from .storage import human

_DOWNLOAD_HELPERS = ("yt-dlp", "ffmpeg", "ffprobe")


def _minutes_ago(minutes: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=max(1, minutes))).isoformat(timespec="seconds")


def _proc_age_seconds(pid: int) -> float:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        started = float(stat.rsplit(")", 1)[1].split()[19])
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        return max(0.0, uptime - started / 100.0)
    except (OSError, ValueError, IndexError):
        return 0.0


def _stray_download_pids(older_than: float = 7200.0) -> list[int]:
    """Helper processes that no live job can be using."""
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="ignore")
        except OSError:
            continue
        if not any(name in cmdline for name in _DOWNLOAD_HELPERS):
            continue
        if _proc_age_seconds(pid) < older_than:
            continue
        found.append(pid)
    return found


def _pid_media_id(pid: int) -> int:
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="ignore")
    except OSError:
        return 0
    match = re.search(r"(\d{6})__", cmdline)
    return int(match.group(1)) if match else 0


LISTING_QUERY_KEYS = ("keyword", "search", "q", "query", "page", "sort", "order", "filter")
LISTING_PATHS = r"^/(?:category|categories|tag|tags|search|author|feed|random|best|popular|trending|top|new|pornstars|channels|models|albums|photos)(?:/|$)"


def _listing_url(url: str) -> bool:
    """Is this a browse page rather than one video?"""
    parsed = urlparse(url)
    path = parsed.path or "/"
    if path == "/" and not parsed.query:
        return True
    if re.search(r"/(?:page|p)/\d+/?$", path):
        return True
    if re.search(LISTING_PATHS, path):
        return True
    if re.search(r"/(?:search|results)(?:/|$)", path):
        return True
    keys = {key.lower() for key in parse_qs(parsed.query)}
    return bool(keys & set(LISTING_QUERY_KEYS))


class Maintenance:
    def __init__(self, db: Db, settings: Settings, storage, *, pipeline=None, cloud=None):
        self.db = db
        self.settings = settings
        self.storage = storage
        self.home = Path(storage.media_dir).parent
        self.pipeline = pipeline
        self.cloud = cloud
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_repair = 0.0
        self._last_sync = 0.0
        self._last_backup = 0.0
        self._last_dedupe = 0.0
        self._last_job_prune = 0.0
        self._last_writeoff = 0.0
        self._last_report = 0.0
        self._publishing = False
        self._last_curation = 0.0
        self._last_keeper = 0.0
        self._keeper_checked = False
        self.keeper_state: dict[str, Any] = {}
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

    def steps(self, *, force: bool = False) -> list[tuple[str, Any]]:
        """The pass, as named steps, in the order they run.

        Every step used to be a line of one long method, so the first one to
        raise took the rest of the pass with it: a hoster that refused to answer
        the mirror audit meant the repair, the backup and the sync never ran, and
        the failure looked like the whole loop being down. Each step now runs
        alone, and a failure is recorded against its own name.
        """
        return [
            ("stale_jobs", lambda: self.db.reset_stale_jobs(self.settings.int("job_lease_seconds"))),
            ("expired_jobs", lambda: self.db.expire_long_jobs(self.settings.int("max_job_minutes"))),
            # Two days of silence is enough: a node that has not claimed a job
            # since then is gone, and leaving it in the list read as a failure of
            # the one that is working.
            ("pruned_nodes", lambda: self.db.prune_nodes(days=2)),
            ("silent_nodes", self.node_silence),
            ("rescued_downloads", self.rescue_stale_downloads),
            ("adopted", self.adopt_stray_files),
            ("reaped_holds", self.reap_holds),
            ("queued_downloads", self.refill_downloads),
            ("queued_uploads", self.refill_uploads),
            ("settled", self.settle_files),
            ("stalled", self.reclaim_stale_uploads),
            ("purged", self.purge_uploads),
            ("trimmed", lambda: self.db.trim_jobs("download", self.settings.int("max_download_queue"))),
            ("stale_hosts", self.cancel_jobs_for_dead_hosts),
            ("thumbs", self.warm_thumbs),
            ("attributed", self.attribute_sites),
            ("orphans", self.clean_orphans),
            ("ghosts", self.reap_ghosts),
            ("invalid", self.drop_invalid_rows),
            ("deduped", self.dedupe),
            ("folded", self.dedupe_library),
            ("mirrors_checked", self.audit_mirrors),
            ("verified", lambda: hosts.verify_pending(self.db, self.settings)),
            ("posters", self.poster_backfill),
            ("posters_published", self.publish_posters),
            ("curation", self.curate),
            ("storage", self.storage_pressure),
            ("repair", lambda: self.repair(force=force)),
            ("backup", self.backup),
            ("keeper", self.check_keeper),
            ("sync", lambda: self.sync(force=force)),
            ("pruned_jobs", self.prune_jobs),
            ("report", self.hourly_report),
        ]

    def tick(self, *, force: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {"at": utcnow()}
        failed: dict[str, str] = {}
        for name, step in self.steps(force=force):
            try:
                out[name] = step()
            except Exception as exc:  # one broken step must not stop the pass
                failed[name] = str(exc)[:300]
                out[name] = None
                self.db.event("maintenance", f"step {name} failed: {exc}"[:300], level="error")
        out["failed"] = failed
        # Events are pruned last, outside the step list: it must not be the one
        # casualty of a step that fails every pass.
        try:
            self.db.prune_events(5000)
        except Exception as exc:
            failed["prune_events"] = str(exc)[:200]
        return out

    def reap_holds(self) -> int:
        """Drop disk holds whose job is no longer running.

        A hold is taken before a download starts and given back when it ends; a
        thread that died in between left the hold behind, and because the widest
        hold was remembered for ever, one leak refused every later download with
        "a wide download owns the disk" while the disk stood empty.
        """
        live = {
            f"download-{int(row['id'])}"
            for row in self.db.query("SELECT id FROM jobs WHERE kind = 'download' AND status = 'running'")
        }
        # A relay hold belongs to the rebalance pass, which has no job row, so it
        # is only ever dropped by age -- and a relay is bounded by its own
        # transfer timeouts, far inside this window.
        return self.storage.reap(live, max_age_seconds=max(4 * 3600, self.settings.int("job_lease_seconds")))

    def curate(self) -> dict[str, Any] | None:
        """Take down trailers and clips that are not porn, a batch at a time."""
        if not self.settings.bool("curation_enabled"):
            return None
        every = max(1, self.settings.int("curation_minutes")) * 60
        if time.time() - self._last_curation < every:
            return None
        self._last_curation = time.time()
        try:
            result = curate.sweep(self.db, self.settings, self.storage)
        except Exception as exc:
            self.db.event("curation", f"Curation pass failed: {exc}", level="warn")
            return None
        taken = len(result.get("short") or []) + len(result.get("not_porn") or [])
        if taken:
            verb = "Would take down" if result.get("dry_run") else "Took down"
            self.db.event(
                "curation",
                f"{verb} {taken} clips ({len(result['short'])} trailers, {len(result['not_porn'])} not porn)",
                meta={
                    "dry_run": result.get("dry_run"),
                    "ids": [row["id"] for row in (result.get("short") or []) + (result.get("not_porn") or [])][:40],
                },
            )
        return result

    def publish_posters(self) -> dict[str, Any] | None:
        """Copy the new poster frames to the CDN the site is served from.

        Runs in the background: wrangler takes seconds, and a card picture must
        never hold up a maintenance pass. ``due`` also spaces the runs out, so
        twenty new posters cost one deploy, not twenty.
        """
        if self._publishing or not posters.due(self.home, self.settings):
            return None
        self._publishing = True

        def run() -> None:
            try:
                result = posters.publish(self.home, self.settings)
            except Exception as exc:  # a deploy failure is not a pass failure
                result = {"ok": False, "error": str(exc)[:200]}
            finally:
                self._publishing = False
            level = "info" if result.get("ok") else "warn"
            self.db.event(
                "posters",
                f"Published {result.get('published', 0)} posters in {result.get('seconds', '?')}s"
                if result.get("ok")
                else f"Poster publish failed: {result.get('error', '')[:160]}",
                level=level,
            )

        threading.Thread(target=run, name="poster-publish", daemon=True).start()
        return {"queued": True}

    def poster_backfill(self) -> int:
        """Give a few published rows a real picture, from their own stream.

        The source sites publish black og:images often enough that the grid
        looks empty, and the file is already gone by the time anyone notices.
        A hoster's stream is readable with ffmpeg, so a few rows a pass get a
        poster; a cursor walks the library and wraps when it reaches the end.
        """
        limit = self.settings.int("poster_backfill_per_pass")
        if limit <= 0:
            return 0
        cursor = self.settings.int("poster_cursor") or 10**9
        made = 0
        for _ in range(2):
            rows = self.db.query(
                "SELECT m.* FROM media m WHERE m.id < ? AND m.status IN ('uploaded','purged') "
                "AND EXISTS (SELECT 1 FROM media_hosts h WHERE h.media_id = m.id "
                "   AND h.status = 'uploaded' AND h.remote_id != '') "
                "ORDER BY m.id DESC LIMIT ?",
                (cursor, limit * 3),
            )
            if not rows:
                cursor = 10**9
                continue
            clients = hosts.clients(self.settings)
            for row in rows:
                media_id = int(row["id"])
                cursor = media_id
                if made >= limit:
                    break
                if thumbs.poster_path(self.home, media_id).exists():
                    continue
                for url in hosts.mirror_sources(self.db, self.settings, row, clients):
                    if thumbs.generate(self.home, media_id, url, duration=float(row.get("duration") or 0)):
                        made += 1
                        break
            break
        self.settings.set_many({"poster_cursor": cursor})
        if made:
            self.db.event("thumb", f"Grabbed {made} poster(s) from the mirrors", meta={"made": made})
        return made

    def warm_thumbs(self) -> dict[str, int]:
        """Keep a card picture on disk for the rows a visitor will ask for first.

        The edge serves pictures from its own cache, but a cold key falls back
        to the origin, and the origin used to answer by fetching the source site
        inside the request. Filling the disk in the background keeps the first
        page view fast; a growing library is warmed newest first.
        """
        if not self.settings.bool("thumb_warm_enabled"):
            return {"fetched": 0, "skipped": 0}
        budget = max(5.0, self.settings.float("thumb_warm_seconds"))
        started = time.time()
        fetched = skipped = 0
        rows = self.db.query(
            "SELECT id, thumb_url FROM media WHERE status IN ('uploaded', 'purged') "
            "AND thumb_url != '' ORDER BY id DESC LIMIT ?",
            (max(1, self.settings.int("thumb_warm_rows")),),
        )
        for row in rows:
            if time.time() - started > budget:
                break
            if thumbs.poster_path(self.home, int(row["id"])).exists():
                continue
            if thumbs.ensure(self.home, row) is None:
                skipped += 1
                continue
            fetched += 1
        if fetched or skipped:
            self.db.event(
                "thumb",
                f"Warmed {fetched} card picture(s), {skipped} unavailable",
                meta={"fetched": fetched, "skipped": skipped},
            )
        return {"fetched": fetched, "skipped": skipped}

    def prune_jobs(self) -> int:
        """Drop old finished jobs so failures cannot pile up in the queue view."""
        if time.time() - self._last_job_prune < 3600:
            return 0
        self._last_job_prune = time.time()
        return self.db.prune_jobs(self.settings.int("jobs_keep"))

    def cancel_jobs_for_dead_hosts(self) -> int:
        """Drop upload jobs for a hoster that is not a target any more.

        UpVid stayed in the queue after it went down, so every pass spent a
        slot on a connection that could never succeed.
        """
        # A hoster that is merely paused for a rate limit, or down for a while,
        # is still a target: its jobs wait. Only a key that has been removed (or
        # a slot that no longer exists) makes the work pointless. Judging by
        # `upload_targets` failed 74 good uploads in one afternoon because Byse
        # was unreachable for ten minutes at a time.
        clients = hosts.clients(self.settings)
        configured = set(hosts.configured_hosts(self.settings, clients))
        targets = set(hosts.mirror_hosts(self.settings)) | set(hosts.FALLBACK_HOSTS) | set(hosts.PUBLIC_SLOTS.values())
        cancelled = 0
        for job in self.db.query(
            "SELECT id, payload FROM jobs WHERE kind = 'upload' AND status IN ('queued', 'running')"
        ):
            try:
                host = (json.loads(job.get("payload") or "{}") or {}).get("host") or ""
            except json.JSONDecodeError:
                host = ""
            if host and (host not in targets or host not in configured):
                self.db.job_fail(int(job["id"]), f"{host} is not a target any more", retry=False)
                cancelled += 1
        if cancelled:
            self.db.event("maintenance", f"Cancelled {cancelled} jobs for dead hosters", meta={"cancelled": cancelled})
        return cancelled

    def check_keeper(self) -> dict[str, Any]:
        """Make sure the cron keeper still recognises this box.

        The keeper is outside the sandbox on purpose, which also means it cannot
        report its own refusal to the sandbox: it is the thing that is supposed
        to wake us. So the check runs from here instead, and a refusal is
        repaired rather than only logged. A failure is recorded once per change
        of state, not once per pass, or five thousand events would bury it.
        """
        interval = max(60, self.settings.int("keeper_check_minutes") * 60)
        # While the keeper is refusing us every minute matters, so a failure is
        # retried sooner than the healthy interval.
        if self._keeper_checked and not (self.keeper_state or {}).get("ok"):
            interval = min(interval, 120)
        if self._last_keeper and (time.time() - self._last_keeper) < interval:
            return {"skipped": "recent"}
        self._last_keeper = time.time()
        keeper.remember(self.home)
        before = bool((self.keeper_state or {}).get("ok"))
        known = self._keeper_checked
        result = keeper.ensure(self.settings, self.home)
        self.keeper_state = result
        self._keeper_checked = True
        after = bool(result.get("ok"))
        # Always say where the first check of this process landed: a keeper that
        # was already refusing us when the box came up is exactly the case this
        # exists for, and it is not a change of state.
        if after != before or not known:
            if after:
                how = "Re-pushed this box's key to the edge keeper"
                self.db.event("keepalive", how if result.get("rekeyed") else "Edge keeper is answering", meta=result.get("body"))
            else:
                reason = result.get("error") or result.get("rekey_error") or str(result.get("body"))[:200]
                self.db.event("keepalive", f"Edge keeper cannot wake this box: {reason}"[:300], level="error")
        return result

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

    # --------------------------------------------------------------- presets

    PRESETS: tuple[dict[str, str], ...] = (
        {
            "id": "resume",
            "title": "Clear pauses",
            "detail": "Unpause every hoster and the pipeline. Nothing is deleted.",
        },
        {
            "id": "retry_failed",
            "title": "Retry failures",
            "detail": "Put up to 40 failed download and upload jobs back in the queue.",
        },
        {
            "id": "refill",
            "title": "Refill queues",
            "detail": "Top up downloads and uploads from the work the audit can see.",
        },
        {
            "id": "backfill",
            "title": "Backfill mirrors",
            "detail": "Queue up to 25 smallest rows that miss a mirror.",
        },
        {
            "id": "settle",
            "title": "Settle and free disk",
            "detail": "Finish rows whose mirrors are complete, then purge uploaded files.",
        },
        {
            "id": "curate",
            "title": "Take down off-list clips",
            "detail": "Judge up to 40 unread titles and remove trailers and clips that are not porn.",
        },
        {
            "id": "restore_rejected",
            "title": "Undo takedowns",
            "detail": "Put the 10 newest takedowns back in the download queue.",
        },
        {
            "id": "recheck",
            "title": "Recheck playback",
            "detail": "Probe the newest 20 published rows and mark dead copies.",
        },
    )

    def presets(self) -> list[dict[str, Any]]:
        """The repair buttons, with the last time each one ran."""
        last = self._stored_json("preset_runs")
        return [{**preset, "last_run": str(last.get(preset["id"]) or "")} for preset in self.PRESETS]

    def run_preset(self, name: str) -> dict[str, Any]:
        """One bounded, idempotent repair. Never raises, never deletes rows."""
        if name not in {preset["id"] for preset in self.PRESETS}:
            return {"ok": False, "error": f"unknown preset {name}"}
        try:
            result = self._preset(name)
        except Exception as exc:  # a repair must not take the server down
            self.db.event("maintenance", f"Preset {name} failed: {exc}", level="warn")
            return {"ok": False, "error": str(exc)[:200]}
        stamp = utcnow()
        last = self._stored_json("preset_runs")
        last[name] = stamp
        self.settings.set("preset_runs", json.dumps(last))
        self.db.event("maintenance", f"Repair preset {name} ran", meta={"preset": name, **result})
        return {"ok": True, "preset": name, "at": stamp, **result}

    def _preset(self, name: str) -> dict[str, Any]:
        if name == "resume":
            cleared = 0
            for host in hosts.HOSTS:
                key = f"{host}_pause_until"
                if self.settings.str(key):
                    self.settings.set(key, "")
                    cleared += 1
            paused = self.settings.bool("pipeline_paused")
            if paused:
                self.settings.set("pipeline_paused", "0")
            return {"unpaused_hosts": cleared, "pipeline_resumed": paused}
        if name == "retry_failed":
            requeued = self.db.requeue_failed(limit=40)
            return {"requeued": requeued}
        if name == "refill":
            downloads = self.refill_downloads()
            uploads = self.refill_uploads()
            return {"downloads": downloads, "uploads": uploads}
        if name == "backfill":
            queued = hosts.queue_repairs(self.db, self.settings, limit=25)
            return {"queued": queued}
        if name == "settle":
            settled = self.settle_files()
            purged = self.purge_uploads()
            return {"settled": settled, "purged": purged}
        if name == "curate":
            result = curate.sweep(self.db, self.settings, self.storage, limit=40)
            return {
                "trailers": len(result.get("short") or []),
                "not_porn": len(result.get("not_porn") or []),
                "dry_run": result.get("dry_run"),
            }
        if name == "restore_rejected":
            newest = [row["id"] for row in curate.restorable(self.db, limit=10)]
            return {"restored": sum(1 for media_id in newest if curate.restore(self.db, media_id))}
        if name == "recheck":
            checked = self.audit_mirrors()
            return {"checked": checked}
        return {}

    def hourly_report(self, *, force: bool = False) -> dict[str, Any]:
        """An A-to-Z report of the whole pipeline, at most once an hour.

        It reads numbers the app already has, asks the advisor for a short
        explanation when a key is set, and stores both. Nothing it does can
        change the pipeline: the report only recommends presets.
        """
        if not force and time.time() - self._last_report < 3600:
            return {"skipped": "recent"}
        self._last_report = time.time()
        snapshot = self.snapshot()
        advisor = getattr(self.pipeline, "advisor", None)
        written = None
        if advisor is not None:
            try:
                written = advisor.summary(snapshot, actions=[p["id"] for p in self.PRESETS])
            except Exception as exc:  # the report is never worth an outage
                self.db.event("ai", f"report failed: {exc}", level="warn")
        report = {
            "at": utcnow(),
            "summary": (written or {}).get("summary") or self._plain_report(snapshot),
            "actions": (written or {}).get("actions") or self._suggest(snapshot),
            "source": (written or {}).get("source") or "numbers",
            "snapshot": snapshot,
        }
        self.settings.set("ai_report", json.dumps(report, ensure_ascii=False))
        self.db.event("maintenance", "Hourly report ready", meta={"source": report["source"]})
        return {"ok": True, "source": report["source"]}

    def _stored_json(self, key: str) -> dict[str, Any]:
        try:
            value = json.loads(self.settings.str(key) or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def snapshot(self) -> dict[str, Any]:
        """The numbers the report is written from."""
        jobs = self.db.job_counts()
        storage = self.storage.overview()
        nodes = self.db.nodes()
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 3600))
        seen: dict[str, int] = {}
        for row in self.db.query(
            "SELECT message FROM events WHERE level IN ('warn', 'error') AND ts >= ? ORDER BY id DESC LIMIT 200",
            (since,),
        ):
            key = errors.first_line(str(row.get("message") or ""))[:90]
            if key:
                seen[key] = seen.get(key, 0) + 1
        top = sorted(seen.items(), key=lambda item: -item[1])[:6]
        recent: dict[str, int] = {}
        for row in self.db.query(
            "SELECT kind, COUNT(*) AS n FROM jobs WHERE status = 'failed' "
            "AND updated_at >= datetime('now', '-1 hour') GROUP BY kind"
        ):
            recent[str(row["kind"])] = int(row["n"] or 0)
        return {
            "queues": dict(jobs),
            # The queue totals are cumulative, so a month of old failures hides
            # what broke this hour: this is the number the report must read.
            "failed_last_hour": recent,
            "storage": {
                "used": storage["used_human"],
                "budget": storage["budget_human"],
                "used_pct": storage["used_pct"],
            },
            "hosters": {
                host: {
                    "configured": bool(hosts.clients(self.settings)[host].configured()),
                    "paused": hosts.is_paused(self.settings, host),
                    "down": hosts.is_down(self.settings, host),
                }
                for host in hosts.HOSTS
            },
            "nodes": [
                {
                    "name": node.get("name"),
                    "kind": node.get("kind"),
                    "last_seen": node.get("last_seen"),
                }
                for node in nodes
            ][:6],
            "errors": [{"what": what, "count": count} for what, count in top],
            "media": self.db.media_counts(),
            # Whether anything outside this box can still wake it. The snapshot
            # is what the dashboard and the hourly report read, so this is where
            # a keeper that has stopped recognising us becomes visible.
            "keeper": {
                "ok": bool((self.keeper_state or {}).get("ok")),
                "checked": bool(self._keeper_checked),
                "at": (self.keeper_state or {}).get("at") or "",
            },
        }

    def _plain_report(self, snapshot: dict[str, Any]) -> str:
        """The report without a model: the same numbers in plain sentences."""
        queues = snapshot.get("queues") or {}
        queued = sum(int((queues.get(kind) or {}).get("queued", 0)) for kind in ("download", "upload"))
        running = sum(int((queues.get(kind) or {}).get("running", 0)) for kind in ("download", "upload"))
        down = [name for name, state in (snapshot.get("hosters") or {}).items() if state.get("down")]
        paused = [name for name, state in (snapshot.get("hosters") or {}).items() if state.get("paused")]
        storage = snapshot.get("storage") or {}
        broke = snapshot.get("failed_last_hour") or {}
        broke_now = sum(int(count) for count in broke.values())
        parts = [
            f"A) {running} job(s) running and {queued} waiting; {broke_now} failed in the last hour. "
            f"Storage is {storage.get('used')} of {storage.get('budget')} "
            f"({storage.get('used_pct')}%)."
        ]
        broken = []
        if down:
            broken.append(f"down: {', '.join(down)}")
        if paused:
            broken.append(f"paused: {', '.join(paused)}")
        if snapshot.get("errors"):
            top = snapshot["errors"][0]
            broken.append(f"most common error: {top['what']} ({top['count']}x)")
        parts.append("B) " + ("; ".join(broken) if broken else "no hoster is down or paused."))
        advice = "C) Nothing needs a repair right now." if not broken else "C) Run the suggested repair."
        parts.append(advice)
        return " ".join(parts)

    def _suggest(self, snapshot: dict[str, Any]) -> list[str]:
        """The presets that fit the snapshot, best first."""
        picks: list[str] = []
        hosters = snapshot.get("hosters") or {}
        if any(state.get("down") or state.get("paused") for state in hosters.values()):
            picks.append("resume")
        if snapshot.get("errors"):
            picks.append("retry_failed")
        storage = snapshot.get("storage") or {}
        if float(storage.get("used_pct") or 0) >= 80:
            picks.append("settle")
        picks.append("refill")
        return picks[:3]

    # ---------------------------------------------------------------- refill

    def rescue_stale_downloads(self) -> int:
        """Return rows whose download worker vanished to the pending pool."""
        rows = self.db.orphaned_downloads(max(20, self.settings.int("max_download_queue") * 4))
        for media in rows:
            self.db.set_status(int(media["id"]), "pending", "")
        if rows:
            self.db.event(
                "maintenance",
                f"Released {len(rows)} stuck downloads",
                level="warn",
                meta={"media_ids": [int(media["id"]) for media in rows][:50]},
            )
        return len(rows)

    def refill_downloads(self) -> int:
        """Keep the download queue topped up with work that can actually start.

        A job waiting out a backoff is not using a download slot: counting it
        let two items that were deferred for hours hold the whole queue, so the
        pipeline crawled, queued nothing new and looked idle. Deferred jobs are
        still bounded, just by their own larger allowance.
        """
        queued = self.db.queue_downloads(self.settings.int("max_download_queue"), wide_bytes=self.storage.wide_bytes())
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
            if not Path(path).exists():
                self.db.update_media(media_id, local_path="", status="pending", error="local file lost")
                continue
            queued += len(self.pipeline.queue_uploads(media_id))
        return queued

    def reclaim_stale_uploads(self) -> dict[str, int]:
        """Move uploads that stopped moving back into the queue, or give up.

        A hoster that accepts the connection and then stalls leaves a row in
        ``uploading`` for ever; the file stays on disk, the budget fills up and
        the download side stops admitting new work. Retry a couple of times,
        then fail the row so the purge step can take the bytes back.
        """
        minutes = self.settings.int("upload_stale_minutes")
        if minutes <= 0:
            return {"requeued": 0, "failed": 0}
        attempts_allowed = max(1, self.settings.int("upload_max_attempts"))
        stale = self.db.query(
            "SELECT id, status FROM media WHERE status = 'uploading' AND updated_at != '' AND updated_at < ?",
            (_minutes_ago(minutes),),
        )
        requeued = failed = 0
        for row in stale:
            media_id = int(row["id"])
            # A retry reuses the job row, so the count of rows understates how
            # many times the hoster has already said no.
            attempts = max(
                int(
                    self.db.scalar(
                        "SELECT COUNT(*) FROM jobs WHERE kind = 'upload' AND media_id = ?",
                        (media_id,),
                        default=0,
                    )
                ),
                int(
                    self.db.scalar(
                        "SELECT IFNULL(MAX(attempts), 0) FROM jobs WHERE kind = 'upload' AND media_id = ?",
                        (media_id,),
                        default=0,
                    )
                ),
            )
            if attempts < attempts_allowed:
                self.db.update_media(media_id, status="downloaded", error="")
                requeued += 1
            else:
                self.db.update_media(
                    media_id,
                    status="failed",
                    error=f"upload stalled after {attempts} attempts",
                )
                self.db.job_fail_pending(media_id, f"upload stalled after {attempts} attempts")
                failed += 1
        if requeued or failed:
            self.db.event(
                "upload",
                f"Stalled uploads: {requeued} requeued, {failed} failed",
                level="warn",
                meta={"requeued": requeued, "failed": failed},
            )
        return {"requeued": requeued, "failed": failed}

    # ----------------------------------------------------------------- purge

    def node_silence(self) -> list[str]:
        """Name the nodes that stopped checking in, once an hour each.

        A node that dies takes its half of the throughput with it and nothing
        else notices: the queue simply moves slower. One line per hour keeps it
        visible without filling the event log.
        """
        minutes = self.settings.int("node_silent_minutes")
        if minutes <= 0:
            return []
        silent = []
        for node in vps.nodes_report(self.db)["remote"]:
            age = node.get("age_seconds")
            if age is None or age < minutes * 60:
                continue
            name = str(node["name"])
            said = self.settings.str(f"node_silent_{name}")
            if said and _minutes_ago(minutes) < said:
                continue
            self.settings.set(f"node_silent_{name}", utcnow())
            silent.append(name)
            self.db.event(
                "nodes",
                f"node {name} has not checked in for {age // 60} minutes",
                level="warn",
                meta={"node": name, "age_seconds": age},
            )
        return silent

    def purge_uploads(self) -> dict[str, int]:
        if not self.settings.bool("delete_after_upload"):
            return {"files": 0, "bytes": 0}
        files, freed = self.storage.purge_uploaded(limit=50)
        if files:
            self.db.event("purge", f"Purged {files} files ({human(freed)})", meta={"bytes": freed})
        return {"files": files, "bytes": freed}

    def adopt_stray_files(self) -> int:
        """Take back a complete file whose row lost its path.

        A restart in the middle of a download leaves the finished bytes on
        disk with no `local_path`, and cleanup would delete an hour of transfer;
        a file named after its row that probes as a real video is that row's.
        """
        from .download import probe_video

        running = {
            int(row["media_id"])
            for row in self.db.query("SELECT media_id FROM jobs WHERE kind = 'download' AND status = 'running'")
            if row.get("media_id")
        }
        adopted = 0
        for path in self.storage.media_dir.glob("*__*"):
            if ".part" in path.name or path.suffix != ".mp4":
                continue
            try:
                media_id = int(path.name.split("__")[0])
                size = path.stat().st_size
            except (OSError, ValueError):
                continue
            if media_id in running or size < 1024 * 1024:
                continue
            row = self.db.one("SELECT local_path, status FROM media WHERE id = ?", (media_id,))
            if not row or row.get("local_path") or row.get("status") in ("downloaded", "uploading"):
                continue
            probe = probe_video(path)
            if not probe.get("ok") or float(probe.get("duration") or 0) < 60:
                continue
            self.db.update_media(
                media_id,
                local_path=str(path),
                size=size,
                duration=probe["duration"],
                status="downloaded",
                error="",
            )
            adopted += 1
        if adopted:
            self.db.event(
                "maintenance", f"Recovered {adopted} finished download(s) from disk", meta={"adopted": adopted}
            )
        return adopted

    def attribute_sites(self) -> int:
        """Give rows imported without a site the site that owns their URL.

        Those rows are what the per-site concurrency cap cannot see, so a host
        with a broken player kept filling every download slot.
        """
        cur = self.db.execute(
            "UPDATE media SET site_id = ("
            "  SELECT s.id FROM sites s WHERE media.page_url LIKE rtrim(s.url, '/') || '%'"
            "  ORDER BY length(s.url) DESC LIMIT 1) "
            "WHERE site_id IS NULL AND EXISTS ("
            "  SELECT 1 FROM sites s WHERE media.page_url LIKE rtrim(s.url, '/') || '%')"
        )
        return int(cur.rowcount or 0)

    def clean_orphans(self) -> int:
        freed = 0
        for path in self.storage.orphans(older_than_seconds=3600):
            freed += self.storage.purge(path)
        if freed:
            self.db.event("purge", f"Removed orphan files ({human(freed)})")
        return freed

    def reap_ghosts(self) -> dict[str, int]:
        """Kill download helpers nobody is waiting for and drop their leftovers.

        A crash leaves yt-dlp/ffmpeg running against a dead job, plus .part
        files that will never be finished; both keep eating the disk and CPU.
        """
        running = {
            int(row["media_id"])
            for row in self.db.query("SELECT media_id FROM jobs WHERE kind = 'download' AND status = 'running'")
            if row.get("media_id")
        }
        killed = 0
        for pid in _stray_download_pids():
            media_id = _pid_media_id(pid)
            if media_id and media_id in running:
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                killed += 1
            except OSError:
                pass
        freed = 0
        long_cutoff = time.time() - self.settings.int("ghost_part_hours") * 3600
        # Nobody is writing a part file whose row has no file and no running
        # job, so a short grace is enough; otherwise fragments of failed
        # downloads hold the storage budget for hours.
        idle_cutoff = time.time() - 900
        leftovers = list(self.storage.media_dir.glob("*.part")) + list(self.storage.media_dir.glob("*.ytdl"))
        for path in leftovers:
            try:
                media_id = int(path.name.split("__")[0].split(".")[0] or 0)
                mtime = path.stat().st_mtime
            except (OSError, ValueError):
                continue
            if media_id in running:
                continue
            row = self.db.one("SELECT local_path FROM media WHERE id = ?", (media_id,))
            idle = not (row and row.get("local_path"))
            if mtime > (idle_cutoff if idle else long_cutoff):
                continue
            freed += self.storage.purge(path)
        if killed or freed:
            self.db.event(
                "maintenance",
                f"Reaped {killed} stray download process(es), freed {human(freed)}",
                level="warn",
                meta={"killed": killed, "bytes": freed},
            )
        return {"killed": killed, "bytes": freed}

    def drop_invalid_rows(self) -> int:
        """Retire rows that point at a listing page instead of a video.

        A crawl that saves the site root or a /page/2/ index has nothing to
        download, and the queue otherwise keeps retrying it forever.
        """
        dropped = 0
        for row in self.db.query(
            "SELECT id, local_path, page_url FROM media WHERE status NOT IN "
            "('purged', 'invalid', 'uploaded') AND page_url != '' "
            "AND id NOT IN (SELECT media_id FROM media_hosts "
            "WHERE status IN ('uploaded', 'skipped'))"
        ):
            if not _listing_url(row["page_url"]):
                continue
            media_id = int(row["id"])
            if row.get("local_path"):
                self.storage.purge(row["local_path"])
            self.db.update_media(
                media_id,
                status="invalid",
                local_path="",
                filename="",
                error="listing page, not a video",
            )
            self.db.job_fail_pending(media_id, "listing page, not a video")
            dropped += 1
        if dropped:
            self.db.event("maintenance", f"Retired {dropped} listing rows", meta={"dropped": dropped})
        return dropped

    def dedupe(self, *, force: bool = False) -> int:
        """Fold the rows a tracking token turned into separate videos."""
        interval = max(300, self.settings.int("dedupe_minutes") * 60)
        if not force and time.time() - self._last_dedupe < interval:
            return 0
        self._last_dedupe = time.time()
        strips: list[tuple[str, list[str]]] = []
        for site in self.db.query("SELECT url, config FROM sites WHERE enabled = 1"):
            config = site.get("config") or "{}"
            try:
                data = json.loads(config) if isinstance(config, str) else (config or {})
            except json.JSONDecodeError:
                continue
            strip = data.get("strip_query") or []
            if strip:
                strips.append((html_page.canonical_host(str(site.get("url") or "")), list(strip)))

        def canonical(url: str) -> str:
            host = html_page.canonical_host(url)
            for site_host, strip in strips:
                if site_host and site_host in host:
                    return sites.clean_url(url, strip)
            return url

        folded = self.db.dedupe_media(canonical)
        if folded:
            self.db.event("maintenance", f"Folded {folded} duplicate rows", meta={"folded": folded})
        return folded

    def dedupe_library(self, limit: int = 0) -> int:
        """Fold rows that are the same file under two ids, hoster copies included.

        A re-crawl with a different page URL slips past the download-time twin
        check, and then both rows get their own three copies on the hosters.
        """
        if not self.settings.bool("duplicate_cleanup"):
            return 0
        pairs = self.db.query(
            "SELECT a.id AS keep_id, b.id AS drop_id "
            "FROM media a JOIN media b ON b.title = a.title AND b.size = a.size "
            "WHERE a.id < b.id AND a.size > 0 AND a.title != '' "
            "AND a.status IN ('uploaded', 'purged') AND b.status IN ('uploaded', 'purged') "
            "ORDER BY a.id LIMIT ?",
            (int(limit or self.settings.int("duplicate_fold_limit")),),
        )
        folded = 0
        for pair in pairs:
            keep_id = int(pair["keep_id"])
            drop_id = int(pair["drop_id"])
            left = self._fold_row(keep_id, drop_id)
            folded += 1
            if left:
                self.db.event(
                    "maintenance",
                    f"Folded #{drop_id} into #{keep_id}, but {', '.join(left)} kept the copy",
                    level="warn",
                    meta={"drop": drop_id, "keep": keep_id, "hosts": left},
                )
        return folded

    def _fold_row(self, keep_id: int, drop_id: int) -> list[str]:
        """Hand the duplicate's unique mirrors to the kept row, then delete the rest.

        Keeping the lowest id alone would cost mirrors: the row that goes may be
        the one holding the only Streamtape copy of the file.
        """
        kept = self.db.hosts_for(keep_id) or {}
        clients = hosts.clients(self.settings)
        leftover: list[str] = []
        for host, row in (self.db.hosts_for(drop_id) or {}).items():
            if host not in kept and str(row.get("status") or "") == "uploaded":
                self.db.set_host(
                    keep_id,
                    host,
                    remote_id=str(row.get("remote_id") or ""),
                    url=str(row.get("url") or ""),
                    embed=str(row.get("embed") or ""),
                    page=str(row.get("page") or ""),
                    thumb=str(row.get("thumb") or ""),
                    status=str(row.get("status") or "uploaded"),
                    error=str(row.get("error") or ""),
                )
                self.db.clear_host(drop_id, host)
                continue
            if not self._delete_remote_copy(host, str(row.get("remote_id") or ""), drop_id, clients):
                leftover.append(host)
                continue
            self.db.clear_host(drop_id, host)
        local = str((self.db.media(drop_id) or {}).get("local_path") or "")
        if local:
            Path(local).unlink(missing_ok=True)
            self.db.update_media(drop_id, local_path="")
        note = f"same file as #{keep_id}"
        if leftover:
            note += f"; copy still on {', '.join(leftover)}"
        self.db.set_status(drop_id, "duplicate", note)
        self.db.event(
            "maintenance",
            f"Folded #{drop_id} into #{keep_id}: same file",
            meta={"drop": drop_id, "keep": keep_id},
        )
        return leftover

    def _delete_remote_copy(self, host: str, remote_id: str, media_id: int, clients: dict) -> bool:
        """True when the copy is gone from the hoster, or another row needs it."""
        if not remote_id:
            return True
        shared = self.db.one(
            "SELECT 1 AS hit FROM media_hosts WHERE host = ? AND remote_id = ? AND media_id != ?",
            (host, remote_id, media_id),
        )
        if shared:
            return True
        client = clients.get(host)
        if client is None:
            return False
        try:
            return bool(client.delete(remote_id))
        except Exception as exc:
            self.db.event("purge", f"{host}: delete {remote_id} failed ({str(exc)[:90]})", level="warn")
            return False

    def audit_mirrors(self) -> int:
        """Check a few published copies and retire the ones the hoster lost.

        Only a handful per pass: every probe costs a request against a hoster
        that rate-limits, and a copy that died stays dead until it is noticed.
        """
        budget = max(0, self.settings.int("mirror_audit_per_pass"))
        if not budget:
            return 0
        where = (
            "status = 'uploaded' AND remote_id != '' AND host IN ('streamtape', 'byse') "
            "AND (media_id > ? OR (media_id = ? AND host > ?))"
        )
        cursor_id = self.settings.int("mirror_audit_cursor")
        cursor_host = self.settings.str("mirror_audit_cursor_host")
        rows = self.db.query(
            f"SELECT media_id, host, remote_id FROM media_hosts WHERE {where} ORDER BY media_id, host LIMIT ?",
            (cursor_id, cursor_id, cursor_host, budget),
        )
        if not rows:
            # Wrapped around: start again from the first published copy.
            rows = self.db.query(
                "SELECT media_id, host, remote_id FROM media_hosts "
                "WHERE status = 'uploaded' AND remote_id != '' AND host IN ('streamtape', 'byse') "
                "ORDER BY media_id, host LIMIT ?",
                (budget,),
            )
        if not rows:
            return 0
        # The cursor is the pair, not the id: a row with two mirrors cut by the
        # budget would otherwise lose its second mirror for good.
        self.settings.set("mirror_audit_cursor", str(int(rows[-1]["media_id"])))
        self.settings.set("mirror_audit_cursor_host", str(rows[-1]["host"]))
        clients = hosts.clients(self.settings)
        broken = 0
        for row in rows:
            media_id = int(row["media_id"])
            host = str(row["host"])
            client = clients.get(host)
            if client is None:
                continue
            try:
                alive = client.copy_alive(str(row["remote_id"]))
            except Exception:
                alive = None
            if alive is not False:
                continue
            broken += 1
            media = self.db.media(media_id) or {}
            self.db.clear_host(media_id, host)
            self.db.event(
                "host",
                f"#{media_id}: {host} copy is gone, mirror dropped",
                level="warn",
                meta={"media_id": media_id, "host": host},
            )
            if self.pipeline is None:
                continue
            if self._rebuildable(media, clients):
                self.db.enqueue("upload", media_id, {"host": host, "reason": "repair"})
            else:
                # Queueing this would only fail three times: the row has no
                # local file and no mirror left to copy from.
                self.db.set_host(media_id, host, status="lost", error="copy gone, nothing left to rebuild from")
                self.db.event(
                    "host",
                    f"#{media_id}: {host} cannot be rebuilt, no source left",
                    level="warn",
                    meta={"media_id": media_id, "host": host},
                )
        return broken

    def _rebuildable(self, media: dict[str, Any], clients: dict) -> bool:
        """Whether a copy of this row can be produced again at all.

        Deliberately cheap: resolving real mirror links here would cost a
        hoster round-trip per broken copy just to decide about a queue entry.
        """
        if not media:
            return False
        path = str(media.get("local_path") or "")
        if path and Path(path).exists():
            return True
        if str(media.get("page_url") or ""):
            return True  # the page is still known, so a re-download can replace it
        for host, row in (self.db.hosts_for(int(media["id"])) or {}).items():
            if host in clients and str(row.get("remote_id") or ""):
                return True
        return False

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
        if time.time() - self._last_writeoff > 3600:
            self._last_writeoff = time.time()
            # A mirror that arrived since the write-off makes the note wrong, so
            # the rows are offered to the audit again before it writes any off.
            released = hosts.release_unfetchable(self.db)
            if released:
                self.db.event(
                    "host",
                    f"Offered {released} row(s) again: a fetchable copy exists now",
                    level="info",
                    meta={"released": released},
                )
            skipped = hosts.note_unfetchable(self.db, self.settings)
            if skipped:
                self.db.event(
                    "host",
                    f"Wrote off {skipped} mirror(s) with no fetchable source",
                    level="info",
                    meta={"skipped": skipped},
                )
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
