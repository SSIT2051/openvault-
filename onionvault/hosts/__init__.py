"""Hoster registry: which hosts exist, which are configured, audit and repair.

The public slots are ordered by how little advertising a viewer has to sit
through: HD1 Streamtape, HD2 Byse, HD3 UpVid, HD4 Doodstream. AnonMP4 was retired
on 2026-12-29 after its API answered nothing but connect timeouts; its columns
stay readable so links handed out earlier still resolve.
"""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from ..config import Settings
from ..db import Db
from .base import HostClient, HostError
from .byse import ByseBackupClient, ByseClient
from .doodstream import DoodstreamClient
from .streamtape import StreamtapeClient
from .thirdhost import ThirdHostClient
from .upvid import UpVidClient

HOST_CLASSES: dict[str, type[HostClient]] = {
    "byse": ByseClient,
    "streamtape": StreamtapeClient,
    "upvid": UpVidClient,
    "doodstream": DoodstreamClient,
    "hoster3": ThirdHostClient,
    "byse_backup": ByseBackupClient,
}

# Slot order is priority order: the first four are the clean mirrors, the fifth
# is the last resort.
PUBLIC_SLOTS = {
    "hd1": "streamtape",
    "hd2": "byse",
    "hd3": "upvid",
    "hd4": "doodstream",
}
MIRROR_HOSTS = tuple(PUBLIC_SLOTS[key] for key in ("hd1", "hd2", "hd3"))
FALLBACK_HOSTS = tuple(PUBLIC_SLOTS[key] for key in ("hd4",))

HOST_LABELS = {
    "byse": "Byse",
    "streamtape": "Streamtape",
    "upvid": "UpVid",
    "doodstream": "Doodstream",
    "hoster3": "Third host",
    "byse_backup": "Byse backup",
}


@dataclass
class HostSpec:
    key: str
    label: str
    slot: int
    role: str


def _slot_of(key: str) -> int:
    for name, host in PUBLIC_SLOTS.items():
        if host == key:
            return int(name[2:])
    return 0


