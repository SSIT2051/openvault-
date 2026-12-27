"""Hoster registry: which hosts exist, which are configured, audit and repair.

Slot numbers match the public site: 1 = Doodstream (HD1), 2 = Streamtape (HD2),
3 = UpVid (HD3, dead since the domain went away), 4 = the settings-driven
third host that replaces it. A host whose probe fails for a while is marked
down so uploads stop hammering it, and any host can be paused by hand.
"""

from __future__ import annotations

from dataclasses import dataclass
import inspect
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from ..config import Settings
from ..db import Db
from .base import HostClient, HostError, UploadResult
from .byse import ByseBackupClient, ByseClient
from .doodstream import DoodstreamClient
from .streamtape import StreamtapeClient
from .thirdhost import ThirdHostClient
from .upvid import UpVidClient

HOST_CLASSES: dict[str, type[HostClient]] = {
    "doodstream": DoodstreamClient,
    "streamtape": StreamtapeClient,
    "upvid": UpVidClient,
    "hoster3": ThirdHostClient,
    "byse": ByseClient,
    "byse_backup": ByseBackupClient,
}

# The site sells three mirrors and only three: HD1 Doodstream, HD2 Streamtape,
# HD3 Byse. Old rows may still carry other hosts, but nothing new goes there.
PUBLIC_SLOTS = {
    "hd1": "doodstream",
    "hd2": "streamtape",
    "hd3": "byse",
}
MIRROR_HOSTS = tuple(PUBLIC_SLOTS.values())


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
            if key in ("hoster3", "byse")
            else "backup"
            if key == "byse_backup"
            else "mirror"
        ),
    )
    for key, cls in HOST_CLASSES.items()
}


def clients(settings: Settings) -> dict[str, HostClient]:
    built = {key: cls(settings) for key, cls in HOST_CLASSES.items()}
    backup = built.get("byse_backup")
    if backup is not None:
        backup.primary = built.get("byse")
    return built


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


def mirror_hosts(settings: Settings) -> list[str]:
    """The hosts the three public slots point at, in slot order."""
    return [PUBLIC_SLOTS[f"hd{index}"] for index in (1, 2, 3) if f"hd{index}" in PUBLIC_SLOTS]


def upload_order(settings: Settings, host_clients: dict[str, HostClient] | None = None) -> list[str]:
    """The three mirrors, primary first."""
    configured = active_hosts(settings, host_clients)
    mirrors = [host for host in configured if host in MIRROR_HOSTS]
    primary = settings.str("primary_host")
    ordered = [h for h in mirrors if h == primary]
    ordered.extend(h for h in mirrors if h != primary)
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


_DOMAINS: dict[str, tuple[float, bool | None]] = {}


def domain_live(domain: str, *, ttl: int = 900, timeout: int = 6) -> bool | None:
    """Whether a hoster's playback domain still serves a matching certificate.

    An API can fail while the CDN keeps playing, so this checks the thing the
    viewer's browser will hit. Only a certificate that names a different site is
    proof the hoster is gone (UpVid now belongs to 13-atmosphere.com); a timeout
    or a DNS hiccup is not, so it answers ``None`` and the caller fails open.
    Cached per process: probing every catalogue page would be absurd.
    """
    domain = (domain or "").strip().strip("/")
    if not domain:
        return None
    host = domain.split("//")[-1].split("/")[0]
    now = time.time()
    cached = _DOMAINS.get(host)
    if cached and now - cached[0] < ttl:
        return cached[1]
    import socket
    import ssl

    live: bool | None = True
    try:
        context = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host):
                live = True
    except ssl.SSLCertVerificationError:
        live = False
    except (socket.gaierror, socket.timeout, TimeoutError):
        live = None
    except OSError:
        live = None
    _DOMAINS[host] = (now, live)
    return live


def playback_ok(settings: Settings, host: str, host_clients: dict[str, HostClient] | None = None) -> bool:
    """The embed domain a viewer needs, not the upload API.

    An unset domain means nobody told us where the hoster lives, which is not
    evidence that its links are broken, so only a definite ``False`` hides it.
    """
    client = (host_clients or clients(settings)).get(host)
    if client is None:
        return False
    live = domain_live(getattr(client, "domain", lambda: "")())
    return True if live is None else live


def playback_hosts(settings: Settings, host_clients: dict[str, HostClient] | None = None) -> list[str]:
    """Configured hosts whose links a viewer can still open."""
    host_clients = host_clients or clients(settings)
    return [host for host in configured_hosts(settings, host_clients) if playback_ok(settings, host, host_clients)]


def live_hosts(settings: Settings, host_clients: dict[str, HostClient] | None = None) -> list[str]:
    """Hosts whose links a viewer can still open, key or no key.

    The catalogue must not drop a mirror just because nobody pasted a key for
    it: an existing row keeps playing long after credentials are removed.
    """
    host_clients = host_clients or clients(settings)
    return [host for host in HOSTS if playback_ok(settings, host, host_clients)]


