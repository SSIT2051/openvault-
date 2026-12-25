"""Hoster registry: which hosts exist, which are configured, audit and repair.

Slot numbers match the public site: 1 = Doodstream (HD1), 2 = Streamtape (HD2),
3 = UpVid (HD3, dead since the domain went away), 4 = the settings-driven
third host that replaces it. A host whose probe fails for a while is marked
down so uploads stop hammering it, and any host can be paused by hand.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..config import Settings
from ..db import Db
from .base import HostClient, HostError, UploadResult
from .doodstream import DoodstreamClient
from .streamtape import StreamtapeClient
from .thirdhost import ThirdHostClient
from .upvid import UpVidClient

HOST_CLASSES: dict[str, type[HostClient]] = {
    "doodstream": DoodstreamClient,
    "streamtape": StreamtapeClient,
    "upvid": UpVidClient,
    "hoster3": ThirdHostClient,
}

# Public labels; hd3 keeps pointing at UpVid so old rows still resolve, hd4 is
# the replacement host and becomes the third live mirror for new uploads.
PUBLIC_SLOTS = {"hd1": "doodstream", "hd2": "streamtape", "hd3": "upvid", "hd4": "hoster3"}


@dataclass
class HostSpec:
    key: str
    label: str
    slot: int
    role: str


HOSTS: dict[str, HostSpec] = {
    key: HostSpec(
        key=key,
        label=cls.label,
        slot=cls.slot,
        role=(
            "primary"
            if key == "doodstream"
            else "backup"
            if key == "upvid"
            else "third"
            if key == "hoster3"
            else "mirror"
        ),
    )
    for key, cls in HOST_CLASSES.items()
}


def clients(settings: Settings) -> dict[str, HostClient]:
    return {key: cls(settings) for key, cls in HOST_CLASSES.items()}


def configured_hosts(settings: Settings, host_clients: dict[str, HostClient] | None = None) -> list[str]:
    host_clients = host_clients or clients(settings)
    return [key for key, client in host_clients.items() if client.configured()]


def active_hosts(settings: Settings, host_clients: dict[str, HostClient] | None = None) -> list[str]:
    """Configured and actually usable: not paused for rate limits, not down."""
    host_clients = host_clients or clients(settings)
    return [
        key
        for key in configured_hosts(settings, host_clients)
        if not is_paused(settings, key) and not is_down(settings, key)
    ]


def upload_order(settings: Settings, host_clients: dict[str, HostClient] | None = None) -> list[str]:
    """Usable hosts, primary first."""
    configured = active_hosts(settings, host_clients)
    primary = settings.str("primary_host")
    ordered = [h for h in configured if h == primary]
    ordered.extend(h for h in configured if h != primary)
    return ordered


def upload_targets(
    settings: Settings,
    host_clients: dict[str, HostClient] | None = None,
    *,
    only: list[str] | None = None,
) -> list[str]:
    order = upload_order(settings, host_clients)
    if only:
        return [host for host in order if host in only]
    return order


def mirror_sources(db: Db, settings: Settings, media: dict[str, Any]) -> list[str]:
    """Direct URLs this row already has on other hosters.

    Used to restore a copy whose page is gone, or to seed a new hoster: the
    hoster holding the file can hand out a link that is still playable.
    """
    host_clients = clients(settings)
    rows = db.hosts_for(int(media["id"]))
    order = ["streamtape", "doodstream", "hoster3", "upvid"]
    urls: list[str] = []
    for key in sorted(rows, key=lambda h: order.index(h) if h in order else 99):
        client = host_clients.get(key)
        if client is None or not client.configured():
            continue
        try:
            url = client.source_url(media, rows[key])
        except Exception:
            url = None
        if url and url not in urls:
            urls.append(url)
    return urls


# --------------------------------------------------------------------- pause


def pause_until(settings: Settings, host: str) -> str:
    return settings.str(f"{host}_pause_until")


def is_paused(settings: Settings, host: str) -> bool:
    value = pause_until(settings, host)
    if not value:
        return False
    try:
        until = datetime.fromisoformat(value)
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until > datetime.now(timezone.utc)


def pause_host(settings: Settings, host: str, minutes: int | None = None) -> str:
    minutes = minutes if minutes is not None else settings.int("host_rate_limit_pause_minutes")
    until = datetime.now(timezone.utc) + timedelta(minutes=max(1, minutes))
    stamp = until.isoformat(timespec="seconds")
    settings.set(f"{host}_pause_until", stamp)
    return stamp


def resume_host(settings: Settings, host: str) -> None:
    settings.set(f"{host}_pause_until", "")


def down_until(settings: Settings, host: str) -> str:
    return settings.str(f"{host}_down_until")


def is_down(settings: Settings, host: str) -> bool:
    value = down_until(settings, host)
    if not value:
        return False
    try:
        until = datetime.fromisoformat(value)
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until > datetime.now(timezone.utc)


def mark_down(settings: Settings, host: str, detail: str = "") -> str:
    minutes = max(15, settings.int("host_down_minutes"))
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    stamp = until.isoformat(timespec="seconds")
    settings.set_many({f"{host}_down_until": stamp, f"{host}_down_detail": detail[:200]})
    return stamp


def clear_down(settings: Settings, host: str) -> None:
    settings.set_many({f"{host}_down_until": "", f"{host}_down_detail": ""})


def note_failure(settings: Settings, host: str, exc: Exception) -> None:
    if isinstance(exc, HostError) and exc.rate_limited:
        pause_host(settings, host)


# --------------------------------------------------------------------- audit


def audit(db: Db, settings: Settings, host_clients: dict[str, HostClient] | None = None) -> dict[str, Any]:
    host_clients = host_clients or clients(settings)
    out: dict[str, Any] = {}
    for key, client in host_clients.items():
        spec = HOSTS[key]
        row: dict[str, Any] = {
            "label": spec.label,
            "slot": spec.slot,
            "role": spec.role,
            "configured": client.configured(),
            "paused_until": pause_until(settings, key),
            "db_rows": int(
                db.scalar(
                    "SELECT COUNT(*) FROM media_hosts WHERE host = ? AND status = 'uploaded'",
                    (key,),
                    default=0,
                )
            ),
            "missing_rows": db.uploaded_missing_host_count(key),
        }
        try:
            row.update(client.probe())
        except HostError as exc:
            row.update({"ok": False, "detail": str(exc), "rate_limited": exc.rate_limited})
        # A configured host that cannot be reached is taken out of rotation so
        # uploads fail fast instead of retrying a dead API every cycle.
        if row["configured"]:
            if row.get("ok"):
                if is_down(settings, key):
                    clear_down(settings, key)
            elif not row.get("rate_limited"):
                row["down_until"] = mark_down(settings, key, str(row.get("detail") or ""))
        row["down_until"] = down_until(settings, key)
        out[key] = row
    return out


def queue_repairs(
    db: Db,
    settings: Settings,
    host_clients: dict[str, HostClient] | None = None,
    *,
    limit: int | None = None,
) -> dict[str, int]:
    """Queue upload (or re-download) jobs for rows missing a host mirror."""
    host_clients = host_clients or clients(settings)
    limit = limit if limit is not None else settings.int("host_repair_limit")
    queued: dict[str, int] = {}
    for host in active_hosts(settings, host_clients):
        rows = db.missing_host_media(host, limit)
        count = 0
        for row in rows:
            media_id = int(row["id"])
            local_ready = bool(row.get("local_path")) and Path(str(row["local_path"])).exists()
            if local_ready:
                if db.enqueue("upload", media_id, {"host": host}):
                    count += 1
            else:
                if db.enqueue("download", media_id, {"host": host, "reason": "repair"}):
                    count += 1
        queued[host] = count
    return queued
