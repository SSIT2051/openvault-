"""Rebalance: fill the thin hosters from the ones that already hold the file.

Doodstream holds nearly every row while Byse and UpVid hold a few hundred, so
one captcha wall there would take most of the library down. This pass reads a
row that already plays and gives a copy to the hosters that have none, in the
cheapest order first:

* Doodstream and Byse fetch the link themselves, so their copy costs no bytes
  and no disk here at all;
* Streamtape and UpVid only accept a body, so those two get a short-lived local
  file that is deleted the moment the upload answers.

A row whose only copy is on Doodstream cannot be read back: its player and its
download page both answer a Cloudflare Turnstile, so there is no link to hand
over. Those rows are refetched from the page they were crawled from instead,
which is the only route left, and only while ``rebalance_refetch`` is on.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from . import hosts
from .config import Settings
from .db import Db
from .storage import human

# How long a target that refused a row is left out of the plan for that row.
DEFER_HOURS = 6

# A hoster that pulls the link itself costs nothing, so it is always tried
# before one that needs the bytes relayed through this box.
PULL_COST = {"doodstream": 0, "byse": 1}
RELAY_COST = {"upvid": 2, "streamtape": 3}


@dataclass
class Plan:
    media: dict[str, Any]
    targets: list[str]
    sources: list[str]
    copies: int
    # Every mirror link, including the ones signed to this box: only a relay can
    # use those, a hoster fetching by itself is refused.
    relay: list[str] = field(default_factory=list)


@dataclass
class Result:
    filled: dict[str, int] = field(default_factory=dict)
    refetched: int = 0
    failed: int = 0
    bytes: int = 0
    skipped: int = 0
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "filled": self.filled,
            "refetched": self.refetched,
            "failed": self.failed,
            "bytes": self.bytes,
            "skipped": self.skipped,
            "reason": self.reason,
        }


class Rebalancer:
    def __init__(
        self,
        db: Db,
        settings: Settings,
        storage,
        *,
        clients: dict[str, Any] | None = None,
        scratch_dir: str | Path | None = None,
    ):
        self.db = db
        self.settings = settings
        self.storage = storage
        self._clients = clients
        self.scratch_dir = Path(scratch_dir or getattr(storage, "media_dir", None) or "/tmp")

    def clients(self) -> dict[str, Any]:
        return self._clients if self._clients is not None else hosts.clients(self.settings)

    # ------------------------------------------------------------------- pass

    def tick(self) -> dict[str, Any]:
        if not self.settings.bool("rebalance_enabled"):
            return Result(reason="disabled").as_dict()
        result = Result()
        # A hoster that was written off while the only copy sat on Doodstream is
        # offered again as soon as another hoster holds the file.
        hosts.release_unfetchable(self.db, limit=500)
        budget = max(1, self.settings.int("rebalance_per_tick"))
        byte_budget = int(self.settings.float("rebalance_relay_mb") * 1024 * 1024)
        for plan in self.iter_plans(limit=max(budget * 8, 60)):
            if sum(result.filled.values()) + result.refetched >= budget:
                break
            if result.bytes >= byte_budget:
                result.reason = "relay budget spent"
                break
            try:
                done = self._fill(plan, result, byte_budget)
            except Exception as exc:  # one bad row must not stop the pass
                result.failed += 1
                self.db.event(
                    "rebalance",
                    f"#{plan.media['id']} rebalance error: {str(exc)[:160]}",
                    level="warn",
                    meta={"media_id": plan.media["id"]},
                )
                continue
            if not done:
                result.skipped += 1
        if not result.reason:
            result.reason = "done"
        return result.as_dict()

    # ------------------------------------------------------------------- plan

    def plan(self, *, limit: int = 40) -> list[Plan]:
        return list(self.iter_plans(limit=limit))

    def iter_plans(self, *, limit: int = 40):
        """Rows that play but sit on fewer hosters than the target count.

        Built one row at a time because resolving a row's links is not free: a
        Streamtape link costs two API calls, so a plan of sixty rows was minutes
        of work before the first copy was even attempted.
        """
        want = self.settings.int("rebalance_min_copies")
        # A row with a copy outside Doodstream can be copied straight away; one
        # that exists only on Doodstream has to be downloaded again, which is
        # both slower and capped per pass. Copies come first, so the cheap work
        # is never starved by the two thousand rows that need a re-download.
        rows = self.db.query(
            "SELECT m.*, "
            "  (SELECT COUNT(*) FROM media_hosts h WHERE h.media_id = m.id "
            "     AND h.status = 'uploaded' AND h.remote_id != '') AS copies, "
            "  (SELECT COUNT(*) FROM media_hosts h WHERE h.media_id = m.id "
            "     AND h.status = 'uploaded' AND h.remote_id != '' "
            "     AND h.host != 'doodstream') AS elsewhere "
            "FROM media m "
            "WHERE m.status IN ('uploaded', 'purged', 'downloaded') "
            "AND m.size > 0 "
            "AND (SELECT COUNT(*) FROM media_hosts h WHERE h.media_id = m.id "
            "  AND h.status = 'uploaded' AND h.remote_id != '') < ? "
            "ORDER BY (elsewhere > 0) DESC, copies ASC, m.size ASC LIMIT ?",
            (max(1, want), int(limit)),
        )
        host_clients = self.clients()
        # Only the four slots a viewer is offered: the backup clone is a copy of
        # Byse and the third host is retired, so neither belongs in the balance.
        slots = set(hosts.PUBLIC_SLOTS.values())
        live = [host for host in hosts.active_hosts(self.settings, host_clients) if host in slots]
        coverage = {key: value["files"] for key, value in hosts.row_counts(self.db).items()}
        total = int(
            self.db.scalar(
                "SELECT COUNT(*) FROM media m WHERE m.status IN ('uploaded','purged') AND m.size > 0",
                default=0,
            )
        )
        deficit = {host: max(0, total - int(coverage.get(host) or 0)) for host in live}
        for row in rows:
            media_id = int(row["id"])
            host_rows = self.db.hosts_for(media_id)
            have = {
                name
                for name, host_row in host_rows.items()
                if host_row.get("status") == "uploaded" and host_row.get("remote_id")
            }
            # A target that already refused this row is left alone for a while:
            # Doodstream answers a pull with no bytes every single time, and
            # asking again every ten minutes only spends the pass on it.
            cooled = {
                name
                for name, host_row in host_rows.items()
                if host_row.get("status") == "deferred" and _recent(host_row.get("updated_at"))
            }
            missing = [host for host in live if host in hosts.HOSTS and host not in have and host not in cooled]
            if not missing:
                continue
            # The emptiest hoster goes first, and a free copy beats a relayed one.
            missing.sort(key=lambda host: (-deficit.get(host, 0), self._cost(host)))
            relay = hosts.mirror_sources(self.db, self.settings, row, host_clients)
            if not relay and not self.settings.bool("rebalance_refetch"):
                continue
            yield Plan(
                media=row,
                targets=missing,
                # A hoster fetching by itself is refused a link signed to this
                # box, so only the open links are offered to it.
                sources=[url for url in relay if "/get_video" not in url and "ip=" not in url],
                copies=int(row["copies"]),
                relay=relay,
            )

    @staticmethod
    def _cost(host: str) -> int:
        return PULL_COST.get(host, RELAY_COST.get(host, 9))

    # ------------------------------------------------------------------- fill

    def _fill(self, plan: Plan, result: Result, byte_budget: int) -> bool:
        media = plan.media
        media_id = int(media["id"])
        host_clients = self.clients()
        if not plan.relay:
            return self._refetch(plan, result)
        done = False
        for target in plan.targets:
            client = host_clients.get(target)
            if client is None or not client.configured():
                continue
            if hosts.is_paused(self.settings, target) or hosts.is_down(self.settings, target):
                continue
            try:
                if plan.sources and target == "doodstream" and hasattr(client, "upload_remote"):
                    upload = client.upload_remote(plan.sources)
                elif plan.sources and "remote_source" in _params(client.upload):
                    upload = client.upload("", title=_title(media), remote_source=plan.sources)
                else:
                    sent = self._relay(plan, target, client, byte_budget - result.bytes)
                    if not sent:
                        continue
                    result.bytes += sent
                    result.filled[target] = result.filled.get(target, 0) + 1
                    done = True
                    # The copy just made may hand out a link the next target can
                    # fetch on its own, which saves relaying the same bytes twice.
                    plan.sources = hosts.pull_sources(self.db, self.settings, media, host_clients)
                    continue
            except Exception as exc:
                hosts.note_failure(self.settings, target, exc)
                self.db.note_host(media_id, target, status="deferred", error=str(exc)[:200])
                self.db.event(
                    "rebalance",
                    f"#{media_id} -> {target} refused the copy: {str(exc)[:140]}",
                    level="warn",
                    meta={"media_id": media_id, "host": target},
                )
                continue
            hosts.note_success(self.settings, target)
            self._record(media, target, upload, source="pull")
            result.filled[target] = result.filled.get(target, 0) + 1
            done = True
        return done

    def _relay(self, plan: Plan, target: str, client, budget: int) -> int:
        """Fetch the copy from a hoster and hand it straight to the target."""
        media = plan.media
        media_id = int(media["id"])
        size_hint = int(media.get("size") or 0)
        ceiling = int(self.settings.float("rebalance_relay_max_mb") * 1024 * 1024)
        if ceiling and size_hint > ceiling:
            self.db.event(
                "rebalance",
                f"#{media_id}: {human(size_hint)} is over the relay limit, {target} waits",
                level="info",
                meta={"media_id": media_id, "host": target, "bytes": size_hint},
            )
            return 0
        # The relay budget is about bytes moved, so it is measured against the
        # file; the reservation is about disk and is taken separately.
        if budget and size_hint and size_hint > budget:
            return 0
        hold = max(size_hint, self.storage.reservation_floor())
        hold_key = f"relay-{media_id}"
        admitted, reason = self.storage.try_reserve(hold, key=hold_key)
        if not admitted:
            self.db.event(
                "rebalance",
                f"#{media_id}: no room to relay to {target} ({reason})",
                level="info",
                meta={"media_id": media_id, "host": target},
            )
            return 0
        scratch = self.scratch_dir / f"rebalance-{media_id}.mp4"
        try:
            size = self._fetch(plan.relay, scratch, ceiling)
            if not size:
                return 0
            floor = int(self.settings.float("min_upload_mb") * 1024 * 1024)
            if size < floor:
                # Saying so once is enough: the row keeps coming back in the
                # plan otherwise, and one 1 MiB clip cost a warning every pass.
                self.db.event(
                    "rebalance",
                    f"#{media_id}: the {human(size)} relayed from {plan.relay[0][:60]} is not a video",
                    level="warn",
                    meta={"media_id": media_id, "host": target, "bytes": size},
                )
                self.db.note_host(
                    media_id,
                    target,
                    status="deferred",
                    error=f"source holds only {human(size)}, under the {human(floor)} floor",
                )
                return 0
            upload = client.upload(scratch, title=_title(media))
            hosts.note_success(self.settings, target)
            self._record(media, target, upload, source="relay")
            return size
        finally:
            with contextlib.suppress(OSError):
                scratch.unlink(missing_ok=True)
            self.storage.release(key=hold_key)

    def _fetch(self, sources: list[str], dest: Path, ceiling: int) -> int:
        """Copy the first source that answers into ``dest``; 0 when none does."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        headers = {"User-Agent": self.settings.str("user_agent")}
        for url in sources:
            try:
                with requests.get(url, headers=headers, timeout=60, stream=True) as resp:
                    if resp.status_code >= 400:
                        continue
                    written = 0
                    head = b""
                    with open(dest, "wb") as handle:
                        for chunk in resp.iter_content(1024 * 256):
                            if not chunk:
                                continue
                            if not head:
                                head = chunk[:64]
                                # A hoster that answers a rate limit with a page
                                # of HTML is a source that failed, not a video.
                                if not _looks_like_video(head):
                                    break
                            handle.write(chunk)
                            written += len(chunk)
                            if ceiling and written > ceiling:
                                raise ValueError("relay limit reached")
                if written:
                    return written
            except (requests.RequestException, ValueError, OSError):
                continue
        dest.unlink(missing_ok=True)
        return 0

    def _refetch(self, plan: Plan, result: Result) -> bool:
        """A Doodstream-only row: download it again from the page it came from."""
        media = plan.media
        media_id = int(media["id"])
        if not self.settings.bool("rebalance_refetch"):
            return False
        page = str(media.get("page_url") or "")
        if not page.startswith("http"):
            return False
        cap = self.settings.int("rebalance_refetch_per_tick")
        if result.refetched >= max(0, cap):
            return False
        busy = self.db.one(
            "SELECT id FROM jobs WHERE kind = 'download' AND media_id = ? AND status IN ('queued', 'running')",
            (media_id,),
        )
        if busy:
            return False
        # The write-off was made when there was no source; the refetch is the
        # source, so the hosters are offered again.
        self.db.execute(
            "DELETE FROM media_hosts WHERE media_id = ? AND status = 'skipped' "
            "AND error = 'no source outside Doodstream'",
            (media_id,),
        )
        # A repair download keeps the mirrors the row already has and spends
        # the row's own repair budget, which is exactly what a refetch must do:
        # the copy on Doodstream is worth keeping while this one is fetched.
        payload = {"host": plan.targets[0], "reason": "repair", "from": "rebalance"}
        if self.db.enqueue("download", media_id, payload):
            result.refetched += 1
            self.db.event(
                "rebalance",
                f"#{media_id}: no copy could be read back, queued a fresh download",
                meta={"media_id": media_id},
            )
            return True
        return False

    def _record(self, media: dict[str, Any], host: str, upload, *, source: str) -> None:
        media_id = int(media["id"])
        verdict = self.clients()[host].confirm(upload)
        note = "" if verdict else "unverified"
        self.db.set_host(
            media_id,
            host,
            remote_id=upload.remote_id,
            url=upload.url,
            embed=upload.embed,
            page=upload.page,
            thumb=upload.thumb,
            status="uploaded",
            error=note,
        )
        self.db.event(
            "rebalance",
            f"#{media_id} -> {host} {upload.remote_id} ({source})",
            meta={"media_id": media_id, "host": host, "remote_id": upload.remote_id, "source": source},
        )


def _recent(stamp: str | None) -> bool:
    """True while a refusal is still fresh enough to be worth believing."""
    if not stamp:
        return False
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return datetime.now(UTC) - at < timedelta(hours=DEFER_HOURS)


def _looks_like_video(head: bytes) -> bool:
    """The container signatures worth trusting before a copy is handed over."""
    marks = (b"ftyp", b"moov", b"mdat", b"\x1aE\xdf\xa3", b"RIFF", b"OggS", b"FLV")
    if any(mark in head for mark in marks):
        return True
    return head[:1] == b"\x47"  # MPEG-TS packet sync


def _params(func) -> set[str]:
    import inspect

    return set(inspect.signature(func).parameters)


def _title(media: dict[str, Any]) -> str:
    return str(media.get("title") or Path(str(media.get("local_path") or "")).stem or "video")[:180]


def tick(
    db: Db,
    settings: Settings,
    storage,
    *,
    clients: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One rebalance pass, for the maintenance loop and the API."""
    return Rebalancer(db, settings, storage, clients=clients).tick()


def sleep_seconds(settings: Settings) -> int:
    return max(60, settings.int("rebalance_interval_seconds"))


def now() -> float:
    return time.time()
