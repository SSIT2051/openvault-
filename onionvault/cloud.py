"""Cloud catalogue mirrors: Supabase (PostgREST or Management API) and Turso/libSQL.

The public site keeps serving from these tables, so the control plane writes the
same columns it already reads: one row per media plus the per-hoster ids.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

import requests

from . import tags
from .config import Settings
from .db import Db, utcnow

# cloud column -> (host, local field) for per-hoster mirrors
HOST_COLUMNS = {
    "doodstream": {
        "remote_id": "remote_code",
        "url": "remote_url",
    },
    "streamtape": {
        "remote_id": "streamtape_id",
        "url": "streamtape_url",
        "page": "streamtape_remote_id",
    },
    "upvid": {
        "remote_id": "upvid_id",
        "url": "upvid_url",
        "page": "upvid_page",
        "thumb": "upvid_thumb",
    },
    # Retired rows only: the third host slot belongs to Byse now, but a link
    # already published under these columns keeps playing.
    "hoster3": {
        "remote_id": "vidmoly_id",
        "url": "vidmoly_url",
        "embed": "vidmoly_embed",
    },
    "byse": {
        "remote_id": "byse_id",
        "url": "byse_url",
        "embed": "byse_embed",
    },
    "byse_backup": {
        "remote_id": "byse_backup_id",
        "url": "byse_backup_url",
        "embed": "byse_backup_embed",
    },
}

PUBLIC_STATUSES = ("uploaded", "purged", "downloaded", "uploading")


class CloudError(RuntimeError):
    pass


class Turso:
    """Minimal libSQL HTTP pipeline client."""

    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.token = token

    def _pipeline(self, statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
        payload = {"requests": [*statements, {"type": "close"}]}
        resp = requests.post(
            f"{self.url}/v2/pipeline",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            data=json.dumps(payload),
            timeout=120,
        )
        if resp.status_code >= 400:
            raise CloudError(f"turso HTTP {resp.status_code}: {resp.text[:200]}")
        results = resp.json().get("results", [])
        out: list[dict[str, Any]] = []
        for item in results:
            if item.get("type") == "error":
                raise CloudError(f"turso SQL error: {item.get('error')}")
            if "response" in item:
                result = item["response"].get("result", {})
                cols = [col["name"] for col in result.get("cols", [])]
                rows = [
                    {
                        cols[index]: (cell.get("value") if isinstance(cell, dict) else cell)
                        for index, cell in enumerate(raw)
                    }
                    for raw in result.get("rows", [])
                ]
                out.append({"cols": cols, "rows": rows})
        return out

    def query(self, sql: str, args: list[Any] | None = None) -> list[dict[str, Any]]:
        statement = {"type": "execute", "stmt": {"sql": sql}}
        if args:
            statement["stmt"]["args"] = [_arg(value) for value in args]
        result = self._pipeline([statement])
        return result[0]["rows"] if result else []

    def execute_many(self, statements: list[tuple[str, list[Any]]]) -> int:
        if not statements:
            return 0
        batch = [
            {"type": "execute", "stmt": {"sql": sql, "args": [_arg(v) for v in args]}}
            for sql, args in statements
        ]
        self._pipeline(batch)
        return len(batch)


def _arg(value: Any) -> dict[str, Any]:
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": str(int(value))}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    return {"type": "text", "value": str(value)}


class Supabase:
    """PostgREST when a service key exists, Management API SQL otherwise."""

    def __init__(
        self,
        url: str,
        key: str,
        table: str,
        project: str,
        mgmt_token: str,
        mgmt_url: str = "https://api.supabase.com",
    ):
        self.url = url.rstrip("/")
        self.key = key
        self.table = table
        self.project = project
        self.mgmt_token = mgmt_token
        self.mgmt_url = mgmt_url.rstrip("/")

    @property
    def mode(self) -> str:
        if self.key and self.url:
            return "rest"
        if self.mgmt_token and self.project:
            return "mgmt"
        return ""

    def query(self, sql: str) -> list[dict[str, Any]]:
        if self.mode != "mgmt":
            raise CloudError("management API token not configured")
        resp = requests.post(
            f"{self.mgmt_url}/v1/projects/{self.project}/database/query",
            headers={"Authorization": f"Bearer {self.mgmt_token}", "Content-Type": "application/json"},
            data=json.dumps({"query": sql}),
            timeout=180,
        )
        if resp.status_code >= 400:
            raise CloudError(f"supabase mgmt {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        return data if isinstance(data, list) else []

    def select(self, limit: int, offset: int) -> list[dict[str, Any]]:
        if self.mode == "rest":
            resp = requests.get(
                f"{self.url}/rest/v1/{self.table}",
                params={"select": "*", "order": "id.asc", "limit": limit, "offset": offset},
                headers={"apikey": self.key, "Authorization": f"Bearer {self.key}"},
                timeout=120,
            )
            if resp.status_code >= 400:
                raise CloudError(f"supabase {resp.status_code}: {resp.text[:200]}")
            return resp.json()
        return self.query(
            f"select * from {self.table} order by id asc limit {int(limit)} offset {int(offset)}"
        )

    def upsert(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        if self.mode == "rest":
            resp = requests.post(
                f"{self.url}/rest/v1/{self.table}",
                params={"on_conflict": "id"},
                headers={
                    "apikey": self.key,
                    "Authorization": f"Bearer {self.key}",
                    "Content-Type": "application/json",
                    "Prefer": "resolution=merge-duplicates,return=minimal",
                },
                data=json.dumps(rows, ensure_ascii=False, default=str),
                timeout=180,
            )
            if resp.status_code >= 400:
                raise CloudError(f"supabase upsert {resp.status_code}: {resp.text[:200]}")
            return len(rows)
        statement = _upsert_sql(self.table, rows)
        self.query(statement)
        return len(rows)


class CloudSync:
    def __init__(self, db: Db, settings: Settings):
        self.db = db
        self.settings = settings

    # ------------------------------------------------------------- backends

    def supabase(self) -> Supabase:
        return Supabase(
            self.settings.str("supabase_url") or os.environ.get("SUPABASE_URL", ""),
            self.settings.str("supabase_key") or os.environ.get("SUPABASE_KEY", ""),
            self.settings.str("supabase_table") or "onionvault_media",
            self.settings.str("supabase_project") or os.environ.get("SUPABASE_PROJECT", ""),
            self.settings.str("supabase_mgmt_token") or os.environ.get("SUPABASE_ACCESS_TOKEN", ""),
            self.settings.str("supabase_mgmt_url") or "https://api.supabase.com",
        )

    def turso(self) -> Turso | None:
        url = self.settings.str("turso_url") or os.environ.get("TURSO_URL", "")
        token = (
            self.settings.str("turso_token")
            or os.environ.get("TURSO_TOKEN", "")
            or _token_file(os.environ.get("TURSO_TOKEN_FILE", "/tmp/turso-db-dbtoken"))
        )
        if not url or not token:
            return None
        return Turso(url, token)

    def configured(self) -> bool:
        return bool(self.supabase().mode) or self.turso() is not None

    def status(self) -> dict[str, Any]:
        supabase = self.supabase()
        turso = self.turso()
        return {
            "supabase": {"mode": supabase.mode, "table": supabase.table, "ok": bool(supabase.mode)},
            "turso": {"ok": turso is not None, "url": turso.url if turso else ""},
        }

    # ------------------------------------------------------------- row shape

    def cloud_row(self, media: dict[str, Any], host_rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
        row: dict[str, Any] = {
            "id": int(media["id"]),
            "url": media.get("url") or "",
            "page_url": media.get("page_url") or "",
            "title": media.get("title") or "",
            "tags": media.get("tags") or "",
            "tags_canon": media.get("tags_canon")
            or tags.store(media.get("tags") or "", media.get("title") or "", media.get("source") or ""),
            "filename": media.get("filename") or "",
            "status": media.get("status") or "pending",
            "kind": media.get("kind") or "stream",
            "size": int(media.get("size") or 0),
            "site_id": media.get("site_id"),
            "source": media.get("source") or "",
            "local_path": "",
            "content_type": media.get("content_type") or "",
            "error": media.get("error") or "",
            "bytes_done": int(media.get("bytes_done") or 0),
            "thumb_url": media.get("thumb_url") or "",
            "thumb_splash": bool(media.get("thumb_splash")),
            "duration": float(media.get("duration") or 0),
            "remote_views": int(media.get("remote_views") or 0),
            "created_at": media.get("created_at") or utcnow(),
            "updated_at": media.get("updated_at") or utcnow(),
        }
        for host, columns in HOST_COLUMNS.items():
            host_row = host_rows.get(host) or {}
            for field, column in columns.items():
                value = host_row.get(field) or ""
                if host == "streamtape" and field == "page":
                    value = host_row.get("remote_id") or ""
                if host == "hoster3" and field == "embed" and not value:
                    # A keyless upload page doubles as its open target.
                    value = host_row.get("url") or ""
                row[column] = value
        return row

    def _local_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row.get("id"),
            "url": row.get("url") or "",
            "page_url": row.get("page_url") or "",
            "title": row.get("title") or "",
            "tags": row.get("tags") or "",
            "tags_canon": row.get("tags_canon") or "",
            "filename": row.get("filename") or "",
            "status": row.get("status") or "pending",
            "kind": row.get("kind") or "stream",
            "size": row.get("size") or 0,
            "site_id": row.get("site_id"),
            "source": row.get("source") or "",
            "content_type": row.get("content_type") or "",
            "error": row.get("error") or "",
            "bytes_done": row.get("bytes_done") or 0,
            "thumb_url": row.get("thumb_url") or "",
            "thumb_splash": row.get("thumb_splash"),
            "duration": row.get("duration") or 0,
            "remote_views": row.get("remote_views") or 0,
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    # ---------------------------------------------------------------- import

    def bootstrap(self, *, limit: int = 0, source: str = "supabase") -> dict[str, Any]:
        """Pull cloud rows into the local database (ids preserved)."""
        rows: list[dict[str, Any]] = []
        if source == "turso":
            turso = self.turso()
            if turso is None:
                raise CloudError("turso not configured")
            offset = 0
            while True:
                batch = turso.query(
                    f"select * from {self.settings.str('supabase_table') or 'onionvault_media'} "
                    f"order by id asc limit 1000 offset {offset}"
                )
                if not batch:
                    break
                rows.extend(batch)
                offset += len(batch)
                if limit and len(rows) >= limit:
                    break
        else:
            supabase = self.supabase()
            if not supabase.mode:
                raise CloudError("supabase not configured")
            offset = 0
            while True:
                batch = supabase.select(1000, offset)
                if not batch:
                    break
                rows.extend(batch)
                offset += len(batch)
                if limit and len(rows) >= limit:
                    break
        imported = self.db.import_media(self._local_row(row) for row in rows)
        hosts_imported = self.import_hosts(rows)
        sites = self.import_sites(rows)
        self.db.event(
            "sync",
            f"Bootstrap from {source}: {imported} new rows, {hosts_imported} mirrors, {sites} sites",
            meta={"source": source, "rows": len(rows)},
        )
        return {
            "source": source,
            "fetched": len(rows),
            "imported": imported,
            "mirrors": hosts_imported,
            "sites": sites,
        }

    def import_hosts(self, rows: Iterable[dict[str, Any]]) -> int:
        count = 0
        for row in rows:
            media_id = row.get("id")
            if media_id is None:
                continue
            for host, columns in HOST_COLUMNS.items():
                remote_id = _text(row.get(columns["remote_id"]))
                if not remote_id:
                    continue
                existing = self.db.one(
                    "SELECT 1 FROM media_hosts WHERE media_id = ? AND host = ?", (media_id, host)
                )
                if existing:
                    continue
                self.db.set_host(
                    int(media_id),
                    host,
                    remote_id=remote_id,
                    url=_text(row.get(columns.get("url", ""))),
                    embed=_text(row.get(columns.get("embed", ""))),
                    page=_text(row.get(columns.get("page", ""))),
                    thumb=_text(row.get(columns.get("thumb", ""))),
                )
                count += 1
        return count

    def import_sites(self, rows: Iterable[dict[str, Any]]) -> int:
        """Recreate one crawlable site per origin seen in the imported pages."""
        created = 0
        origins: set[str] = set()
        for row in rows:
            try:
                parsed = urlparse(str(row.get("page_url") or row.get("url") or ""))
            except ValueError:
                continue
            if parsed.scheme in {"http", "https"} and parsed.netloc:
                origins.add(f"{parsed.scheme}://{parsed.netloc}/")
        for origin in sorted(origins):
            if self.db.one("SELECT id FROM sites WHERE url = ?", (origin,)):
                continue
            self.db.add_site(origin, adapter="generic", depth=-1, max_pages=0, note="imported")
            created += 1
        return created

    # ------------------------------------------------------------------ push

    def sync(self, db: Db | None = None, *, limit: int | None = None) -> dict[str, Any]:
        db = db or self.db
        batch = limit or self.settings.int("sync_batch")
        # Rows that already reached the cloud and have changed since come
        # first: a fresh upload must not queue behind the whole backfill.
        pending = db.query(
            "SELECT * FROM media WHERE synced_at = '' OR updated_at > synced_at "
            "ORDER BY CASE WHEN synced_at = '' THEN 1 ELSE 0 END, updated_at ASC LIMIT ?",
            (int(batch),),
        )
        if not pending:
            return {"pushed": 0, "backends": []}
        rows = []
        for media in pending:
            rows.append(self.cloud_row(media, db.hosts_for(int(media["id"]))))
        pushed = 0
        backends: list[str] = []
        supabase = self.supabase()
        if supabase.mode:
            pushed = supabase.upsert(rows)
            backends.append(f"supabase:{supabase.mode}")
        turso = self.turso()
        if turso is not None:
            statements = [(sql, args) for sql, args in _upsert_statements(self.settings.str("supabase_table") or "onionvault_media", rows)]
            turso.execute_many(statements)
            backends.append("turso")
        stamp = utcnow()
        for media in pending:
            db.update_media(int(media["id"]), synced_at=stamp)
        return {"pushed": max(pushed, len(rows) if "turso" in backends else 0), "backends": backends}


def _text(value: Any) -> str:
    """Cloud cells arrive as text or null; treat placeholder strings as empty."""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"none", "null", "nan"} else text


def _token_file(path: str) -> str:
    try:
        return open(os.path.expanduser(path)).read().strip()
    except OSError:
        return ""


def _sql_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        # Postgres has a real boolean column; 1 there is an integer literal
        # and fails the insert, while SQLite accepts true/false since 3.23.
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def _upsert_sql(table: str, rows: list[dict[str, Any]]) -> str:
    columns = list(rows[0].keys())
    values = ",".join(
        "(" + ",".join(_sql_value(row.get(col)) for col in columns) + ")" for row in rows
    )
    updates = ",".join(f"{col} = excluded.{col}" for col in columns if col != "id")
    return (
        f"insert into {table} ({','.join(columns)}) values {values} "
        f"on conflict(id) do update set {updates}"
    )


def _upsert_statements(table: str, rows: list[dict[str, Any]]):
    columns = list(rows[0].keys())
    sql = (
        f"insert into {table} ({','.join(columns)}) values ("
        + ",".join("?" for _ in columns)
        + ") on conflict(id) do update set "
        + ",".join(f"{col} = excluded.{col}" for col in columns if col != "id")
    )
    for row in rows:
        yield sql, [row.get(col) for col in columns]


def publish_origin(settings: Settings) -> dict[str, Any]:
    """Write this machine's public address into the Cloudflare KV pointer.

    A resumed sandbox is given a new hostname, so anything that stored the old
    one goes quiet without failing: the worker proxy falls back to the mirror
    and the cron keeper pings a name that no longer resolves. Republishing on
    boot is what keeps that pointer honest.
    """
    token = settings.str("cloudflare_api_token").strip()
    account = settings.str("cloudflare_account_id").strip()
    namespace = settings.str("cloudflare_kv_namespace").strip()
    base = settings.str("public_base_url").strip().rstrip("/")
    if not (token and account and namespace and base):
        return {"ok": False, "reason": "cloudflare origin pointer is not configured"}
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/{account}"
        f"/storage/kv/namespaces/{namespace}/values/origin"
    )
    try:
        response = requests.put(
            url,
            data=base,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
            timeout=20,
        )
    except requests.RequestException as error:
        return {"ok": False, "reason": f"{type(error).__name__}: {error}"[:200]}
    if not response.ok:
        return {"ok": False, "reason": f"HTTP {response.status_code}: {response.text[:160]}"}
    return {"ok": True, "origin": base}