def mirror_sources(
    db: Db,
    settings: Settings,
    media: dict[str, Any],
    host_clients: dict[str, "HostClient"] | None = None,
) -> list[str]:
    """Direct URLs this row already has on other hosters.

    Used to restore a copy whose page is gone, or to seed a new hoster: the
    hoster holding the file can hand out a link that is still playable.
    """
    host_clients = host_clients or clients(settings)
    rows = db.hosts_for(int(media["id"]))
    order = ["streamtape", "doodstream", "byse", "byse_backup", "hoster3", "upvid"]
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


def pull_sources(
    db: Db,
    settings: Settings,
    media: dict[str, Any],
    host_clients: dict[str, "HostClient"] | None = None,
) -> list[str]:
    """Mirror links a hoster may fetch on its own.

    Streamtape signs its download links to the caller's address, so a hoster
    pulling from its own servers is refused. Handing those over only wastes a
    round-trip, and the row is better off re-downloading from the source site.
    """
    return [
        url
        for url in mirror_sources(db, settings, media, host_clients)
        if "/get_video" not in url and "ip=" not in url
    ]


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


def clear_down(settings: Settings, host: str) -> None:
    settings.set_many({
        f"{host}_down_until": "",
        f"{host}_down_detail": "",
        f"{host}_down_hits": "0",
    })


def resume_host(settings: Settings, host: str) -> None:
    """The operator says "use it now", so the back-off goes too."""
    settings.set(f"{host}_pause_until", "")
    clear_down(settings, host)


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
    """Close a hoster for a while: short at first, longer if it keeps failing."""
    hits = settings.int(f"{host}_down_hits") + 1
    ceiling = max(15, settings.int("host_down_minutes"))
    minutes = min(ceiling, 5 * 2 ** (hits - 1))
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    stamp = until.isoformat(timespec="seconds")
    settings.set_many({
        f"{host}_down_until": stamp,
        f"{host}_down_detail": detail[:200],
        f"{host}_down_hits": str(hits),
    })
    return stamp


def note_failure(settings: Settings, host: str, exc: Exception) -> None:
    """Pause a hoster we cannot talk to and let the next job skip it.

    A dead hoster used to keep taking upload slots, so the queue sat waiting on
    a host that would never answer; a bounded down-window moves the work on.
    """
    if isinstance(exc, HostError) and exc.rate_limited:
        pause_host(settings, host)
        return
    text = str(exc).lower()
    # A write timeout means the transfer stalled, not that the hoster is gone:
    # a few gigabyte copy over a thin uplink does that every so often, and
    # closing the host for 15 minutes over it lost a whole night of uploads.
    soft = any(
        token in text
        for token in ("write operation timed out", "read timed out", "timed out", "timeout")
    )
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, (requests.ConnectionError, ConnectionError)):
            mark_down(settings, host, str(exc)[:200])
            return
        if isinstance(cause, TimeoutError) and not soft:
            mark_down(settings, host, str(exc)[:200])
            return
        cause = cause.__cause__
    if soft:
        return
    if any(token in text for token in ("max retries exceeded", "connection refused",
                                       "name or service not known", "temporary failure in name resolution",
                                       "connection reset", "no route to host")):
        mark_down(settings, host, str(exc)[:200])


def note_success(settings: Settings, host: str) -> None:
    if down_until(settings, host):
        clear_down(settings, host)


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
    # A backup mirror is filled behind the live queue, not in front of it: the
    # rows missing one run to thousands, and every one is a download plus an
    # upload.
    backup_limit = max(0, settings.int("mirror_backfill_limit"))
    queued: dict[str, int] = {}
    for host in upload_order(settings, host_clients):
        client = host_clients[host]
        pulls = "remote_source" in inspect.signature(client.upload).parameters
        rows = db.missing_host_media(host, min(limit, backup_limit) if host == "byse" else limit)
        count = 0
        for row in rows:
            media_id = int(row["id"])
            local_ready = bool(row.get("local_path")) and Path(str(row["local_path"])).exists()
            if local_ready:
                if db.enqueue("upload", media_id, {"host": host}):
                    count += 1
            elif pulls and pull_sources(db, settings, row, host_clients):
                # The hoster fetches the file itself, so the row never needs to
                # come back to local disk just to gain a third mirror.
                if db.enqueue("upload", media_id, {"host": host}):
                    count += 1
            else:
                if db.enqueue("download", media_id, {"host": host, "reason": "repair"}):
                    count += 1
        queued[host] = count
    return queued


def note_unfetchable(
    db: Db, settings: Settings, host_clients: dict[str, HostClient] | None = None
) -> int:
    """Write off the rows whose only copy is behind Doodstream's captcha.

    Leaving them queued makes the dashboard show a repair that never happens;
    as a ``skipped`` row the audit tells the truth and the queue stays honest.
    """
    host_clients = host_clients or clients(settings)
    marked = 0
    for host in upload_order(settings, host_clients):
        for row in db.missing_host_media(host, 500, fetchable=False):
            media_id = int(row["id"])
            if db.has_fetchable_source(media_id):
                continue
            # An upload in flight or a row already written off keeps its state:
            # only a host that was never given a copy gets the note.
            if db.hosts_for(media_id).get(host):
                continue
            db.set_host(media_id, host, status="skipped", error="no source outside Doodstream")
            marked += 1
    return marked