HOSTS: dict[str, HostSpec] = {
    key: HostSpec(
        key=key,
        label=HOST_LABELS.get(key, cls.label),
        slot=_slot_of(key),
        role=(
            "mirror"
            if key in MIRROR_HOSTS
            else "fallback"
            if key in FALLBACK_HOSTS
            else "backup"
            if key == "byse_backup"
            else "retired"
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
    """The clean mirrors in slot order: HD1 Streamtape, HD2 Byse, HD3 UpVid.

    Doodstream owns HD4 but stays a fallback, so it is not in this list: it only
    receives a copy when a row could not reach the three quiet mirrors.
    """
    return list(MIRROR_HOSTS)


def upload_order(settings: Settings, host_clients: dict[str, HostClient] | None = None) -> list[str]:
    """The clean mirrors in slot order: Streamtape, Byse, UpVid."""
    configured = active_hosts(settings, host_clients)
    return [host for host in mirror_hosts(settings) if host in configured]


def fallback_hosts(settings: Settings, host_clients: dict[str, HostClient] | None = None) -> list[str]:
    """Hosts that only get a copy when the clean mirrors could not deliver one."""
    configured = active_hosts(settings, host_clients)
    return [host for host in FALLBACK_HOSTS if host in configured]


def upload_targets(
    settings: Settings,
    host_clients: dict[str, HostClient] | None = None,
    *,
    only: list[str] | None = None,
) -> list[str]:
    # Every configured slot is part of the ordinary run, HD1 first. Stopping at
    # the three mirrors meant the fourth was filled later, from a file that had
    # already been purged, which cost a second download of the whole video.
    if only:
        wanted = set(only)
        return [host for host in upload_order(settings, host_clients) if host in wanted] + [
            host for host in fallback_hosts(settings, host_clients) if host in wanted
        ]
    return upload_order(settings, host_clients) + fallback_hosts(settings, host_clients)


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
    except (socket.gaierror, TimeoutError):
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
    host_clients: dict[str, HostClient] | None = None,
) -> list[str]:
    """Direct URLs this row already has on other hosters.

    Used to restore a copy whose page is gone, or to seed a new hoster: the
    hoster holding the file can hand out a link that is still playable.
    """
    host_clients = host_clients or clients(settings)
    rows = db.hosts_for(int(media["id"]))
    order = ["byse", "streamtape", "upvid", "doodstream", "byse_backup", "hoster3"]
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
    host_clients: dict[str, HostClient] | None = None,
) -> list[str]:
    """Mirror links a hoster may fetch on its own.

    Streamtape signs its download links to the caller's address, so a hoster
    pulling from its own servers is refused. Handing those over only wastes a
    round-trip, and the row is better off re-downloading from the source site.
    """
    return [
        url for url in mirror_sources(db, settings, media, host_clients) if "/get_video" not in url and "ip=" not in url
    ]


def _live_stamp(settings: Settings, key: str) -> str:
    """The stored timestamp while it is still ahead, "" once it has passed.

    A stamp is never cleared when it runs out, so the dashboard kept saying
    "paused until 19:25" hours later and the hoster looked down while it was
    uploading fine.
    """
    value = settings.str(key)
    if not value:
        return ""
    try:
        until = datetime.fromisoformat(value)
    except ValueError:
        return ""
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    if until > datetime.now(UTC):
        return value
    settings.set(key, "")
    return ""


def pause_until(settings: Settings, host: str) -> str:
    return _live_stamp(settings, f"{host}_pause_until")


def is_paused(settings: Settings, host: str) -> bool:
    value = pause_until(settings, host)
    if not value:
        return False
    try:
        until = datetime.fromisoformat(value)
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return until > datetime.now(UTC)


def pause_host(settings: Settings, host: str, minutes: int | None = None) -> str:
    """Close a hoster for a while; a repeat rate limit backs off further.

    A flat thirty minutes per 429 meant one refused request in a hundred files
    still silenced the hoster for half an hour, so 5, 10, 20, then the ceiling
    is what a burst deserves. `note_success` clears the count.
    """
    ceiling = max(1, minutes if minutes is not None else settings.int("host_rate_limit_pause_minutes"))
    if minutes is None:
        hits = settings.int(f"{host}_rate_hits") + 1
        settings.set(f"{host}_rate_hits", str(hits))
        ceiling = min(ceiling, 5 * 2 ** (hits - 1))
    until = datetime.now(UTC) + timedelta(minutes=max(1, ceiling))
    stamp = until.isoformat(timespec="seconds")
    settings.set(f"{host}_pause_until", stamp)
    return stamp


def clear_down(settings: Settings, host: str) -> None:
    settings.set_many(
        {
            f"{host}_down_until": "",
            f"{host}_down_detail": "",
            f"{host}_down_hits": "0",
        }
    )


def resume_host(settings: Settings, host: str) -> None:
    """The operator says "use it now", so the back-off goes too."""
    settings.set(f"{host}_pause_until", "")
    settings.set(f"{host}_rate_hits", "0")
    clear_down(settings, host)


def down_until(settings: Settings, host: str) -> str:
    return _live_stamp(settings, f"{host}_down_until")


def is_down(settings: Settings, host: str) -> bool:
    value = down_until(settings, host)
    if not value:
        return False
    try:
        until = datetime.fromisoformat(value)
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return until > datetime.now(UTC)


def mark_down(settings: Settings, host: str, detail: str = "") -> str:
    """Close a hoster for a while: short at first, longer if it keeps failing."""
    hits = settings.int(f"{host}_down_hits") + 1
    ceiling = max(15, settings.int("host_down_minutes"))
    minutes = min(ceiling, 5 * 2 ** (hits - 1))
    until = datetime.now(UTC) + timedelta(minutes=minutes)
    stamp = until.isoformat(timespec="seconds")
    settings.set_many(
        {
            f"{host}_down_until": stamp,
            f"{host}_down_detail": detail[:200],
            f"{host}_down_hits": str(hits),
        }
    )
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
    soft = any(token in text for token in ("write operation timed out", "read timed out", "timed out", "timeout"))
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
    if any(
        token in text
        for token in (
            "max retries exceeded",
            "connection refused",
            "name or service not known",
            "temporary failure in name resolution",
            "connection reset",
            "no route to host",
        )
    ):
        mark_down(settings, host, str(exc)[:200])


def note_success(settings: Settings, host: str) -> None:
    if down_until(settings, host):
        clear_down(settings, host)
    if settings.int(f"{host}_rate_hits"):
        settings.set(f"{host}_rate_hits", "0")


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
    # A repair that needs the film back on local disk competes with new content
    # for the same download slots, and the fallback hosters are the least
    # valuable copies: a multi-GB re-download to fill HD5 must never outrank a
    # fresh download, so it only runs when the queue is otherwise empty.
    idle = True
    if settings.bool("repair_download_requires_idle"):
        idle = not db.scalar(
            "SELECT 1 FROM jobs WHERE kind = 'download' AND status IN ('queued', 'running') "
            "AND payload NOT LIKE '%repair%' LIMIT 1",
            default=0,
        )
    queued: dict[str, int] = {}
    for host in upload_order(settings, host_clients):
        client = host_clients[host]
        pulls = "remote_source" in inspect.signature(client.upload).parameters
        rows = db.missing_host_media(host, limit)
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
                if host in FALLBACK_HOSTS or not idle:
                    continue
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


def release_unfetchable(db: Db, *, limit: int = 200) -> int:
    """Take the write-off back once a fetchable copy turns up.

    ``note_unfetchable`` marks a hoster ``skipped`` while the only copy sits
    behind Doodstream's captcha. A mirror uploaded afterwards makes that note
    false, and a ``skipped`` row counts as handled everywhere the queue looks, so
    without this the row can never gain that hoster. The media is released, not
    the hoster: every written-off host of those rows is offered again in the next
    pass, smallest first.
    """
    rows = db.query(
        "SELECT DISTINCT h.media_id FROM media_hosts h JOIN media m ON m.id = h.media_id "
        "WHERE h.status = 'skipped' AND h.error = 'no source outside Doodstream' "
        "AND m.status IN ('uploaded', 'downloaded', 'purged') "
        "AND EXISTS (SELECT 1 FROM media_hosts s WHERE s.media_id = h.media_id "
        "   AND s.host != 'doodstream' AND s.status = 'uploaded' AND s.remote_id != '') "
        "ORDER BY m.size ASC LIMIT ?",
        (int(limit),),
    )
    released = 0
    for row in rows:
        db.execute(
            "DELETE FROM media_hosts WHERE media_id = ? AND status = 'skipped' "
            "AND error = 'no source outside Doodstream'",
            (int(row["media_id"]),),
        )
        released += 1
    return released


def verify_pending(
    db: Db,
    settings: Settings,
    host_clients: dict[str, HostClient] | None = None,
    *,
    limit: int = 25,
) -> dict[str, int]:
    """Ask the hoster again about copies that were recorded unconfirmed.

    A link that would not answer at upload time is not proof of a dead file,
    and neither is the reverse: the account listing is asked a second time, so a
    mirror either earns its place or is marked gone instead of sitting in the
    catalogue on probation for ever.
    """
    host_clients = host_clients or clients(settings)
    rows = db.query(
        "SELECT media_id, host, remote_id FROM media_hosts "
        "WHERE status = 'uploaded' AND error = 'unverified' AND remote_id != '' "
        "ORDER BY updated_at ASC LIMIT ?",
        (int(limit),),
    )
    out = {"confirmed": 0, "gone": 0, "unknown": 0}
    for row in rows:
        host = str(row["host"])
        client = host_clients.get(host)
        if client is None or not client.configured():
            out["unknown"] += 1
            continue
        verdict = client.copy_alive(str(row["remote_id"]))
        if verdict is True:
            db.set_host_error(int(row["media_id"]), host, "")
            out["confirmed"] += 1
        elif verdict is False:
            db.set_host_error(int(row["media_id"]), host, "gone: the hoster no longer lists it", status="failed")
            out["gone"] += 1
        else:
            out["unknown"] += 1
    return out


# --------------------------------------------------------------------- counts


def row_counts(db: Db) -> dict[str, dict[str, int]]:
    """Per host: published copies, rows it was given, and copies gone missing."""
    out: dict[str, dict[str, int]] = {}
    for key in HOSTS:
        out[key] = {
            "files": int(
                db.scalar(
                    "SELECT COUNT(*) FROM media_hosts WHERE host = ? AND status = 'uploaded'",
                    (key,),
                    default=0,
                )
            ),
            "rows": int(db.scalar("SELECT COUNT(*) FROM media_hosts WHERE host = ?", (key,), default=0)),
            "missing": db.uploaded_missing_host_count(key),
        }
    return out
