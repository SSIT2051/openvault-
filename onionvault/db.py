"""SQLite storage: schema, settings, sites, media, per-host mirrors, jobs, events."""

from __future__ import annotations

import html
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import errors
from . import tags as tagtable

MEDIA_STATUSES = (
    "pending",
    "queued",
    "downloading",
    "downloaded",
    "uploading",
    "uploaded",
    "failed",
    "purged",
    "external",
)

JOB_KINDS = ("crawl", "download", "upload", "monitor")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL UNIQUE,
    adapter TEXT NOT NULL DEFAULT 'generic',
    config TEXT NOT NULL DEFAULT '{}',
    depth INTEGER NOT NULL DEFAULT -1,
    max_pages INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    note TEXT NOT NULL DEFAULT '',
    last_crawl_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id INTEGER,
    page_url TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    tags_canon TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'stream',
    size INTEGER NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    thumb_url TEXT NOT NULL DEFAULT '',
    thumb_splash INTEGER NOT NULL DEFAULT 0,
    content_type TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    local_path TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    uploader TEXT NOT NULL DEFAULT '',
    views INTEGER NOT NULL DEFAULT 0,
    remote_views INTEGER NOT NULL DEFAULT 0,
    bytes_done INTEGER NOT NULL DEFAULT 0,
    raw TEXT NOT NULL DEFAULT '',
    repairs INTEGER NOT NULL DEFAULT 0,
    synced_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_hosts (
    media_id INTEGER NOT NULL,
    host TEXT NOT NULL,
    remote_id TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    embed TEXT NOT NULL DEFAULT '',
    page TEXT NOT NULL DEFAULT '',
    thumb TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'uploaded',
    error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (media_id, host)
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    media_id INTEGER,
    status TEXT NOT NULL DEFAULT 'queued',
    node TEXT NOT NULL DEFAULT '',
    lease_id TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    reserved_bytes INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    heartbeat_at TEXT NOT NULL DEFAULT '',
    run_after TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    kind TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS nodes (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'local',
    last_seen TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS clearance (
    host TEXT PRIMARY KEY,
    cookies TEXT NOT NULL DEFAULT '{}',
    user_agent TEXT NOT NULL DEFAULT '',
    obtained_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS curation (
    media_id INTEGER PRIMARY KEY,
    verdict TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    by TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL,
    acted INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ai_verdicts (
    signature TEXT PRIMARY KEY,
    action TEXT NOT NULL DEFAULT 'retry',
    reason TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0,
    stamp TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_jobs_kind_status ON jobs(kind, status);
-- Every catalogue item and every mirror audit looks rows up by host alone; the
-- primary key is (media_id, host), so without this each one scanned the table.
CREATE INDEX IF NOT EXISTS idx_media_hosts_host ON media_hosts(host, status);
CREATE INDEX IF NOT EXISTS idx_jobs_media ON jobs(media_id);
CREATE INDEX IF NOT EXISTS idx_media_status ON media(status);
CREATE INDEX IF NOT EXISTS idx_media_site ON media(site_id);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
"""


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _shift(stamp: str, seconds: int) -> str:
    """Move an ISO stamp by whole seconds, keeping the format comparable."""
    moment = datetime.fromisoformat(stamp)
    return (moment + timedelta(seconds=seconds)).isoformat(timespec="seconds")


# A ranked feed for the home page: the newest eight rows carry no picture often
# enough that the hero drew two slides. Every row here already has a mirror, so
# the score is picture, views, freshness, plus a daily seed for variety.
# The home feed's score. A video is worth showing when it is new, holds a
# picture and sits on several hosters: a mirror set is the one thing that keeps
# a title playable when a hoster drops it, so it carries the most weight after
# freshness. The last term is a per-day seed, so the same rows do not sit on top
# for weeks. Views are not part of it -- they were scraped once and never
# updated, and the site no longer shows them.
_MIRRORS_EXPR = "(SELECT COUNT(*) FROM media_hosts h WHERE h.media_id = m.id AND h.status = 'uploaded')"
_RANK_EXPR = (
    "((CASE WHEN m.thumb_url IS NOT NULL AND m.thumb_url != '' THEN 1 ELSE 0 END) * 0.20)"
    f" + (MIN(1.0, {_MIRRORS_EXPR} / 4.0) * 0.30)"
    " + (MAX(0.0, 1.0 - (julianday('now') - julianday(m.created_at)) / 30.0) * 0.40)"
    " + ((((m.id * 2654435761) + (CAST(strftime('%j', 'now') AS INTEGER) * 7919)) % 1000) / 1000.0 * 0.10)"
)
# "Top picks": the same signals with the mirror set in front and no rotation, so
# the section shows the titles that are safe to open on any hoster.
_POPULAR_EXPR = (
    f"(MIN(1.0, {_MIRRORS_EXPR} / 4.0) * 0.55)"
    " + (MAX(0.0, 1.0 - (julianday('now') - julianday(m.created_at)) / 60.0) * 0.25)"
    " + ((CASE WHEN m.thumb_url IS NOT NULL AND m.thumb_url != '' THEN 1 ELSE 0 END) * 0.20)"
)
_TAGS_JSON = "CASE WHEN json_valid(m.tags_canon) THEN m.tags_canon ELSE '[]' END"
_PUBLIC_WHERE = (
    "m.status IN ('uploaded','purged','downloaded','uploading')",
    "EXISTS (SELECT 1 FROM media_hosts h WHERE h.media_id = m.id AND h.status = 'uploaded')",
)


class Db:
    """Thread-local SQLite access. One connection per thread, WAL enabled."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self.init_schema()

    # ------------------------------------------------------------------ core

    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def init_schema(self) -> None:
        with self._write_lock:
            self.conn().executescript(SCHEMA)
            columns = {row["name"] for row in self.query("PRAGMA table_info(jobs)")}
            if "run_after" not in columns:
                self.execute("ALTER TABLE jobs ADD COLUMN run_after TEXT NOT NULL DEFAULT ''")
            media_columns = {row["name"] for row in self.query("PRAGMA table_info(media)")}
            if "repairs" not in media_columns:
                # How many repair downloads this row has already spent. The job
                # history cannot answer that: prune_jobs deletes old rows, so a
                # dead source looked untried and was re-downloaded for ever.
                self.execute("ALTER TABLE media ADD COLUMN repairs INTEGER NOT NULL DEFAULT 0")
            # Rows already written off have had their attempts; without this the
            # new budget would hand each of them two more full downloads of
            # sources that are known not to answer. Keyed on the schema version
            # because a half-finished start can add the column without reaching
            # the backfill in the same pass.
            if int(self.scalar("PRAGMA user_version", default=0) or 0) < 1:
                self.execute("UPDATE media SET repairs = 2 WHERE status = 'failed' AND repairs = 0")
                self.execute("PRAGMA user_version = 1")
            if "tags_canon" not in media_columns:
                # The canonical tag list, as JSON, so SQL can count and match
                # tags without re-reading 60k rows in Python on every request.
                self.execute("ALTER TABLE media ADD COLUMN tags_canon TEXT NOT NULL DEFAULT ''")
            if "started_at" not in columns:
                self.execute("ALTER TABLE jobs ADD COLUMN started_at TEXT NOT NULL DEFAULT ''")
                # Attempts already running get a fresh window from now, not from
                # whenever they were claimed under the old schema.
                self.execute("UPDATE jobs SET started_at = updated_at WHERE status = 'running' AND started_at = ''")
        # The tag table changes with the site, so the stored column is rebuilt
        # once per version, outside the write lock of the schema pass.
        self.ensure_tags()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def execute(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn().execute(sql, tuple(args))

    def save_clearance(self, host: str, cookies: dict[str, str], user_agent: str, obtained_at: float) -> None:
        import json as _json

        self.execute(
            "INSERT INTO clearance (host, cookies, user_agent, obtained_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(host) DO UPDATE SET cookies=excluded.cookies, "
            "user_agent=excluded.user_agent, obtained_at=excluded.obtained_at",
            (host, _json.dumps(cookies), user_agent, obtained_at),
        )

    def clearance(self, host: str) -> dict[str, Any] | None:
        rows = self.query("SELECT * FROM clearance WHERE host=?", (host,))
        return rows[0] if rows else None

    def query(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return [dict(row) for row in self.conn().execute(sql, tuple(args)).fetchall()]

    def one(self, sql: str, args: Iterable[Any] = ()) -> dict[str, Any] | None:
        row = self.conn().execute(sql, tuple(args)).fetchone()
        return dict(row) if row else None

    def scalar(self, sql: str, args: Iterable[Any] = (), default: Any = None) -> Any:
        row = self.conn().execute(sql, tuple(args)).fetchone()
        if row is None or row[0] is None:
            return default
        return row[0]

    # -------------------------------------------------------------- settings

    def setting_rows(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for row in self.query("SELECT key, value FROM settings"):
            try:
                out[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                out[row["key"]] = row["value"]
        return out

    def setting_raw(self, key: str) -> Any:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        if not row:
            return None
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def set_settings(self, values: dict[str, Any]) -> None:
        with self._write_lock:
            for key, value in values.items():
                self.set_setting(key, value)

    # ----------------------------------------------------------------- sites

    def sites(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM sites"
        if enabled_only:
            sql += " WHERE enabled = 1"
        return self.query(sql + " ORDER BY id")

    def sites_due(self, seconds: int, *, now: str | None = None) -> list[dict[str, Any]]:
        """Enabled sites whose last crawl is old enough to be worth repeating.

        The crawl loop used to hand every site straight back to itself a few
        seconds later: four sites, one page each, two thousand runs a day with
        seven new rows to show for it. A site is due only once its own interval
        has passed, which keeps the request rate a listing site sees at what its
        operator expects instead of whatever the loop can manage.
        """
        cutoff = _shift(now or utcnow(), -int(seconds))
        return self.query(
            "SELECT * FROM sites WHERE enabled = 1 "
            "AND (IFNULL(last_crawl_at, '') = '' OR last_crawl_at <= ?) "
            "ORDER BY IFNULL(last_crawl_at, '') ASC, id ASC",
            (cutoff,),
        )

    def site(self, site_id: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM sites WHERE id = ?", (site_id,))

    def add_site(
        self,
        url: str,
        adapter: str = "generic",
        config: dict[str, Any] | None = None,
        depth: int = -1,
        max_pages: int = 0,
        note: str = "",
    ) -> int:
        now = utcnow()
        row = self.one("SELECT id FROM sites WHERE url = ?", (url,))
        if row:
            return int(row["id"])
        cur = self.execute(
            "INSERT INTO sites(url, adapter, config, depth, max_pages, note, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (url, adapter, json.dumps(config or {}, ensure_ascii=False), depth, max_pages, note, now, now),
        )
        return int(cur.lastrowid)

    def update_site(self, site_id: int, **fields: Any) -> None:
        allowed = {"adapter", "config", "depth", "max_pages", "enabled", "note", "last_crawl_at", "url"}
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "config" and not isinstance(value, str):
                value = json.dumps(value or {}, ensure_ascii=False)
            if key == "enabled":
                value = 1 if value else 0
            sets.append(f"{key} = ?")
            args.append(value)
        if not sets:
            return
        args.extend([utcnow(), site_id])
        self.execute(f"UPDATE sites SET {', '.join(sets)}, updated_at = ? WHERE id = ?", args)

    def delete_site(self, site_id: int) -> None:
        self.execute("DELETE FROM sites WHERE id = ?", (site_id,))

    # ----------------------------------------------------------------- media

    def add_media(
        self,
        page_url: str,
        *,
        site_id: int | None = None,
        title: str = "",
        source: str = "",
        thumb_url: str = "",
        status: str = "pending",
        stream_url: str = "",
        tags: str = "",
        kind: str = "stream",
        media_id: int | None = None,
    ) -> int | None:
        """Insert a media row; returns the id, or None when it already existed."""
        now = utcnow()
        # Titles arrive from HTML, and a stored "&#039;" only gets escaped again
        # by the dashboard, which then prints the entity at the reader.
        title = html.unescape(title or "").strip()
        cur = self.execute(
            "INSERT INTO media(id, page_url, site_id, title, source, thumb_url, status, url, tags, kind, "
            "tags_canon, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(page_url) DO NOTHING",
            (
                media_id,
                page_url,
                site_id,
                title,
                source,
                thumb_url,
                status,
                stream_url,
                tags,
                kind,
                tagtable.store(tags, title, source),
                now,
                now,
            ),
        )
        if cur.rowcount == 0:
            return None
        return int(cur.lastrowid)

    def media(self, media_id: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM media WHERE id = ?", (media_id,))

    def media_by_page(self, page_url: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM media WHERE page_url = ?", (page_url,))

    def update_media(self, media_id: int, **fields: Any) -> None:
        if "error" in fields:
            fields["error"] = errors.scrub(fields["error"])
        allowed = {
            "title",
            "filename",
            "size",
            "duration",
            "status",
            "thumb_url",
            "thumb_splash",
            "error",
            "local_path",
            "source",
            "uploader",
            "views",
            "site_id",
            "url",
            "tags",
            "kind",
            "content_type",
            "remote_views",
            "bytes_done",
            "page_url",
            "raw",
            "synced_at",
        }
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key} = ?")
            args.append(value)
        if not sets:
            return
        args.extend([utcnow(), media_id])
        self.execute(f"UPDATE media SET {', '.join(sets)}, updated_at = ? WHERE id = ?", args)
        if "tags" in fields or "title" in fields:
            self.refresh_tags(media_id)

    def refresh_tags(self, media_id: int) -> None:
        row = self.one("SELECT tags, title, source FROM media WHERE id = ?", (int(media_id),))
        if not row:
            return
        self.execute(
            "UPDATE media SET tags_canon = ? WHERE id = ?",
            (tagtable.store(row.get("tags") or "", row.get("title") or "", row.get("source") or ""), int(media_id)),
        )

    def ensure_tags(self, force: bool = False) -> int:
        """Rebuild ``tags_canon`` for rows the current tag table has not seen.

        Runs once per :data:`tagtable.TAGS_VERSION`, and again for any row written
        by an older process, so a taxonomy change reaches all 60k rows on the
        next start without a separate migration.
        """
        version = str(self.setting_raw("tags_version") or "")
        stale = force or version != str(tagtable.TAGS_VERSION)
        updated = 0
        last_id = 0
        while True:
            clause = "id > ?" if stale else "id > ? AND tags_canon = ''"
            rows = self.query(
                f"SELECT id, tags, title, source, tags_canon FROM media WHERE {clause} ORDER BY id LIMIT 2000",
                (last_id,),
            )
            if not rows:
                break
            changed, same = [], []
            for row in rows:
                value = tagtable.store(row.get("tags") or "", row.get("title") or "", row.get("source") or "")
                if value == (row.get("tags_canon") or ""):
                    same.append((value, int(row["id"])))
                else:
                    changed.append((value, int(row["id"])))
            with self._write_lock:
                conn = self.conn()
                conn.executemany("UPDATE media SET tags_canon = ? WHERE id = ?", same)
                # A changed tag list has to reach the cloud copy as well, so the
                # row goes back in the sync queue instead of waiting for an edit.
                conn.executemany("UPDATE media SET tags_canon = ?, synced_at = '' WHERE id = ?", changed)
                conn.commit()
            updated += len(changed)
            last_id = int(rows[-1]["id"])
        if stale:
            self.set_setting("tags_version", str(tagtable.TAGS_VERSION))
        return updated

    def mark_uploading(self, media_id: int) -> None:
        """Note work in progress without undoing a mirror set that just settled.

        Two hosters finish the same row at once, so the slower one must not put
        "uploading" back over the "uploaded" the faster one already wrote.
        """
        self.execute(
            "UPDATE media SET status = 'uploading', updated_at = ? WHERE id = ? AND status != 'uploaded'",
            (utcnow(), int(media_id)),
        )

    def find_content_duplicate(
        self,
        media_id: int,
        duration: float,
        size: int,
        *,
        slack: float = 0.6,
        published_only: bool = False,
    ) -> dict[str, Any] | None:
        """Another row holding the same film, judged by its runtime and bytes.

        Two uploads of one film carry the same duration and the same size even
        when their page URLs or hosters differ, which is what makes a duplicate
        visible across sites. ``published_only`` asks for a row that already has
        a copy on a hoster, which is what a visitor's upload can be told.
        """
        if not duration or not size:
            return None
        mirrored = (
            "AND EXISTS (SELECT 1 FROM media_hosts h WHERE h.media_id = media.id AND h.status = 'uploaded') "
            if published_only
            else ""
        )
        return self.one(
            "SELECT id, status, page_url FROM media "
            "WHERE id != ? AND duration > 0 AND size > 0 "
            "AND abs(duration - ?) < ? AND abs(size - ?) <= (size * 0.01) "
            "AND status IN ('uploaded', 'uploading', 'downloaded') "
            f"{mirrored}"
            "ORDER BY (status = 'uploaded') DESC, id LIMIT 1",
            (media_id, float(duration), slack, int(size)),
        )

    def set_status(self, media_id: int, status: str, error: str | None = None) -> None:
        if error is None:
            self.update_media(media_id, status=status)
        else:
            self.update_media(media_id, status=status, error=error)

    def media_list(
        self,
        *,
        status: str | None = None,
        q: str | None = None,
        site_id: int | None = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "id DESC",
    ) -> list[dict[str, Any]]:
        where, args = [], []
        if status:
            where.append("status = ?")
            args.append(status)
        if site_id:
            where.append("site_id = ?")
            args.append(site_id)
        if q:
            where.append("(title LIKE ? OR page_url LIKE ?)")
            args.extend([f"%{q}%", f"%{q}%"])
        sql = "SELECT * FROM media"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY {order} LIMIT ? OFFSET ?"
        args.extend([int(limit), int(offset)])
        return self.query(sql, args)

    def media_counts(self) -> dict[str, int]:
        rows = self.query("SELECT status, COUNT(*) AS n FROM media GROUP BY status")
        counts = dict.fromkeys(MEDIA_STATUSES, 0)
        for row in rows:
            counts[row["status"]] = int(row["n"])
        return counts

    def media_total(self) -> int:
        return int(self.scalar("SELECT COUNT(*) FROM media", default=0))

    def pending_media(self, limit: int) -> list[dict[str, Any]]:
        """Pending rows that have no download job yet.

        A row keeps its status until a worker claims it, so filtering on status
        alone returned rows that were already queued and the refill pass filled
        the queue with nothing.
        """
        return self.query(
            "SELECT * FROM media m WHERE m.status = 'pending' AND NOT EXISTS ("
            "SELECT 1 FROM jobs j WHERE j.media_id = m.id AND j.kind = 'download' "
            "AND j.status IN ('queued', 'running')) ORDER BY m.id LIMIT ?",
            (int(limit),),
        )

    def size_estimate(self, media: dict[str, Any]) -> int:
        """What a row probably weighs, from the sizes the crawl index already holds.

        Fifty thousand imported rows carry no size at all, and a reservation of
        nothing lets ten of them start at once and fill the disk. The mean of the
        sizes this site does report is the estimate: honest for a site of
        full-length films, cheap for a site of shorts.
        """
        site_id = media.get("site_id")
        if site_id:
            value = self.scalar(
                "SELECT CAST(AVG(size) AS INTEGER) FROM media WHERE site_id = ? AND size > 0",
                (int(site_id),),
                default=0,
            )
            if value:
                return int(value)
        return int(self.scalar("SELECT CAST(AVG(size) AS INTEGER) FROM media WHERE size > 0", default=0) or 0)

    def wide_download_queued(self, wide_bytes: int) -> bool:
        """Is a download big enough to own the disk already waiting or running?"""
        if wide_bytes <= 0:
            return False
        return bool(
            self.scalar(
                "SELECT 1 FROM jobs j JOIN media m ON m.id = j.media_id "
                "WHERE j.kind = 'download' AND j.status IN ('queued', 'running') "
                "AND m.size >= ? LIMIT 1",
                (int(wide_bytes),),
                default=0,
            )
        )

    def queue_downloads(self, limit: int, wide_bytes: int = 0) -> int:
        """Queue pending rows up to ``limit`` in one statement.

        The cap has to live inside the INSERT: reading the queue depth and then
        inserting is two statements, so two maintenance ticks that run at the
        same moment both see an empty queue and both fill it, which is how the
        queue (and with it the disk budget) doubles. SQLite serializes writers,
        so a single guarded statement cannot overshoot.
        """
        limit = max(0, int(limit))
        if limit == 0:
            return 0
        now = utcnow()
        # Rows from a site the crawler still runs come first. The imported
        # backlog is fifteen thousand rows that mostly fail, and ordering by id
        # alone let it hold every download slot while the live sites starved.
        live = "m.site_id IN (SELECT id FROM sites WHERE enabled = 1)"
        # Every crawl's rows wait at the same queue, so the order is by each
        # row's place inside its own site: the first item of every site, then
        # the second of every site. Ordering by id alone let one site with a
        # thousand import rows hold every slot while the others never started.
        sql = (
            "INSERT INTO jobs(kind, media_id, payload, created_at, updated_at) "
            "SELECT 'download', m.id, "
            "CASE WHEN COALESCE(json_extract(si.config, '$.local_only'), 0) = 1 "
            "THEN '{\"local_only\": 1}' ELSE '{}' END, ?, ? FROM ("
            "  SELECT id, status, site_id, size, ROW_NUMBER() OVER ("
            "    PARTITION BY COALESCE(site_id, -1) ORDER BY id) AS place FROM media "
            "  WHERE status = 'pending'"
            ") m LEFT JOIN sites si ON si.id = m.site_id "
            "WHERE m.status = 'pending' AND NOT EXISTS ("
            "  SELECT 1 FROM jobs j WHERE j.media_id = m.id AND j.kind = 'download' "
            "  AND j.status IN ('queued', 'running')) "
            "AND (SELECT COUNT(*) FROM jobs r WHERE r.kind = 'download' AND r.status = 'queued' "
            "  AND (r.run_after = '' OR r.run_after <= ?)) < ? "
            "AND (SELECT COUNT(*) FROM jobs w WHERE w.kind = 'download' AND w.status = 'queued') < ? "
            "AND (" + live + " OR NOT EXISTS ("
            "  SELECT 1 FROM jobs f WHERE f.media_id = m.id AND f.kind = 'download' "
            "  AND f.status = 'failed')) "
            # A site with a concurrency cap only gets the slots it can use. Left
            # out, one capped site filled the whole queue with rows no worker was
            # allowed to claim, and every other site starved behind them.
            "AND (COALESCE(json_extract(si.config, '$.max_active'), 0) = 0 OR "
            "  m.place <= COALESCE(json_extract(si.config, '$.max_active'), 0) + ("
            "    SELECT COUNT(*) FROM jobs c JOIN media cm ON cm.id = c.media_id "
            "    WHERE c.kind = 'download' AND c.status IN ('queued', 'running') "
            "    AND cm.site_id IS m.site_id)) "
            # A row big enough to need the disk to itself goes to the head of the
            # queue, and only one such row is ever queued, so a stream of 20 MB
            # clips cannot hold every slot while a 15 GB row waits behind them.
            "AND (? <= 0 OR m.size < ? OR (NOT EXISTS ("
            "  SELECT 1 FROM jobs wq JOIN media wm ON wm.id = wq.media_id "
            "  WHERE wq.kind = 'download' AND wq.status IN ('queued','running') "
            "  AND wm.size >= ?) AND m.id = ("
            "    SELECT m2.id FROM media m2 WHERE m2.status = 'pending' AND m2.size >= ? "
            "    ORDER BY m2.size DESC, m2.id LIMIT 1))) "
            "ORDER BY " + ("(m.size >= ?) DESC, " if wide_bytes > 0 else "") + live + " DESC, m.place, m.id LIMIT ?"
        )
        args: list[Any] = [now, now, now, limit, limit * 4, wide_bytes, wide_bytes, wide_bytes, wide_bytes]
        if wide_bytes > 0:
            args.append(wide_bytes)
        args.append(limit)
        cur = self.execute(sql, tuple(args))
        return int(cur.rowcount or 0)

    def orphaned_downloads(self, limit: int) -> list[dict[str, Any]]:
        """Rows left at "downloading" with no live job behind them.

        A worker killed mid-download (a restart, a crash) leaves the row in a
        state the refill pass does not pick up, so it never moves again.
        """
        return self.query(
            "SELECT m.* FROM media m WHERE m.status = 'downloading' "
            "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.media_id = m.id AND j.kind = 'download' "
            "   AND j.status IN ('queued','running')) ORDER BY m.id LIMIT ?",
            (int(limit),),
        )

    def downloaded_without_upload_jobs(self, hosts: list[str], limit: int) -> list[dict[str, Any]]:
        """Downloaded media with a local file but no queued/running upload job."""
        if not hosts:
            return []
        placeholders = ",".join("?" for _ in hosts)
        return self.query(
            "SELECT DISTINCT m.* FROM media m "
            "WHERE m.status IN ('downloaded', 'uploading') AND m.local_path != '' "
            "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.media_id = m.id AND j.kind = 'upload' "
            f"   AND j.status IN ('queued','running') AND json_extract(j.payload, '$.host') IN ({placeholders})) "
            "ORDER BY m.id LIMIT ?",
            (*hosts, int(limit)),
        )

    # ----------------------------------------------------------- media hosts

    def hosts_for(self, media_id: int) -> dict[str, dict[str, Any]]:
        rows = self.query("SELECT * FROM media_hosts WHERE media_id = ?", (media_id,))
        return {row["host"]: row for row in rows}

    def set_host(
        self,
        media_id: int,
        host: str,
        *,
        remote_id: str = "",
        url: str = "",
        embed: str = "",
        page: str = "",
        thumb: str = "",
        status: str = "uploaded",
        error: str = "",
    ) -> None:
        self.execute(
            "INSERT INTO media_hosts(media_id, host, remote_id, url, embed, page, thumb, status, error, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(media_id, host) DO UPDATE SET remote_id = excluded.remote_id, url = excluded.url, "
            "embed = excluded.embed, page = excluded.page, thumb = excluded.thumb, "
            "status = excluded.status, error = excluded.error, updated_at = excluded.updated_at",
            (media_id, host, remote_id, url, embed, page, thumb, status, error, utcnow()),
        )

    def note_host(self, media_id: int, host: str, *, status: str, error: str = "") -> None:
        """Record a hoster's state without discarding a copy it already holds.

        ``set_host`` writes every link column, so using it to say "this upload
        failed" wiped the code and URL of a mirror that was already live.
        """
        self.execute(
            "INSERT INTO media_hosts(media_id, host, status, error, updated_at) VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(media_id, host) DO UPDATE SET status = excluded.status, "
            "error = excluded.error, updated_at = excluded.updated_at",
            (media_id, host, status, error, utcnow()),
        )

    def set_host_error(self, media_id: int, host: str, error: str, *, status: str | None = None) -> None:
        """Touch a mirror's note without rewriting the links it holds."""
        if status is None:
            self.execute(
                "UPDATE media_hosts SET error = ?, updated_at = ? WHERE media_id = ? AND host = ?",
                (error, utcnow(), media_id, host),
            )
            return
        self.execute(
            "UPDATE media_hosts SET error = ?, status = ?, updated_at = ? WHERE media_id = ? AND host = ?",
            (error, status, utcnow(), media_id, host),
        )

    def clear_host(self, media_id: int, host: str) -> None:
        self.execute("DELETE FROM media_hosts WHERE media_id = ? AND host = ?", (media_id, host))

    def clear_hosts(self, media_id: int) -> int:
        """Forget every remote copy: a freshly downloaded file must be re-uploaded."""
        rows = int(self.scalar("SELECT COUNT(*) FROM media_hosts WHERE media_id = ?", (media_id,), default=0))
        self.execute("DELETE FROM media_hosts WHERE media_id = ?", (media_id,))
        return rows

    def media_with_host(self, host: str, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        return self.query(
            "SELECT m.*, h.remote_id AS host_remote_id, h.url AS host_url "
            "FROM media m JOIN media_hosts h ON h.media_id = m.id "
            "WHERE h.host = ? AND h.status = 'uploaded' ORDER BY m.id LIMIT ? OFFSET ?",
            (host, int(limit), int(offset)),
        )

    def missing_host_media(self, host: str, limit: int, *, fetchable: bool = True) -> list[dict[str, Any]]:
        """Live media that has no working mirror row for ``host``.

        ``purged`` counts: the local file is gone, but the row still plays and a
        hoster that pulls from a URL can be given a copy without any disk.

        ``fetchable`` keeps out the rows that can only be fetched from
        Doodstream: its download page is a captcha wall, so queuing those as
        repair downloads only fills the queue with jobs that cannot succeed.
        """
        if fetchable:
            return self.query(
                "SELECT m.* FROM media m "
                "WHERE m.status IN ('uploaded', 'downloaded', 'purged') "
                "AND NOT EXISTS (SELECT 1 FROM media_hosts h WHERE h.media_id = m.id "
                "   AND h.host = ? AND h.status IN ('uploaded', 'failed', 'skipped')) "
                "AND (m.local_path != '' OR EXISTS ("
                "  SELECT 1 FROM media_hosts s WHERE s.media_id = m.id "
                "  AND s.host != 'doodstream' AND s.status = 'uploaded' AND s.remote_id != '')) "
                "ORDER BY m.size ASC LIMIT ?",
                (host, int(limit)),
            )
        return self.query(
            "SELECT m.* FROM media m "
            "WHERE m.status IN ('uploaded', 'downloaded', 'purged') "
            "AND NOT EXISTS (SELECT 1 FROM media_hosts h WHERE h.media_id = m.id "
            "   AND h.host = ? AND h.status IN ('uploaded', 'failed', 'skipped')) "
            "ORDER BY m.size ASC LIMIT ?",
            (host, int(limit)),
        )

    def has_fetchable_source(self, media_id: int) -> bool:
        """Is there a mirror link that can be read without Doodstream's captcha?"""
        return bool(
            self.scalar(
                "SELECT COUNT(*) FROM media_hosts WHERE media_id = ? AND host != 'doodstream' "
                "AND status = 'uploaded' AND remote_id != ''",
                (int(media_id),),
                default=0,
            )
        )

    def uploaded_missing_host_count(self, host: str) -> int:
        return int(
            self.scalar(
                "SELECT COUNT(*) FROM media m WHERE m.status IN ('uploaded','downloaded') "
                "AND NOT EXISTS (SELECT 1 FROM media_hosts h WHERE h.media_id = m.id "
                "  AND h.host = ? AND h.status = 'uploaded')",
                (host,),
                default=0,
            )
        )

    # ------------------------------------------------------------------ jobs

    def enqueue(self, kind: str, media_id: int | None = None, payload: dict[str, Any] | None = None) -> int | None:
        """Queue a job unless an identical queued/running one already exists.

        The check and the insert are one statement: reading first and inserting
        after let two threads that asked at the same moment both find the queue
        empty and both add a job, which is how one row got two downloads and two
        full uploads of the same film.
        """
        payload_text = json.dumps(payload or {}, sort_keys=True, ensure_ascii=False)
        now = utcnow()
        cur = self.execute(
            "INSERT INTO jobs(kind, media_id, payload, created_at, updated_at) "
            "SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS ("
            "  SELECT 1 FROM jobs WHERE kind = ? AND IFNULL(media_id, -1) = ? AND payload = ? "
            "  AND status IN ('queued', 'running'))",
            (
                kind,
                media_id,
                payload_text,
                now,
                now,
                kind,
                -1 if media_id is None else media_id,
                payload_text,
            ),
        )
        if not cur.rowcount:
            return None
        return int(cur.lastrowid)

    def job(self, job_id: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM jobs WHERE id = ?", (job_id,))

    def claim_job(
        self,
        kind: str,
        node: str,
        lease_id: str | None = None,
        *,
        local_only: bool = False,
    ) -> dict[str, Any] | None:
        """Take the oldest queued job of ``kind``.

        ``local_only`` marks the caller as a local worker, the only one with the
        browser-grade TLS fingerprint a Cloudflare-protected site needs. A node
        claiming without it is handed nothing that is pinned to the sandbox,
        because those jobs would only fail there with the site's 403.
        """
        lease = lease_id or uuid.uuid4().hex
        now = utcnow()
        pinned = "" if local_only else "AND COALESCE(json_extract(payload, '$.local_only'), 0) = 0 "
        # A site whose pages rarely resolve would otherwise take every slot: the
        # per-site ``max_active`` keeps it to one while the rest of the queue
        # moves. Zero means no ceiling, which is what every other site wants.
        cap = (
            "(SELECT COALESCE(json_extract(s.config, '$.max_active'), 0) "
            "FROM media m LEFT JOIN sites s ON s.id = m.site_id WHERE m.id = jobs.media_id)"
        )
        running_for_site = (
            "(SELECT COUNT(*) FROM jobs j2 JOIN media m2 ON m2.id = j2.media_id "
            "WHERE j2.kind = jobs.kind AND j2.status = 'running' "
            "AND m2.site_id IS (SELECT site_id FROM media WHERE id = jobs.media_id))"
        )
        capped = f"AND ({cap} = 0 OR {cap} > {running_for_site}) "
        row = self.one(
            "UPDATE jobs SET status = 'running', node = ?, lease_id = ?, heartbeat_at = ?, "
            "attempts = attempts + 1, updated_at = ?, started_at = ?, error = '' "
            "WHERE id = (SELECT id FROM jobs WHERE kind = ? AND status = 'queued' "
            "AND (run_after = '' OR run_after <= ?) " + pinned + capped + "ORDER BY id LIMIT 1) "
            "RETURNING *",
            (node, lease, now, now, now, kind, now),
        )
        return row

    def heartbeat(self, job_id: int, lease_id: str, phase: str = "") -> None:
        sets = "heartbeat_at = ?, updated_at = ?"
        args: list[Any] = [utcnow(), utcnow()]
        if phase:
            sets += ", phase = ?"
            args.append(phase)
        args.extend([job_id, lease_id])
        self.execute(f"UPDATE jobs SET {sets} WHERE id = ? AND lease_id = ?", args)

    def claim_running_count(self, kind: str) -> int:
        return int(self.scalar("SELECT COUNT(*) FROM jobs WHERE kind = ? AND status = 'running'", (kind,), default=0))

    # ------------------------------------------------------------------ nodes

    def touch_node(self, name: str, kind: str = "worker", detail: dict | None = None) -> None:
        """Record that a worker node is alive, so the dashboard can list it."""
        if not name:
            return
        self.execute(
            "INSERT INTO nodes(name, kind, last_seen, detail) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET kind = excluded.kind, last_seen = excluded.last_seen, "
            "detail = excluded.detail",
            (
                name[:80],
                (kind or "worker")[:20],
                utcnow(),
                json.dumps(detail or {}, ensure_ascii=False)[:2000],
            ),
        )

    def nodes(self) -> list[dict[str, Any]]:
        rows = self.query("SELECT name, kind, last_seen, detail FROM nodes ORDER BY name")
        for row in rows:
            try:
                row["detail"] = json.loads(row["detail"] or "{}")
            except ValueError:
                row["detail"] = {}
        return rows

    def node_forget(self, name: str) -> None:
        self.execute("DELETE FROM nodes WHERE name = ?", (name,))

    def prune_nodes(self, *, days: int = 3) -> int:
        """Drop nodes that have said nothing for days, so the list stays readable."""
        return int(
            self.execute(
                "DELETE FROM nodes WHERE last_seen != '' AND last_seen < datetime('now', ?)",
                (f"-{int(days * 24)} hours",),
            ).rowcount
        )

    def node_last_activity(self) -> dict[str, str]:
        """Latest job timestamp per node, for nodes that never send heartbeats."""
        return {
            str(row["node"]): str(row["ts"] or "")
            for row in self.query("SELECT node, MAX(updated_at) AS ts FROM jobs WHERE node != '' GROUP BY node")
        }

    def node_running(self) -> dict[str, int]:
        return {
            str(row["node"]): int(row["n"])
            for row in self.query(
                "SELECT node, COUNT(*) AS n FROM jobs WHERE status = 'running' AND node != '' GROUP BY node"
            )
        }

    def job_done(self, job_id: int, lease_id: str = "") -> None:
        sql = "UPDATE jobs SET status = 'done', updated_at = ? WHERE id = ?"
        args: list[Any] = [utcnow(), job_id]
        if lease_id:
            sql += " AND lease_id = ?"
            args.append(lease_id)
        self.execute(sql, args)

    def job_fail(
        self,
        job_id: int,
        error: str,
        *,
        lease_id: str = "",
        retry: bool = True,
        max_attempts: int = 3,
        backoff_seconds: int = 120,
    ) -> str:
        job = self.job(job_id)
        if not job:
            return "missing"
        status = "queued" if (retry and int(job["attempts"]) < max_attempts) else "failed"
        wait = min(3600, backoff_seconds * max(1, int(job["attempts"]))) if status == "queued" else 0
        run_after = (datetime.now(UTC) + timedelta(seconds=wait)).isoformat(timespec="seconds") if wait else ""
        sql = (
            "UPDATE jobs SET status = ?, error = ?, updated_at = ?, node = '', lease_id = '', "
            "heartbeat_at = '', run_after = ? WHERE id = ?"
        )
        args: list[Any] = [status, (error or "")[:500], utcnow(), run_after, job_id]
        if lease_id:
            sql += " AND lease_id = ?"
            args.append(lease_id)
        self.execute(sql, args)
        return status

    def job_pin_local(self, job_id: int, reason: str, backoff_seconds: int = 60) -> None:
        """Hand a job back, pinned to the local worker, without spending an attempt.

        A node that cannot impersonate a browser gets a 403 from the site and
        would burn all three attempts on it. The sandbox can fetch it, so the
        job is queued again with the flag that keeps nodes away from it.
        """
        until = ""
        if backoff_seconds > 0:
            wait = max(30, min(3600, backoff_seconds))
            until = (datetime.now(UTC) + timedelta(seconds=wait)).isoformat(timespec="seconds")
        self.execute(
            "UPDATE jobs SET status = 'queued', node = '', lease_id = '', heartbeat_at = '', "
            "attempts = MAX(0, attempts - 1), run_after = ?, error = ?, updated_at = ?, "
            "payload = json_set(COALESCE(NULLIF(payload, ''), '{}'), '$.local_only', 1) WHERE id = ?",
            (until, (reason or "")[:500], utcnow(), job_id),
        )

    def requeue_failed(self, *, limit: int = 40, kinds: tuple[str, ...] = ("download", "upload")) -> int:
        """Put failed jobs back in the queue, newest first, a bounded number.

        A failure the operator has looked at should not need a click per row,
        and a retry storm is worse than the failure: the cap keeps one press to
        a single screenful.
        """
        marks = ", ".join("?" for _ in kinds)
        rows = self.query(
            f"SELECT id FROM jobs WHERE kind IN ({marks}) AND status = 'failed' ORDER BY id DESC LIMIT ?",
            (*kinds, max(1, int(limit))),
        )
        for row in rows:
            self.execute(
                "UPDATE jobs SET status = 'queued', error = '', node = '', lease_id = '', "
                "heartbeat_at = '', run_after = '', attempts = 0, updated_at = ? WHERE id = ?",
                (utcnow(), int(row["id"])),
            )
        return len(rows)

    def job_defer(self, job_id: int, reason: str, backoff_seconds: int = 300) -> None:
        """Put the job back to wait, without spending one of its attempts.

        Waiting for free space is not a failure: a job that is deferred ten
        times must still get its attempts when the disk frees up. The claim that
        set the lease is refunded here, so only real errors consume the budget.

        Re-queueing without a delay makes the worker claim the same job in a
        tight loop, which starves every other job and spins a CPU core.
        """
        until = ""
        if backoff_seconds > 0:
            wait = max(30, min(3600, backoff_seconds))
            until = (datetime.now(UTC) + timedelta(seconds=wait)).isoformat(timespec="seconds")
        self.execute(
            "UPDATE jobs SET status = 'queued', node = '', lease_id = '', heartbeat_at = '', "
            "attempts = MAX(0, attempts - 1), run_after = ?, error = ?, updated_at = ? WHERE id = ?",
            (until, (reason or "")[:500], utcnow(), job_id),
        )

    def job_counts(self) -> dict[str, dict[str, int]]:
        rows = self.query("SELECT kind, status, COUNT(*) AS n FROM jobs GROUP BY kind, status")
        out = {kind: {"queued": 0, "running": 0, "done": 0, "failed": 0} for kind in JOB_KINDS}
        for row in rows:
            out.setdefault(row["kind"], {"queued": 0, "running": 0, "done": 0, "failed": 0})[row["status"]] = int(
                row["n"]
            )
        return out

    def running_jobs(self, kind: str | None = None) -> list[dict[str, Any]]:
        if kind:
            return self.query("SELECT * FROM jobs WHERE status = 'running' AND kind = ? ORDER BY id", (kind,))
        return self.query("SELECT * FROM jobs WHERE status = 'running' ORDER BY id")

    def reset_stale_jobs(self, lease_seconds: int) -> int:
        """Requeue running jobs whose heartbeat is older than the lease."""
        cutoff = datetime.now(UTC).timestamp() - max(30, lease_seconds)
        stale: list[dict[str, Any]] = []
        for job in self.running_jobs():
            hb = job["heartbeat_at"] or job["updated_at"]
            try:
                ts = datetime.fromisoformat(hb).timestamp()
            except ValueError:
                ts = 0
            if ts < cutoff:
                stale.append(job)
        for job in stale:
            # The node died; another one should pick the work up at once.
            self.job_defer(job["id"], "lease expired", backoff_seconds=0)
        return len(stale)

    def expire_long_jobs(self, max_minutes: int) -> int:
        """Fail attempts that have been running far longer than any download takes.

        A jav.guru page whose player never resolves sat in a slot for nine hours
        while its worker kept heart-beating, so the queue looked idle and three
        slots were gone. The lease check cannot see this: the heartbeat is fresh
        because the same attempt is still alive. Returns how many were expired.
        """
        if max_minutes <= 0:
            return 0
        cutoff = (datetime.now(UTC) - timedelta(minutes=max_minutes)).isoformat(timespec="seconds")
        expired = 0
        for job in self.running_jobs():
            started = job.get("started_at") or job["updated_at"]
            if started and started >= cutoff:
                continue
            reason = f"gave up after {max_minutes} minutes"
            status = self.job_fail(int(job["id"]), reason, retry=False)
            media_id = int(job.get("media_id") or 0)
            if media_id:
                self.set_status(media_id, "failed" if status == "failed" else "pending", reason)
            expired += 1
        return expired

    def reset_all_running(self, reason: str = "control restart") -> int:
        jobs = self.running_jobs()
        for job in jobs:
            self.job_defer(job["id"], reason)
        return len(jobs)

    def dedupe_media(self, canonical: Callable[[str], str]) -> int:
        """Fold rows that point at the same video after URL canonicalization.

        A listing that mints a new tracking token per visit otherwise stores the
        same video again on every crawl. The winner is the row with the most
        remote copies, then the oldest, so mirrors are never thrown away.
        """
        rows = self.query(
            "SELECT m.id, m.page_url, m.status, m.created_at, "
            "(SELECT COUNT(*) FROM media_hosts h WHERE h.media_id = m.id "
            " AND h.status = 'uploaded') AS mirrors "
            "FROM media m ORDER BY m.id"
        )
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(canonical(str(row["page_url"] or "")), []).append(row)
        folded = 0
        for url, group in groups.items():
            if len(group) < 2 or not url:
                continue
            # A live row wins over one already retired, then the row that
            # already carries the canonical URL, then the one with mirrors.
            group.sort(
                key=lambda r: (
                    str(r["status"]) in ("duplicate", "invalid"),
                    str(r["page_url"]) != url,
                    -int(r["mirrors"] or 0),
                    str(r["created_at"] or ""),
                    int(r["id"]),
                )
            )
            keep = group[0]
            for row in group[1:]:
                media_id = int(row["id"])
                if str(row["status"]) not in ("invalid", "duplicate"):
                    self.job_fail_pending(media_id, "duplicate")
                    self.clear_hosts(media_id)
                    folded += 1
                # page_url is unique, so a loser has to let go of the canonical
                # URL before the winner can take it.
                self.update_media(
                    media_id,
                    page_url=f"{url}#dup-{media_id}",
                    status="duplicate",
                    error=f"duplicate of #{keep['id']}",
                )
            if str(keep["page_url"]) != url:
                self.update_media(int(keep["id"]), page_url=url)
        return folded

    def job_fail_pending(self, media_id: int, reason: str) -> int:
        """Cancel queued or running jobs for a row that will never be usable."""
        rows = self.query(
            "SELECT id FROM jobs WHERE media_id = ? AND status IN ('queued', 'running')",
            (media_id,),
        )
        for row in rows:
            self.job_fail(int(row["id"]), reason, retry=False)
        return len(rows)

    def note_repair(self, media_id: int) -> int:
        self.execute("UPDATE media SET repairs = repairs + 1, updated_at = ? WHERE id = ?", (utcnow(), media_id))
        return int(self.scalar("SELECT repairs FROM media WHERE id = ?", (media_id,), default=0))

    def clear_repairs(self, media_id: int) -> None:
        self.execute("UPDATE media SET repairs = 0, updated_at = ? WHERE id = ?", (utcnow(), media_id))

    def uploading_media_ids(self, window_seconds: int = 300) -> set[int]:
        """Rows whose file an upload still needs: running now or due shortly.

        A purge that takes one of these files hands the uploader an empty path
        and the row has to be fetched again, which is how the same video was
        downloaded four times.
        """
        soon = (datetime.now(UTC) + timedelta(seconds=int(window_seconds))).isoformat(timespec="seconds")
        rows = self.query(
            "SELECT DISTINCT media_id FROM jobs WHERE kind = 'upload' AND media_id IS NOT NULL "
            "AND (status = 'running' OR (status = 'queued' AND (run_after = '' OR run_after <= ?)))",
            (soon,),
        )
        return {int(row["media_id"]) for row in rows}

    def trim_jobs(self, kind: str, keep: int) -> int:
        """Trim the queued tail beyond ``keep`` for a kind. Returns removed count."""
        queued = int(self.scalar("SELECT COUNT(*) FROM jobs WHERE kind = ? AND status = 'queued'", (kind,), default=0))
        if queued <= keep:
            return 0
        excess = queued - keep
        self.execute(
            "DELETE FROM jobs WHERE id IN (SELECT id FROM jobs WHERE kind = ? AND status = 'queued' "
            "ORDER BY id DESC LIMIT ?)",
            (kind, excess),
        )
        return excess

    def prune_jobs(self, done_keep: int = 2000) -> int:
        return int(
            self.execute(
                "DELETE FROM jobs WHERE id IN (SELECT id FROM jobs WHERE status IN ('done','failed') "
                "ORDER BY id DESC LIMIT -1 OFFSET ?)",
                (int(done_keep),),
            ).rowcount
        )

    # ---------------------------------------------------------------- events

    def event(self, kind: str, message: str, level: str = "info", meta: dict | None = None) -> None:
        text = errors.scrub(message) or kind
        if self._bump_recent_event(kind, level, text):
            return
        self.execute(
            "INSERT INTO events(ts, level, kind, message, meta) VALUES(?, ?, ?, ?, ?)",
            (
                utcnow(),
                level,
                kind,
                text,
                json.dumps(meta or {}, ensure_ascii=False),
            ),
        )

    def _bump_recent_event(self, kind: str, level: str, text: str) -> bool:
        """Count a repeat of the last ten minutes instead of printing it again.

        One source site with a broken player wrote five hundred identical error
        lines in an hour, which buried everything else on the dashboard. The
        first line stays where it is and carries the tally.
        """
        minutes = self._setting_int("event_collapse_minutes", 10)
        if minutes <= 0:
            return False
        sig = errors.signature(text)
        since = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        for row in self.query(
            "SELECT id, message, meta FROM events WHERE kind = ? AND level = ? AND ts > ? ORDER BY id DESC LIMIT 40",
            (kind, level, since),
        ):
            if errors.signature(row["message"]) != sig:
                continue
            try:
                meta = json.loads(row["meta"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            meta["count"] = int(meta.get("count") or 1) + 1
            meta["last"] = utcnow()
            self.execute(
                "UPDATE events SET ts = ?, meta = ? WHERE id = ?",
                (utcnow(), json.dumps(meta, ensure_ascii=False), int(row["id"])),
            )
            return True
        return False

    def _setting_int(self, key: str, default: int) -> int:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        if not row:
            return default
        try:
            return int(json.loads(row["value"]))
        except (TypeError, ValueError, json.JSONDecodeError):
            return default

    def events(self, limit: int = 100, after_id: int = 0, kind: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE id > ?"
        args: list[Any] = [int(after_id)]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        rows = self.query(sql, args)
        for row in rows:
            try:
                row["meta"] = json.loads(row["meta"])
            except json.JSONDecodeError:
                row["meta"] = {}
        return rows

    def prune_events(self, keep: int = 5000) -> None:
        self.execute(
            "DELETE FROM events WHERE id IN (SELECT id FROM events ORDER BY id DESC LIMIT -1 OFFSET ?)",
            (int(keep),),
        )

    # -------------------------------------------------------------- catalogue

    def import_media(self, rows: Iterable[dict[str, Any]]) -> int:
        """Insert cloud rows keeping their ids. Existing page_urls are skipped."""
        imported = 0
        with self._write_lock:
            for row in rows:
                try:
                    cur = self.execute(
                        "INSERT INTO media(id, page_url, url, title, tags, filename, kind, size, duration, "
                        "status, thumb_url, thumb_splash, content_type, error, source, views, remote_views, "
                        "bytes_done, created_at, updated_at) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(page_url) DO NOTHING",
                        (
                            row.get("id"),
                            row.get("page_url") or row.get("url"),
                            row.get("url") or "",
                            row.get("title") or "",
                            row.get("tags") or "",
                            row.get("filename") or "",
                            row.get("kind") or "stream",
                            int(row.get("size") or 0),
                            float(row.get("duration") or 0),
                            row.get("status") or "pending",
                            row.get("thumb_url") or "",
                            1 if row.get("thumb_splash") else 0,
                            row.get("content_type") or "",
                            row.get("error") or "",
                            row.get("source") or "",
                            int(row.get("views") or 0),
                            int(row.get("remote_views") or 0),
                            int(row.get("bytes_done") or 0),
                            row.get("created_at") or utcnow(),
                            row.get("updated_at") or utcnow(),
                        ),
                    )
                    if cur.rowcount:
                        imported += 1
                except sqlite3.IntegrityError:
                    continue
        return imported

    def public_media(
        self,
        *,
        page: int = 1,
        limit: int = 24,
        q: str | None = None,
        tag: str | None = None,
        sort: str = "latest",
    ) -> tuple[list[dict[str, Any]], int]:
        """Catalogue rows: media with at least one mirrored host."""
        where = list(_PUBLIC_WHERE)
        args: list[Any] = []
        if q:
            where.append("(m.title LIKE ? OR m.tags LIKE ?)")
            args.extend([f"%{q}%", f"%{q}%"])
        if tag:
            # The site filters on the canonical tag, which the source spelling
            # ("jav", "91porna", "big-boobs") never matches directly.
            where.append(f"EXISTS (SELECT 1 FROM json_each({_TAGS_JSON}) j WHERE lower(j.value) = lower(?))")
            args.append(tag)
        clause = " AND ".join(where)
        order = {
            "latest": "m.created_at DESC, m.id DESC",
            "old": "m.created_at ASC, m.id ASC",
            "best": f"{_POPULAR_EXPR} DESC, m.id DESC",
            "top": f"{_RANK_EXPR} DESC, m.id DESC",
        }.get(sort, "m.created_at DESC, m.id DESC")
        total = int(self.scalar(f"SELECT COUNT(*) FROM media m WHERE {clause}", args, default=0))
        limit = max(1, min(100, int(limit)))
        page = max(1, int(page))
        rows = self.query(
            f"SELECT m.* FROM media m WHERE {clause} ORDER BY {order} LIMIT ? OFFSET ?",
            (*args, limit, (page - 1) * limit),
        )
        return rows, total

    def public_item(self, media_id: int) -> dict[str, Any] | None:
        return self.one(
            "SELECT * FROM media WHERE id = ? AND status IN ('uploaded','purged','downloaded','uploading')",
            (media_id,),
        )

    def catalogue_coverage(self) -> dict[str, int]:
        rows = self.query(
            "SELECT m.id, COUNT(DISTINCT h.host) AS hosts FROM media m "
            "JOIN media_hosts h ON h.media_id = m.id AND h.status = 'uploaded' "
            "GROUP BY m.id"
        )
        per_host = {
            row["host"]: int(row["n"])
            for row in self.query("SELECT host, COUNT(*) AS n FROM media_hosts WHERE status = 'uploaded' GROUP BY host")
        }
        playable = len(rows)
        both = sum(1 for row in rows if int(row["hosts"]) >= 2)
        all_hosts = sum(1 for row in rows if int(row["hosts"]) >= 3)
        # One number per public slot, in the order hosts.PUBLIC_SLOTS fixes.
        from .hosts import PUBLIC_SLOTS  # local: hosts imports this module

        out = {
            "total": playable,
            **{slot: per_host.get(host, 0) for slot, host in PUBLIC_SLOTS.items()},
            "backup": per_host.get("byse_backup", 0),
            "both": both,
            "all_hosts": all_hosts,
        }
        out["hosts"] = per_host
        return out

    def tag_counts(self, limit: int = 24) -> list[dict[str, Any]]:
        """Canonical tags by number of playable videos, for the chip row."""
        cached = getattr(self, "_tag_cache", None)
        stamp = time.monotonic()
        if cached and stamp - cached[0] < 120 and cached[2] >= limit:
            return cached[1][:limit]
        clause = " AND ".join(_PUBLIC_WHERE)
        rows = self.query(
            "SELECT j.value AS tag, COUNT(*) AS n FROM media m, "
            f"json_each({_TAGS_JSON}) j "
            f"WHERE {clause} GROUP BY j.value ORDER BY n DESC, j.value ASC LIMIT ?",
            (max(24, int(limit)),),
        )
        counts = [{"tag": str(row["tag"]), "count": int(row["n"])} for row in rows]
        self._tag_cache = (stamp, counts, max(24, int(limit)))
        return counts[:limit]

    def related(self, media_id: int, limit: int = 12) -> list[dict[str, Any]]:
        """Videos sharing the most canonical tags with one, newest and best first."""
        row = self.one("SELECT tags_canon FROM media WHERE id = ?", (int(media_id),))
        if not row:
            return []
        mine = tagtable.load(row.get("tags_canon"))[:6]
        limit = max(1, min(24, int(limit)))
        clause = " AND ".join(_PUBLIC_WHERE)
        if not mine:
            rows, _ = self.public_media(limit=limit, sort="top")
            return rows
        marks = ",".join("?" for _ in mine)
        rows = self.query(
            "SELECT * FROM ("
            f"  SELECT m.*, (SELECT COUNT(*) FROM json_each({_TAGS_JSON}) j WHERE j.value IN ({marks})) AS shared,"
            f"    ({_RANK_EXPR}) AS rank_score"
            f"  FROM media m WHERE {clause} AND m.id != ?"
            ") WHERE shared > 0 ORDER BY shared DESC, rank_score DESC, id DESC LIMIT ?",
            (*mine, int(media_id), limit),
        )
        return rows

    def queue_overview(self, pending: int) -> dict[str, int]:
        jobs = self.job_counts()
        out: dict[str, int] = {}
        for kind in JOB_KINDS:
            row = dict(jobs.get(kind, {}))
            out[kind] = row
        return out

    # -------------------------------------------------------------- overview

    def stats(self) -> dict[str, Any]:
        media = self.media_counts()
        return {
            "media": media,
            "media_total": self.media_total(),
            "jobs": self.job_counts(),
            "sites": len(self.sites()),
            "media_hosts": {
                row["host"]: int(row["n"])
                for row in self.query(
                    "SELECT host, COUNT(*) AS n FROM media_hosts WHERE status = 'uploaded' GROUP BY host"
                )
            },
        }