# --------------------------------------------------------------------- pause


def pull_sources(
    db: Db,
    settings: Settings,
    media: dict[str, Any],
    host_clients: dict[str, "HostClient"] | None = None,
) -> list[str]:
    """Mirror links a hoster may fetch on its own.

    Streamtape signs its download links to the caller's address, so a hoster
    pulling from its own servers is refused. Handing those over only wastes a
    round-trip, and the row is better off re-downloading from the source site.
    """
    return [
        url
        for url in mirror_sources(db, settings, media, host_clients)
        if "/get_video" not in url and "ip=" not in url
    ]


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


def clear_down(settings: Settings, host: str) -> None:
    settings.set_many({
        f"{host}_down_until": "",
        f"{host}_down_detail": "",
        f"{host}_down_hits": "0",
    })


def resume_host(settings: Settings, host: str) -> None:
    """The operator says "use it now", so the back-off goes too."""
    settings.set(f"{host}_pause_until", "")
    clear_down(settings, host)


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
    """Close a hoster for a while: short at first, longer if it keeps failing."""
    hits = settings.int(f"{host}_down_hits") + 1
    ceiling = max(15, settings.int("host_down_minutes"))
    minutes = min(ceiling, 5 * 2 ** (hits - 1))
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    stamp = until.isoformat(timespec="seconds")
    settings.set_many({
        f"{host}_down_until": stamp,
        f"{host}_down_detail": detail[:200],
        f"{host}_down_hits": str(hits),
    })
    return stamp


def note_failure(settings: Settings, host: str, exc: Exception) -> None:
    """Pause a hoster we cannot talk to and let the next job skip it.

    A dead hoster used to keep taking upload slots, so the queue sat waiting on
    a host that would never answer; a bounded down-window moves the work on.
    """
    if isinstance(exc, HostError) and exc.rate_limited:
        pause_host(settings, host)
        return
    text = str(exc).lower()
    # A write timeout means the transfer stalled, not that the hoster is gone:
    # a few gigabyte copy over a thin uplink does that every so often, and
    # closing the host for 15 minutes over it lost a whole night of uploads.
    soft = any(
        token in text
        for token in ("write operation timed out", "read timed out", "timed out", "timeout")
    )
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, (requests.ConnectionError, ConnectionError)):
            mark_down(settings, host, str(exc)[:200])
            return
        if isinstance(cause, TimeoutError) and not soft:
            mark_down(settings, host, str(exc)[:200])
            return
        cause = cause.__cause__
    if soft:
        return
    if any(token in text for token in ("max retries exceeded", "connection refused",
                                       "name or service not known", "temporary failure in name resolution",
                                       "connection reset", "no route to host")):
        mark_down(settings, host, str(exc)[:200])


def note_success(settings: Settings, host: str) -> None:
    if down_until(settings, host):
        clear_down(settings, host)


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
    # A backup mirror is filled behind the live queue, not in front of it: the
    # rows missing one run to thousands, and every one is a download plus an
    # upload.
    backup_limit = max(0, settings.int("mirror_backfill_limit"))
    queued: dict[str, int] = {}
    for host in upload_order(settings, host_clients):
        client = host_clients[host]
        pulls = "remote_source" in inspect.signature(client.upload).parameters
        rows = db.missing_host_media(host, min(limit, backup_limit) if host == "byse" else limit)
        count = 0
        for row in rows:
            media_id = int(row["id"])
            local_ready = bool(row.get("local_path")) and Path(str(row["local_path"])).exists()
            if local_ready:
                if db.enqueue("upload", media_id, {"host": host}):
                    count += 1
            elif pulls and pull_sources(db, settings, row, host_clients):
                # The hoster fetches the file itself, so the row never needs to
                # come back to local disk just to gain a third mirror.
                if db.enqueue("upload", media_id, {"host": host}):
                    count += 1
            else:
                if db.enqueue("download", media_id, {"host": host, "reason": "repair"}):
                    count += 1
        queued[host] = count
    return queued


def note_unfetchable(db: Db, settings: Settings, host_clients: dict[str, HostClient] | None = None) -> int:
    """Write off the rows whose only copy is behind Doodstream's captcha.

    Leaving them queued makes the dashboard show a repair that never happens;
    as a ``skipped`` row the audit tells the truth and the queue stays honest.
    """
    host_clients = host_clients or clients(settings)
    marked = 0
    for host in upload_order(settings, host_clients):
        rows = db.missing_host_media(host, 500, fetchable=False)
        done = {(int(row["id"]), host) for row in ()}
        for row in rows:
            media_id = int(row["id"])
            if (media_id, host) in done:
                continue
            sources = mirror_sources(db, settings, row, host_clients)
            if sources:
                continue
            db.set_host(media_id, host, status="skipped", error="no source outside Doodstream")
            marked += 1
    return marked
