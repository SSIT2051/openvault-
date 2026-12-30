"""FastAPI app: admin API, dashboard, worker protocol and the public catalogue."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import (
    __version__,
    backup,
    botauth,
    cloud,
    console,
    download,
    hosts,
    links,
    sites,
    tags,
    thumbs,
    tools,
    vps,
)
from . import (
    auth as auth_mod,
)
from .advisor import Advisor
from .cloud import CloudSync
from .config import (
    SECRET_KEYS,
    Settings,
    db_path,
    ensure_dirs,
    home_dir,
    media_dir,
)
from .db import Db, utcnow
from .maintenance import Maintenance
from .pipeline import NODE_LOCAL, Pipeline
from .storage import Storage, human

STATIC_DIR = Path(__file__).parent / "static"

# A visitor upload lands on these two hosters only; Byse is for the crawler.
PUBLIC_UPLOAD_HOSTS = ("streamtape", "doodstream")

ALLOWED_UPLOAD_SUFFIXES = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".ts"}
CORS_HEADERS = {"access-control-allow-origin": "*"}
PUBLIC_PREFIXES = (
    "/api/public/",
    "/api/health",
    "/api/worker/",
    "/api/login",
    "/static/",
    "/.well-known/",
    "/favicon.ico",
    "/robots.txt",
)


class AppState:
    """Everything the app needs, built once per process."""

    def __init__(self, home: str | Path | None = None):
        self.home = ensure_dirs(home or home_dir())
        self.db = Db(db_path(self.home))
        self.settings = Settings(self.db)
        self.storage = Storage(self.db, self.settings, media_dir(self.home))
        self.cloud = CloudSync(self.db, self.settings)
        self.advisor = Advisor(self.db, self.settings)
        self.pipeline = Pipeline(self.db, self.settings, self.storage, media_dir(self.home), advisor=self.advisor)
        self.maintenance = Maintenance(self.db, self.settings, self.storage, pipeline=self.pipeline, cloud=self.cloud)
        self.auth = auth_mod.Auth(self.db, self.settings, str(self.home))
        if not self.auth.bootstrap_from_env():
            if self.auth.ensure_password():
                self.db.event(
                    "auth",
                    "generated first admin password, see admin_password.txt",
                    level="warn",
                )
        self.worker_token = auth_mod.worker_token(str(self.home))
        # Visitor uploads are rate limited per address; the counter lives with
        # the app so a test never inherits another test's hits.
        self.upload_hits: dict[str, list[float]] = {}
        self.upload_lock = threading.Lock()
        # Last hostname this process republished, so a setting that will not
        # persist cannot make every request spend a KV write.
        self._learned_host = ""
        self.db.event("app", f"OnionVault {__version__} started")

    def start_workers(self) -> None:
        if self.settings.bool("autostart_pipeline"):
            self.pipeline.start()
            self.maintenance.start()

    def shutdown(self) -> None:
        self.pipeline.stop()
        self.maintenance.stop()


def _needs_the_local_worker(error: str) -> bool:
    """Whether a node failed for a reason only this machine can get past.

    A small node runs out of memory on a multi-gigabyte file: the kernel kills
    yt-dlp, and handing the same row back to it just kills it again until the
    attempts are gone and the row is lost. The control plane has the disk and
    the memory, so the row is pinned there instead.
    """
    lowered = error.lower()
    if "impersonate target" in lowered:
        return True
    return any(needle in lowered for needle in ("signal: killed", "out of memory", "cannot allocate memory", "oom"))


def _transport_flake(error: str) -> bool:
    lowered = error.lower()
    return any(
        needle in lowered for needle in ("connection reset", "connection aborted", "broken pipe", "unexpected eof")
    )


def _is_local_node(settings, node: str) -> bool:
    """Whether this claim comes from the worker that shares the control plane."""
    local = {NODE_LOCAL, settings.str("node_name").strip().lower()} - {""}
    return node.strip().lower() in local


RUNTIME_HOST_SUFFIX = ".prod-runtime.all-hands.dev"


def _learn_public_host(state, request: Request) -> None:
    """Follow the sandbox to the hostname it was given on this resume.

    A resumed sandbox comes back on a new name, and the address stored for the
    Cloudflare proxy then points at a name nobody answers on. The keeper's ping
    arrives through that proxy, so the Host header is the live address; taking it
    from there keeps the pointer correct without anyone having to notice.

    The pointer write costs a Cloudflare KV put, and the free tier's 1,000 a day
    are shared, so a host is published once. A setting that will not persist
    used to make every single request republish the same address, which is one
    way to spend a day's budget in half an hour.
    """
    host = (request.headers.get("host") or "").split(":")[0].strip().lower()
    if not host.endswith(RUNTIME_HOST_SUFFIX):
        return
    seen = getattr(state, "_learned_host", "")
    if host == seen:
        return
    current = urlparse(state.settings.str("public_base_url")).netloc.lower()
    if host == current:
        state._learned_host = host
        return
    state._learned_host = host
    base = f"https://{host}"
    state.settings.set_many({"public_base_url": base})
    threading.Thread(target=cloud.publish_origin, args=(state.settings,), daemon=True).start()
    state.db.event("keepalive", "moved to the new public address", meta={"origin": base})


def create_app(state: AppState | None = None) -> FastAPI:
    state = state or AppState()
    # Twenty-four cards a page, one catalogue lookup each: cheap, but it was paid
    # again for every picture on every visit. Kept per app so a test never reads
    # another test's rows.
    thumb_rows: dict[int, tuple[float, dict]] = {}

    def thumb_row(media_id: int) -> dict | None:
        now = time.time()
        hit = thumb_rows.get(int(media_id))
        if hit and now - hit[0] < 120.0:
            return hit[1]
        row = state.db.public_item(int(media_id))
        if row:
            if len(thumb_rows) > 4096:
                thumb_rows.clear()
            thumb_rows[int(media_id)] = (now, row)
        return row

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        state.start_workers()
        # The pointer is published on every boot: a resumed sandbox is already
        # on a new address before the first ping can correct it.
        threading.Thread(target=cloud.publish_origin, args=(state.settings,), daemon=True).start()
        try:
            yield
        finally:
            state.shutdown()

    app = FastAPI(
        title="OnionVault",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.ov = state
    app.state.console = console.mount_console(
        app,
        state.home,
        authorize=lambda ws: (ws.client is not None and ws.client.host in {"127.0.0.1", "::1"})
        or bool(state.auth.verify(ws.cookies.get(auth_mod.COOKIE))),
    )

    # ------------------------------------------------------------- middleware

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if path.startswith(PUBLIC_PREFIXES) or path in {"/login", "/api/login", "/api/health"}:
            return await call_next(request)
        # The console is a remote keyboard, so it stays behind the login -- except
        # for a probe on this machine, which is what proves the bridge works.
        loopback = request.client is not None and request.client.host in {"127.0.0.1", "::1"}
        if path.startswith(console.CONSOLE_PREFIX) and loopback:
            return await call_next(request)
        user = state.auth.verify(request.cookies.get(auth_mod.COOKIE))
        if user:
            request.state.user = user
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse({"detail": "not authenticated"}, status_code=401)
        return RedirectResponse("/login", status_code=303)

    @app.middleware("http")
    async def asset_freshness(request: Request, call_next):
        """The dashboard is updated in place, so a cached app.js hides new panels."""
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["cache-control"] = "no-cache"
        # The public site runs on Pages and posts uploads to this origin, so
        # every public answer -- errors included -- has to carry CORS.
        if request.url.path.startswith("/api/public/"):
            response.headers["access-control-allow-origin"] = "*"
            response.headers["access-control-allow-headers"] = "*"
        return response

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get(botauth.DIRECTORY_PATH)
    def bot_auth_directory():
        """The public half of the signing key, fetched by hosts that verify us."""
        signer = botauth.Signer.from_settings(state.settings)
        if signer is None:
            raise HTTPException(status_code=404, detail="web bot auth is off")
        return JSONResponse(signer.directory(), headers={"Cache-Control": "public, max-age=300"})

    @app.get("/api/bot-auth")
    def bot_auth_status():
        """Whether we announce ourselves, with which key, and a signed sample."""
        return botauth.status(state.settings)

    # ------------------------------------------------------------ auth routes

    @app.get("/login")
    def login_page():
        return FileResponse(STATIC_DIR / "login.html")

    @app.post("/api/login")
    async def api_login(request: Request):
        payload = await _json(request)
        username = str(payload.get("username") or "")
        password = str(payload.get("password") or "")
        if not state.auth.password_set():
            raise HTTPException(status_code=409, detail="no admin password set")
        client = getattr(request.client, "host", "") or ""
        keys = (f"user:{username}", f"ip:{client}")
        wait = max(state.auth.locked_for(key) for key in keys)
        if wait:
            state.db.event(
                "auth",
                f"login refused for {username or '(empty)'}: locked out",
                level="warn",
                meta={"retry_after": wait, "client": client},
            )
            raise HTTPException(
                status_code=429,
                detail=f"too many failures, try again in {wait}s",
                headers={"Retry-After": str(wait)},
            )
        if not state.auth.check(username, password):
            state.auth.note_failure(*keys)
            state.db.event("auth", f"failed login for {username or '(empty)'}", level="warn")
            raise HTTPException(status_code=401, detail="invalid credentials")
        state.auth.note_success(*keys)
        token = state.auth.issue(username)
        response = JSONResponse({"ok": True, "user": username})
        response.set_cookie(
            auth_mod.COOKIE,
            token,
            max_age=max(3600, state.settings.int("session_hours") * 3600),
            httponly=True,
            samesite="lax",
            path="/",
        )
        state.db.event("auth", f"login {username}")
        return response

    @app.post("/api/logout")
    def api_logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie(auth_mod.COOKIE, path="/")
        return response

    # -------------------------------------------------------------------- ui

    @app.get("/")
    @app.get("/dashboard")
    def dashboard():
        return FileResponse(STATIC_DIR / "dashboard.html")

    # ----------------------------------------------------------- public api

    @app.get("/api/health")
    def health(request: Request):
        """Liveness, plus evidence that the Cloudflare cron keepalive arrived.

        The Worker cron sends ``x-onionvault-live``; recording it means the
        keepalive can be verified from the database instead of trusted.
        """
        stamp = utcnow()
        _learn_public_host(state, request)
        if request.headers.get("x-onionvault-live"):
            state.settings.set_many({"keepalive_at": stamp})
            last = state.settings.str("keepalive_event_at")
            if not _fresh(last, 1800):
                state.settings.set_many({"keepalive_event_at": stamp})
                state.db.event("keepalive", "cloudflare cron reached the origin", meta={"at": stamp})
        return {
            "ok": True,
            "version": __version__,
            "time": stamp,
            "media": state.db.media_total(),
            "pipeline": state.pipeline.running,
            "keepalive_at": state.settings.str("keepalive_at"),
            "tools": _tools(),
        }

    def _poster_ids() -> set[int]:
        """Ids that have a picture taken from the video itself.

        A row whose source published a black image still deserves a card, and the
        poster route serves the generated frame first.
        """
        found: set[int] = set()
        for path in thumbs.directory(state.home).glob("gen-*.jpg"):
            digits = path.stem[4:]
            if digits.isdigit():
                found.add(int(digits))
        return found

    @app.get("/api/public/catalog")
    def public_catalog(page: int = 1, limit: int = 24, sort: str = "latest", q: str = "", tag: str = ""):
        # Clamped here as well as in the query: the page count is computed from
        # this value, so a limit of zero divided by zero and answered 500.
        limit = max(1, min(100, int(limit)))
        page = max(1, int(page))
        rows, total = state.db.public_media(page=page, limit=limit, q=q or None, sort=sort, tag=tag or None)
        host_map = _hosts_map(state.db, [int(row["id"]) for row in rows])
        live = set(hosts.live_hosts(state.settings))
        posters = _poster_ids()
        items = [_public_item(row, host_map.get(int(row["id"]), {}), live, posters) for row in rows]
        pages = max(1, (total + limit - 1) // limit)
        return {"items": items, "page": page, "limit": limit, "total": total, "pages": pages, "sort": sort}

    @app.get("/api/public/catalog/meta")
    def public_meta():
        coverage = state.db.catalogue_coverage()
        return {"total": coverage["total"], "coverage": coverage, "tags": state.db.tag_counts(24)}

    @app.get("/api/public/catalog/{media_id}")
    def public_item(media_id: int):
        row = state.db.public_item(media_id)
        if not row:
            raise HTTPException(status_code=404, detail="not found")
        item = _public_item(row, state.db.hosts_for(media_id), set(hosts.live_hosts(state.settings)), _poster_ids())
        return {"item": item}

    @app.get("/api/public/catalog/{media_id}/related")
    def public_related(media_id: int, limit: int = 12):
        rows = state.db.related(media_id, limit=limit)
        host_map = _hosts_map(state.db, [int(row["id"]) for row in rows])
        live = set(hosts.live_hosts(state.settings))
        posters = _poster_ids()
        items = [_public_item(row, host_map.get(int(row["id"]), {}), live, posters) for row in rows]
        return {"items": items, "id": media_id}

    @app.get("/api/public/status")
    def public_status():
        return _status_payload(state, public=True)

    @app.post("/api/public/upload")
    def public_upload(
        request: Request,
        file: UploadFile = File(...),
        title: str = Form(""),
        tags: str = Form(""),
    ):
        """A visitor's own video, published on Streamtape and Doodstream only.

        The bytes come straight from the browser: the Worker in front of the site
        refuses bodies over 100 MB and a real video is two gigabytes, so the page
        posts to this origin and the file is streamed to disk here before the two
        hosters take it. Byse is never used for these, which is why the row is
        written with it already skipped.
        """
        client = request.client.host if request.client else "?"
        now = time.time()
        with state.upload_lock:
            hits = [stamp for stamp in state.upload_hits.get(client, []) if now - stamp < 3600]
            if len(hits) >= max(1, state.settings.int("upload_max_per_hour")):
                raise HTTPException(status_code=429, detail="upload limit reached, try again later")
            hits.append(now)
            state.upload_hits[client] = hits
            if len(state.upload_hits) > 4096:
                for ip in [k for k, v in state.upload_hits.items() if not v or now - v[-1] > 3600]:
                    state.upload_hits.pop(ip, None)

        suffix = Path(file.filename or "").suffix.lower() or ".mp4"
        if suffix not in ALLOWED_UPLOAD_SUFFIXES:
            raise HTTPException(status_code=415, detail="only video files are accepted")

        limit_bytes = max(1, state.settings.int("upload_max_mb")) * 1024 * 1024
        uploads = Path(state.home) / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        staged = uploads / f"{uuid4().hex}{suffix}"
        size = 0
        with open(staged, "wb") as handle:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit_bytes:
                    handle.close()
                    staged.unlink(missing_ok=True)
                    raise HTTPException(
                        status_code=413, detail=f"file is larger than {state.settings.int('upload_max_mb')} MB"
                    )
                handle.write(chunk)
        if size == 0:
            staged.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="empty file")

        probe = download.probe_video(staged)
        seconds = float(probe.get("duration") or 0)
        min_seconds = state.settings.int("min_upload_seconds")
        min_mb = state.settings.int("min_upload_mb")
        if min_seconds and seconds and seconds < min_seconds:
            staged.unlink(missing_ok=True)
            raise HTTPException(status_code=422, detail=f"clip is shorter than {min_seconds} seconds")
        if min_mb and size < min_mb * 1024 * 1024:
            staged.unlink(missing_ok=True)
            raise HTTPException(status_code=422, detail=f"file is smaller than {min_mb} MB")
        if probe and probe.get("ok") is False:
            staged.unlink(missing_ok=True)
            raise HTTPException(status_code=415, detail="that file is not playable video")

        # Only a row that already plays somewhere can answer "you have this one".
        twin = state.db.find_content_duplicate(0, seconds, size, published_only=True) if seconds else None
        if twin:
            staged.unlink(missing_ok=True)
            row = state.db.public_item(int(twin))
            if row:
                item = _public_item(
                    row,
                    state.db.hosts_for(int(twin)),
                    set(hosts.live_hosts(state.settings)),
                    _poster_ids(),
                )
                return JSONResponse({"ok": True, "duplicate": True, "item": item}, headers=CORS_HEADERS)

        clean_title = (title or "").strip()[:180] or Path(file.filename or "Upload").stem[:180]
        media_id = state.db.add_media(
            f"upload:{uuid4().hex}",
            title=clean_title,
            source="user upload",
            tags=",".join(tag.strip()[:40] for tag in tags.split(",") if tag.strip())[:300],
            kind="file",
            # Claiming the row as uploading keeps the maintenance pass from
            # queuing the same file for a second, concurrent mirror run.
            status="uploading",
        )
        if not media_id:
            staged.unlink(missing_ok=True)
            raise HTTPException(status_code=409, detail="could not store the upload")
        state.db.update_media(
            media_id,
            local_path=str(staged),
            filename=staged.name,
            size=size,
            bytes_done=size,
            duration=seconds,
            uploader="public",
        )
        # Byse is booked as skipped before anything is uploaded, so the repair
        # pass never queues these rows onto a hoster the visitor did not choose.
        state.db.set_host(media_id, "byse", status="skipped")

        results = state.pipeline.upload_to_hosts(media_id, staged, only=list(PUBLIC_UPLOAD_HOSTS))
        ok_hosts = [host for host, result in results.items() if result == "ok"]
        state.db.event("upload", f"visitor upload #{media_id} ({human(size)}) -> {', '.join(ok_hosts) or 'nothing'}")
        if ok_hosts:
            staged.unlink(missing_ok=True)
            state.db.update_media(media_id, status="uploaded", local_path="", error="")
        else:
            staged.unlink(missing_ok=True)
            state.db.update_media(media_id, status="failed", error="hosters refused the upload")
            raise HTTPException(status_code=502, detail="the mirror hosts refused the upload, try again")

        row = state.db.public_item(media_id)
        item = (
            _public_item(
                row,
                state.db.hosts_for(media_id),
                set(hosts.live_hosts(state.settings)),
                _poster_ids(),
            )
            if row
            else {}
        )
        return JSONResponse({"ok": True, "item": item, "uploads": results}, headers=CORS_HEADERS)

    @app.api_route("/api/public/thumb/{media_id}", methods=["GET", "HEAD"])
    def public_thumb(media_id: int):
        # Only a published row: a visitor walking the ids must not see what is
        # still downloading, and each miss costs a request to the source site.
        row = thumb_row(media_id)
        if not row:
            raise HTTPException(status_code=404, detail="no thumb")
        if not row.get("thumb_url") and not thumbs.poster_path(state.home, media_id).exists():
            raise HTTPException(status_code=404, detail="no thumb")
        path = thumbs.ensure(state.home, row)
        if path is None:
            raise HTTPException(status_code=502, detail="thumb fetch failed")
        # A card picture of a published row never changes, so a browser and the
        # edge may keep it for a year instead of paying a round trip per card.
        headers = {
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Robots-Tag": "noindex",
        }
        return FileResponse(path, headers=headers)

    @app.api_route("/api/public/pull/{media_id}", methods=["GET", "HEAD"])
    def public_pull(media_id: int, e: int = 0, s: str = ""):
        """Offer a local file to a hoster that has to fetch it itself."""
        if not links.verify(state.settings, media_id, e, s):
            raise HTTPException(status_code=404, detail="expired link")
        row = state.db.media(media_id)
        path = links.local_file(row)
        if path is None:
            raise HTTPException(status_code=404, detail="no local file")
        return FileResponse(
            path,
            media_type="video/mp4",
            filename=path.name,
            headers={
                "Cache-Control": "no-store",
                "X-Robots-Tag": "noindex",
                # The hoster fetches once; keep it honest about the length.
                "Content-Length": str(path.stat().st_size),
            },
        )

    @app.get("/api/public/stream/{media_id}")
    def public_stream(media_id: int):
        row = state.db.media(media_id)
        if not row:
            raise HTTPException(status_code=404, detail="no stream")
        host_rows = state.db.hosts_for(media_id)
        candidates = [
            row.get("url") or "",
            (host_rows.get("streamtape") or {}).get("url") or "",
            (host_rows.get("upvid") or {}).get("url") or "",
        ]
        target = next((url for url in candidates if url), "")
        if not target:
            raise HTTPException(status_code=404, detail="no stream")
        return RedirectResponse(target, status_code=302)

    @app.get("/api/public/upvid/{media_id}")
    def public_upvid(media_id: int):
        hosts_rows = state.db.hosts_for(media_id)
        upvid = hosts_rows.get("upvid") or {}
        target = upvid.get("url") or ""
        if not target:
            raise HTTPException(status_code=404, detail="no upvid stream")
        return RedirectResponse(str(target), status_code=302)

    @app.get("/api/public/embed/{media_id}/{slot}")
    def public_embed(media_id: int, slot: int):
        # Slots 1-4 are the live chain (HD1 Streamtape, HD2 Byse, HD3 UpVid,
        # HD4 Doodstream). Slots 5-7 are links handed out before the renumbering
        # and must still play, so each resolves to whatever live mirror holds
        # the same film: the retired AnonMP4 slot now points at Doodstream.
        mapping = {
            1: "streamtape",
            2: "byse",
            3: "upvid",
            4: "doodstream",
            5: "doodstream",
            6: "byse",
            7: "byse_backup",
        }
        host = mapping.get(int(slot))
        if not host:
            raise HTTPException(status_code=404, detail="bad slot")
        row = (state.db.hosts_for(media_id) or {}).get(host) or {}
        target = row.get("embed") or row.get("url") or ""
        if not target:
            raise HTTPException(status_code=404, detail="not mirrored")
        return RedirectResponse(str(target), status_code=302)

    # ---------------------------------------------------------------- status

    @app.get("/api/status")
    def status():
        payload = _status_payload(state, public=False)
        payload["user"] = state.auth.username()
        payload["cloud"] = state.cloud.status()
        payload["maintenance"] = state.maintenance.last_run
        payload["worker_token_set"] = bool(state.worker_token)
        payload["tools"] = _tools()
        return payload

    # --------------------------------------------------------------- advisor

    @app.get("/api/ai/status")
    def ai_status():
        return {"ok": True, **state.advisor.status()}

    @app.post("/api/ai/triage")
    async def ai_triage(request: Request):
        payload = await _json(request)
        return {
            "ok": True,
            "verdict": state.advisor.triage(
                error=str(payload.get("error") or ""),
                title=str(payload.get("title") or ""),
                url=str(payload.get("url") or ""),
                site=str(payload.get("site") or ""),
                use_ai=bool(payload.get("use_ai", True)),
            ),
        }

    # -------------------------------------------------------------- settings

    @app.get("/api/settings")
    def get_settings():
        return {"settings": state.settings.public(), "secrets": sorted(SECRET_KEYS)}

    @app.put("/api/settings")
    async def put_settings(request: Request):
        payload = await _json(request)
        values = auth_mod.sanitize_settings(payload.get("settings") or payload)
        known = {key: value for key, value in values.items() if key in state.settings.all()}
        if not known:
            raise HTTPException(status_code=400, detail="no known settings")
        state.settings.set_many(known)
        state.db.event("settings", f"updated: {', '.join(sorted(known))}", meta={"keys": sorted(known)})
        if {"crawl_workers", "download_workers", "upload_workers", "sequential_mode", "local_workers_enabled"} & set(
            known
        ):
            state.pipeline.restart()
            state.maintenance.start()
        return {"ok": True, "updated": sorted(known)}

    # ----------------------------------------------------------------- sites

    @app.get("/api/sites")
    def list_sites():
        rows = state.db.sites()
        counts = {
            row["site_id"]: int(row["n"])
            for row in state.db.query(
                "SELECT site_id, COUNT(*) AS n FROM media WHERE site_id IS NOT NULL GROUP BY site_id"
            )
        }
        for row in rows:
            row["media_count"] = counts.get(row["id"], 0)
        return {"sites": rows, "adapters": sites.keys()}

    @app.post("/api/sites")
    async def add_site(request: Request):
        payload = await _json(request)
        url = str(payload.get("url") or "").strip()
        if not url.startswith("http"):
            raise HTTPException(status_code=400, detail="url must start with http")
        adapter = str(payload.get("adapter") or sites.pick(url))
        site_id = state.db.add_site(
            url,
            adapter=adapter,
            config=payload.get("config") or {},
            depth=int(payload.get("depth", state.settings.int("default_depth"))),
            max_pages=int(payload.get("max_pages", state.settings.int("default_max_pages"))),
            note=str(payload.get("note") or ""),
        )
        state.db.event("sites", f"site added: {url}", meta={"site_id": site_id})
        return {"ok": True, "id": site_id, "adapter": adapter}

    @app.patch("/api/sites/{site_id}")
    async def patch_site(site_id: int, request: Request):
        payload = await _json(request)
        if not state.db.site(site_id):
            raise HTTPException(status_code=404, detail="site not found")
        state.db.update_site(site_id, **payload)
        return {"ok": True}

    @app.delete("/api/sites/{site_id}")
    def delete_site(site_id: int):
        state.db.delete_site(site_id)
        return {"ok": True}

    @app.post("/api/sites/{site_id}/crawl")
    def crawl_site(site_id: int, wait: bool = False):
        site = state.db.site(site_id)
        if not site:
            raise HTTPException(status_code=404, detail="site not found")
        if wait:
            from .crawler import Crawler

            crawl = Crawler(state.db, state.settings).crawl_site(site)
            return {"ok": True, "started": False, "result": crawl.__dict__}

        def run() -> None:
            from .crawler import Crawler

            try:
                Crawler(state.db, state.settings).crawl_site(site)
            except Exception as exc:
                state.db.event("crawl", f"Manual crawl failed: {exc}", level="error")

        threading.Thread(target=run, name="manual-crawl", daemon=True).start()
        return {"ok": True, "started": True}

    @app.get("/api/adapters")
    def list_adapters():
        return {"adapters": sites.keys()}

    # ----------------------------------------------------------------- media

    @app.get("/api/media")
    def list_media(status: str = "", q: str = "", site_id: int = 0, limit: int = 50, offset: int = 0):
        rows = state.db.media_list(
            status=status or None, q=q or None, site_id=site_id or None, limit=limit, offset=offset
        )
        host_map = _hosts_map(state.db, [int(row["id"]) for row in rows])
        for row in rows:
            row["mirrors"] = {
                host: bool((host_map.get(int(row["id"]), {}).get(host) or {}).get("url")) for host in hosts.HOSTS
            }
            row["local_size_human"] = human(int(row.get("size") or 0))
        return {"media": rows, "counts": state.db.media_counts(), "total": state.db.media_total()}

    @app.post("/api/media/{media_id}/retry")
    def retry_media(media_id: int):
        row = state.db.media(media_id)
        if not row:
            raise HTTPException(status_code=404, detail="not found")
        state.db.set_status(media_id, "pending", "")
        job = state.db.enqueue("download", media_id, {"reason": "retry"})
        return {"ok": True, "job": job}

    @app.post("/api/maintenance/retry-failed")
    def retry_failed(payload: dict | None = None):
        """Put failed rows back in the queue after a fix, filtered by site."""
        body = payload or {}
        site = str(body.get("site") or "").strip()
        limit = max(1, min(int(body.get("limit") or 200), 5000))
        rows = state.db.query(
            "SELECT id FROM media WHERE status = 'failed' AND page_url LIKE ? ORDER BY id DESC LIMIT ?",
            (f"%{site}%", limit),
        )
        for row in rows:
            state.db.set_status(int(row["id"]), "pending", "")
        if rows:
            state.maintenance.refill_downloads()
        return {"ok": True, "requeued": len(rows), "site": site}

    @app.post("/api/media/{media_id}/mirror")
    def mirror_media(media_id: int):
        row = state.db.media(media_id)
        if not row:
            raise HTTPException(status_code=404, detail="not found")
        queued = state.pipeline.queue_uploads(media_id)
        return {"ok": True, "queued": queued}

    @app.post("/api/media/{media_id}/purge")
    def purge_media(media_id: int):
        row = state.db.media(media_id)
        if not row:
            raise HTTPException(status_code=404, detail="not found")
        freed = state.storage.purge_media(row)
        return {"ok": True, "freed": freed}

    # ----------------------------------------------------------------- queue

    @app.get("/api/queue")
    def queue():
        return {
            "jobs": state.db.job_counts(),
            "running": state.db.running_jobs(),
            "pending_media": state.db.media_counts().get("pending", 0),
        }

    @app.post("/api/queue/clear")
    async def clear_queue(request: Request):
        payload = await _json(request)
        kind = str(payload.get("kind") or "download")
        removed = state.db.execute("DELETE FROM jobs WHERE kind = ? AND status = 'queued'", (kind,)).rowcount
        state.db.event("queue", f"cleared {removed} queued {kind} jobs")
        return {"ok": True, "removed": removed}

    # ---------------------------------------------------------------- events

    @app.get("/api/events")
    def events(limit: int = 100, after_id: int = 0, kind: str = ""):
        return {"events": state.db.events(limit=limit, after_id=after_id, kind=kind or None)}

    # ----------------------------------------------------------------- hosts

    @app.get("/api/nodes")
    def list_nodes():
        """Worker nodes that recently talked to us, plus the VPS/console link."""
        running = state.db.node_running()
        activity = state.db.node_last_activity()
        nodes = state.db.nodes()
        for row in nodes:
            row["last_seen"] = row["last_seen"] or activity.get(row["name"], "")
            row["running"] = running.get(row["name"], 0)
            row["online"] = _fresh(row["last_seen"], 180)
            row["state"] = "online" if row["online"] else ("stale" if _fresh(row["last_seen"], 3600) else "offline")
        known = {row["name"] for row in nodes}
        for name, count in running.items():
            if name not in known:
                seen = activity.get(name, "")
                online = _fresh(seen, 180)
                nodes.append(
                    {
                        "name": name,
                        "kind": "worker",
                        "last_seen": seen,
                        "running": count,
                        "online": online,
                        "detail": {},
                        "state": "online" if online else ("stale" if _fresh(seen, 3600) else "offline"),
                    }
                )
        if NODE_LOCAL not in {row["name"] for row in nodes}:
            seen = activity.get(NODE_LOCAL, "")
            online = bool(state.pipeline.running) or _fresh(seen, 180)
            nodes.append(
                {
                    "name": NODE_LOCAL,
                    "kind": "local",
                    "last_seen": seen or (utcnow() if online else ""),
                    "running": running.get(NODE_LOCAL, 0),
                    "online": online,
                    "state": "online" if online else "offline",
                    "detail": {},
                }
            )
        return {
            "nodes": nodes,
            "local_workers": state.settings.bool("local_workers_enabled"),
            "vps": {
                "label": state.settings.str("vps_label"),
                "novnc": state.settings.str("vps_novnc_url"),
            },
            "control_url": state.settings.str("public_base_url"),
        }

    @app.delete("/api/nodes/{name}")
    def forget_node(name: str):
        """Drop a node row: retired machines should not clutter the worker list."""
        state.db.node_forget(name)
        state.db.event("nodes", f"forgot node {name}", meta={"name": name})
        return {"ok": True, "removed": name}

    @app.get("/api/doctor")
    def doctor_report():
        """The last box check, so the dashboard can show it without running one."""
        path = Path(state.home) / "doctor.json"
        try:
            report = json.loads(path.read_text())
        except (OSError, ValueError):
            raise HTTPException(status_code=404, detail="no health check recorded yet")
        try:
            report["log"] = [line for line in (Path(state.home) / "doctor.log").read_text().splitlines()[-5:]]
        except OSError:
            report["log"] = []
        return report

    @app.get("/api/vps/status")
    def vps_status():
        """Probe the VPS console and the worker nodes instead of trusting a link."""
        return vps.status(state.db, state.settings)

    # --------------------------------------------------------------- backup

    @app.get("/api/backup/status")
    def backup_status():
        return backup.status(state.settings, state.db)

    @app.post("/api/backup/run")
    def backup_run():
        result = backup.run(state.db, state.settings, force=True)
        return {"result": result, "status": backup.status(state.settings, state.db)}

    @app.get("/api/hosts")
    def list_hosts():
        host_clients = hosts.clients(state.settings)
        live = [h for h in (*hosts.MIRROR_HOSTS, *hosts.FALLBACK_HOSTS) if h in hosts.HOSTS]
        return {
            "hosts": {key: hosts.HOSTS[key].__dict__ for key in live},
            "configured": [h for h in hosts.configured_hosts(state.settings, host_clients) if h in live],
            "mirrors": hosts.upload_order(state.settings, host_clients),
            "fallback": hosts.fallback_hosts(state.settings, host_clients),
            "active": [h for h in hosts.active_hosts(state.settings, host_clients) if h in live],
            "retired": sorted(set(hosts.HOSTS) - set(live)),
            "paused": {h: hosts.pause_until(state.settings, h) for h in live},
            "down": {h: hosts.down_until(state.settings, h) for h in live},
            "playback": {h: hosts.playback_ok(state.settings, h, host_clients) for h in live},
            "counts": hosts.row_counts(state.db),
        }

    @app.post("/api/hosts/audit")
    def hosts_audit():
        return {"audit": hosts.audit(state.db, state.settings)}

    @app.post("/api/hosts/repair")
    def hosts_repair():
        return {"queued": hosts.queue_repairs(state.db, state.settings)}

    @app.post("/api/hosts/rebalance")
    def hosts_rebalance():
        """One rebalance pass now: copies, not downloads, so it is safe to poke."""
        return {"result": state.pipeline.rebalance_tick()}

    @app.post("/api/hosts/{host}/resume")
    def hosts_resume(host: str):
        hosts.resume_host(state.settings, host)
        return {"ok": True}

    # -------------------------------------------------------------- pipeline

    @app.get("/api/pipeline/presets")
    def pipeline_presets():
        """The repair buttons and the last hourly report."""
        report = {}
        try:
            report = json.loads(state.settings.str("ai_report") or "{}")
        except ValueError:
            report = {}
        return {"presets": state.maintenance.presets(), "report": report}

    @app.post("/api/pipeline/presets/{name}")
    async def pipeline_preset(name: str):
        result = await run_in_threadpool(state.maintenance.run_preset, name)
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=result.get("error") or "preset failed")
        return result

    @app.post("/api/pipeline/report")
    async def pipeline_report():
        result = await run_in_threadpool(lambda: state.maintenance.hourly_report(force=True))
        return {"ok": True, **result}

    # Last, so /api/pipeline/report and /presets are not read as actions.
    @app.post("/api/pipeline/{action}")
    def pipeline_action(action: str):
        if action == "start":
            state.pipeline.start()
            state.maintenance.start()
        elif action == "stop":
            state.pipeline.stop()
        elif action == "restart":
            state.pipeline.restart()
        else:
            raise HTTPException(status_code=400, detail="unknown action")
        return {"ok": True, "running": state.pipeline.running}

    # ----------------------------------------------------------------- cloud

    @app.get("/api/cloud/status")
    def cloud_status():
        return state.cloud.status()

    @app.post("/api/cloud/bootstrap")
    async def cloud_bootstrap(request: Request):
        payload = await _json(request)
        source = str(payload.get("source") or "supabase").strip().lower()
        if source not in {"supabase", "turso"}:
            raise HTTPException(status_code=400, detail="source must be supabase or turso")
        if not state.cloud.status().get(source, {}).get("ok"):
            raise HTTPException(status_code=400, detail=f"{source} is not configured")
        limit = int(payload.get("limit") or 0)
        try:
            result = await run_in_threadpool(lambda: state.cloud.bootstrap(limit=limit, source=source))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        return {"ok": True, **result}

    @app.post("/api/cloud/sync")
    async def cloud_sync(request: Request):
        payload = await _json(request)
        if not state.cloud.configured():
            raise HTTPException(status_code=400, detail="no cloud backend configured")
        limit = int(payload.get("limit") or 0) or None
        try:
            result = await run_in_threadpool(lambda: state.cloud.sync(state.db, limit=limit))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        return {"ok": True, **result}

    # ------------------------------------------------------- worker protocol

    def _worker_auth(request: Request) -> None:
        token = request.headers.get("x-worker-token") or request.query_params.get("token") or ""
        if auth_mod.require_worker_token(token, state.worker_token):
            return
        # A node with the wrong token polls for ever and looks dead from here,
        # which is indistinguishable from a machine that is off. Say so once.
        node = (request.headers.get("x-worker-node") or "unknown")[:60]
        state.db.event(
            "worker",
            f"rejected a node with a bad token: {node} from {request.client.host if request.client else '?'}",
            level="warn",
            meta={"node": node, "hint": "set OV_WORKER_TOKEN on the node to the control's token"},
        )
        raise HTTPException(status_code=401, detail="bad worker token")

    @app.get("/api/worker/nodes")
    def worker_nodes(request: Request):
        """What the control plane sees, so a node can check itself from afar."""
        _worker_auth(request)
        return vps.nodes_report(state.db)

    @app.post("/api/worker/claim")
    async def worker_claim(request: Request):
        _worker_auth(request)
        payload = await _json(request)
        node = str(payload.get("node") or "remote")
        kind = str(payload.get("kind") or "download")
        state.db.touch_node(node, "worker", {"kind": kind})
        job = state.db.claim_job(kind, node, local_only=_is_local_node(state.settings, node))
        if not job:
            return {"job": None}
        media = state.db.media(int(job["media_id"])) if job.get("media_id") else None
        return {
            "job": {
                "id": job["id"],
                "kind": job["kind"],
                "lease_id": job["lease_id"],
                "attempts": job["attempts"],
                "payload": json.loads(job["payload"] or "{}"),
            },
            "media": _worker_media(media) if media else None,
            "upload": _worker_upload_config(state.settings),
            "limits": {
                "max_file_bytes": state.settings.max_file_bytes(),
                "job_timeout_seconds": 900,
            },
        }

    @app.post("/api/worker/heartbeat")
    async def worker_heartbeat(request: Request):
        _worker_auth(request)
        payload = await _json(request)
        job_id = int(payload.get("job_id") or 0)
        if job_id:
            state.db.heartbeat(job_id, str(payload.get("lease_id") or ""), str(payload.get("phase") or ""))
        if payload.get("node"):
            state.db.touch_node(str(payload["node"]), "worker", {"phase": str(payload.get("phase") or "")})
        return {"ok": True}

    @app.post("/api/worker/alive")
    async def worker_alive(request: Request):
        """An idle node saying it is up.

        A node only used to become visible by claiming work, so a healthy box
        with an empty queue dropped off the dashboard after five minutes and
        looked like a machine that had died.
        """
        _worker_auth(request)
        payload = await _json(request)
        node = str(payload.get("node") or "").strip()
        if not node:
            raise HTTPException(status_code=400, detail="node name required")
        detail = payload.get("detail") if isinstance(payload.get("detail"), dict) else {}
        if payload.get("version"):
            detail = {**detail, "version": str(payload["version"])[:40]}
        state.db.touch_node(node, str(payload.get("kind") or "worker"), detail)
        return {"ok": True, "nodes": len(vps.nodes_report(state.db)["nodes"])}

    @app.post("/api/worker/defer")
    async def worker_defer(request: Request):
        _worker_auth(request)
        payload = await _json(request)
        state.db.job_defer(int(payload["job_id"]), str(payload.get("reason") or "deferred"))
        return {"ok": True}

    @app.post("/api/worker/resolve")
    async def worker_resolve(request: Request):
        """Hand a node the stream links for a page the site adapters own.

        Nodes without the site resolvers (the compiled worker speaks yt-dlp and
        plain links only) ask the plane rather than giving up on the row.
        """
        _worker_auth(request)
        payload = await _json(request)
        media_id = int(payload.get("media_id") or 0)
        # A resolve fetches pages and embeds, and curl blocks for the whole of it.
        # Run here and the single event loop is frozen, so every other request
        # waits behind it -- health included, which is how a busy server used to
        # look dead. The thread pool keeps the loop free while it works.
        media = await run_in_threadpool(state.db.media, media_id) if media_id else None
        if not media:
            raise HTTPException(status_code=404, detail="no such media")
        try:
            found = await run_in_threadpool(state.pipeline.downloader.resolve, media)
        except Exception as exc:  # a page that refuses is an answer, not a 500
            return {"ok": False, "error": str(exc)[:200], "candidates": [], "stream_url": ""}
        candidates = [url for url in [found.get("stream_url"), *(found.get("candidates") or [])] if url]
        return {
            "ok": bool(candidates),
            "stream_url": found.get("stream_url") or "",
            "candidates": candidates,
            "referer": found.get("referer") or media["page_url"],
            "headers": found.get("headers") or {},
            "duration": float(found.get("duration") or 0),
            "title": found.get("title") or "",
            "thumb": found.get("thumb") or "",
        }

    @app.post("/api/worker/fail")
    async def worker_fail(request: Request):
        _worker_auth(request)
        payload = await _json(request)
        error = str(payload.get("error") or "worker failure")
        if _needs_the_local_worker(error):
            state.db.job_pin_local(int(payload["job_id"]), error)
            return {"ok": True, "status": "queued"}
        if _transport_flake(error):
            state.db.job_defer(int(payload["job_id"]), error, backoff_seconds=180)
            return {"ok": True, "status": "queued"}
        status = state.db.job_fail(
            int(payload["job_id"]),
            error,
            retry=bool(payload.get("retry", True)),
            max_attempts=state.settings.int("max_download_attempts"),
        )
        media_id = payload.get("media_id")
        if media_id and status == "failed":
            state.db.set_status(int(media_id), "failed", str(payload.get("error") or "")[:300])
        return {"ok": True, "status": status}

    @app.post("/api/worker/complete")
    def worker_complete(
        request: Request,
        job_id: int = Form(...),
        lease_id: str = Form(""),
        node: str = Form("remote"),
        file: UploadFile = File(...),
    ):
        _worker_auth(request)
        job = state.db.job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        media = state.db.media(int(job["media_id"]))
        if not media:
            raise HTTPException(status_code=404, detail="media not found")
        if job.get("status") == "done":
            # A node whose request timed out retries the same completion; the
            # work is already done, so the bytes are not sent a second time.
            return {"ok": True, "duplicate": True, "media_id": int(media["id"]), "size": int(media.get("size") or 0)}
        target = state.storage.path_for(media, Path(file.filename or ".mp4").suffix or ".mp4")
        # Written to a temporary name and moved into place only when whole: a
        # node that dies mid-upload used to leave a truncated file at the final
        # path, which then read as a finished download and was pushed to every
        # hoster. The copy is also capped, because the node's own limit is not
        # something the control plane can trust.
        ceiling = state.settings.max_file_bytes()
        scratch = target.with_name(f"{target.name}.temp.part")
        size = 0
        try:
            with open(scratch, "wb") as handle:
                while True:
                    chunk = file.file.read(1 << 20)
                    if not chunk:
                        break
                    size += len(chunk)
                    if ceiling and size > ceiling:
                        raise HTTPException(
                            status_code=413,
                            detail=f"file exceeds max_file_gb ({human(ceiling)})",
                        )
                    handle.write(chunk)
            if size == 0:
                raise HTTPException(status_code=400, detail="empty file")
            os.replace(scratch, target)
        except BaseException:
            scratch.unlink(missing_ok=True)
            raise
        state.db.update_media(
            int(media["id"]),
            local_path=str(target),
            filename=target.name,
            size=size,
            bytes_done=size,
            status="uploading",
            error="",
        )
        results = state.pipeline.upload_to_hosts(int(media["id"]), target)
        state.db.job_done(job_id, lease_id)
        state.db.event(
            "download",
            f"#{media['id']} downloaded by {node} ({human(size)})",
            meta={"media_id": media["id"], "node": node},
        )
        return {"ok": True, "media_id": media["id"], "size": size, "uploads": results}

    @app.post("/api/worker/remote-complete")
    async def worker_remote_complete(request: Request):
        _worker_auth(request)
        payload = await _json(request)
        job = state.db.job(int(payload["job_id"]))
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        media_id = int(job["media_id"])
        uploads = payload.get("hosts") or {}
        if (state.db.media(media_id) or {}).get("status") == "rejected":
            for host, info in uploads.items():
                if host in hosts.HOSTS and info.get("remote_id"):
                    state.pipeline.discard_mirror(media_id, host, str(info["remote_id"]))
            state.db.update_media(media_id, local_path="", status="rejected")
            state.db.job_done(int(payload["job_id"]), str(payload.get("lease_id") or ""))
            return {"ok": True, "media_id": media_id, "rejected": True}
        for host, info in uploads.items():
            if host not in hosts.HOSTS:
                continue
            state.db.set_host(
                media_id,
                host,
                remote_id=str(info.get("remote_id") or ""),
                url=str(info.get("url") or ""),
                embed=str(info.get("embed") or ""),
                page=str(info.get("page") or ""),
                thumb=str(info.get("thumb") or ""),
                status="uploaded" if info.get("remote_id") else "failed",
                error=str(info.get("error") or ""),
            )
        state.db.update_media(
            media_id,
            size=int(payload.get("size") or 0) or None or 0,
            duration=float(payload.get("duration") or 0),
            thumb_url=str(payload.get("thumb") or "") or (state.db.media(media_id) or {}).get("thumb_url", ""),
            local_path="",
            status="uploading",
        )
        state.pipeline._maybe_purge(media_id)
        state.db.job_done(int(payload["job_id"]), str(payload.get("lease_id") or ""))
        state.db.event(
            "upload",
            f"#{media_id} completed remotely by {payload.get('node', 'worker')}",
            meta={"media_id": media_id, "hosts": sorted(uploads)},
        )
        return {"ok": True, "media_id": media_id}

    @app.get("/robots.txt")
    def robots():
        return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")

    return app


# ------------------------------------------------------------------ helpers


async def _json(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _hosts_map(db: Db, ids: list[int]) -> dict[int, dict[str, dict[str, Any]]]:
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = db.query(f"SELECT * FROM media_hosts WHERE media_id IN ({placeholders})", tuple(ids))
    out: dict[int, dict[str, dict[str, Any]]] = {}
    for row in rows:
        out.setdefault(int(row["media_id"]), {})[row["host"]] = row
    return out


def _public_item(
    media: dict[str, Any],
    host_rows: dict[str, dict[str, Any]],
    live: set[str] | None = None,
    posters: set[int] | None = None,
) -> dict[str, Any]:
    """Catalogue item for the website.

    ``live`` is the set of hosters whose playback domain still resolves; a host
    that is missing from it gets no links, so a dead service (UpVid) can never
    be advertised as a working mirror.
    """
    if live is not None:
        host_rows = {host: row for host, row in host_rows.items() if host in live}
    page_host = urlparse(str(media.get("page_url") or "")).hostname or str(media.get("source") or "")
    media_id = int(media["id"])
    item_tags = tags.load(media.get("tags_canon"))
    if not item_tags:
        item_tags = tags.canonical(media.get("tags") or "", media.get("title") or "", media.get("source") or "")
    item: dict[str, Any] = {
        "id": media_id,
        "title": media.get("title") or "",
        "tags": item_tags,
        "filename": media.get("filename") or "",
        "source": page_host,
        "site": page_host,
        "page_url": media.get("page_url") or "",
        "size": int(media.get("size") or 0),
        "duration": int(float(media.get("duration") or 0)),
        "created_at": media.get("created_at") or "",
        "thumb": (
            f"/api/public/thumb/{media_id}" if media.get("thumb_url") or (posters and media_id in posters) else ""
        ),
        "thumb_splash": bool(media.get("thumb_splash")),
        "has_thumb": bool(media.get("thumb_url")) or bool(posters and media_id in posters),
    }
    # One slot per mirror, in priority order. The site plays each hoster's own
    # player; UpVid's copy is a plain CDN mp4, so it gets a video element. Every
    # slot is present so the page can read a missing one as "not offered".
    for slot in range(1, len(hosts.PUBLIC_SLOTS) + 1):
        item[f"hd{slot}_embed"] = ""
        item[f"hd{slot}_open"] = ""
        item[f"hd{slot}_type"] = ""
    for slot in range(1, len(hosts.PUBLIC_SLOTS) + 1):
        host = hosts.PUBLIC_SLOTS.get(f"hd{slot}")
        row = host_rows.get(host) or {}
        target = str(row.get("embed") or row.get("url") or "")
        if not target:
            continue
        item[f"hd{slot}_embed"] = f"/api/public/embed/{media_id}/{slot}"
        item[f"hd{slot}_open"] = f"/api/public/embed/{media_id}/{slot}"
        item[f"hd{slot}_type"] = "video" if host == "upvid" else "iframe"
    return item


def _worker_media(media: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(media["id"]),
        "page_url": media.get("page_url") or "",
        "url": media.get("url") or "",
        "title": media.get("title") or "",
        "size": int(media.get("size") or 0),
        "duration": float(media.get("duration") or 0),
    }


def _worker_upload_config(settings: Settings) -> dict[str, Any]:
    """Keys a remote worker needs, for every configured slot.

    A node holds the file only while its job runs, so it fills all four slots in
    one pass: asking for the fourth afterwards would mean fetching the video
    again. A retired hoster can still have a key in the settings file, which is
    why the list comes from the registry rather than from the settings.
    """
    out: dict[str, Any] = {}
    for host in hosts.upload_targets(settings):
        if hosts.is_paused(settings, host):
            continue
        client = hosts.clients(settings)[host]
        out[host] = {
            "api": getattr(client, "api", lambda: "")(),
            "domain": getattr(client, "domain", lambda: "")(),
            "login": getattr(client, "login", lambda: "")(),
            "key": getattr(client, "key", lambda: "")(),
        }
    return out


def _fresh(stamp: str, seconds: int) -> bool:
    """True when an ISO timestamp is within `seconds` of now."""
    if not stamp:
        return False
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (datetime.now(UTC) - when).total_seconds() <= seconds


def _tools() -> dict[str, str]:
    """Programs the pipeline shells out to; a missing one silently ruins quality."""
    return {name: tools.which(name) for name in tools.TOOLS}


def _status_payload(state: AppState, *, public: bool) -> dict[str, Any]:
    pipeline = state.pipeline.status()
    coverage = state.db.catalogue_coverage()
    media = state.db.media_counts()
    media["total"] = state.db.media_total()
    jobs = state.db.job_counts()
    storage = pipeline["storage"]
    payload: dict[str, Any] = {
        "source": "control" if pipeline["running"] else "local",
        "updated_at": utcnow(),
        "version": "catalogue-2",
        "pipeline": {
            "running": pipeline["running"],
            "storage_ok": storage["used_bytes"] <= storage["budget_bytes"],
            "upload_blocked": "" if hosts.configured_hosts(state.settings) else "no hoster configured",
            "tor": {"enabled": state.settings.bool("clearnet_via_tor"), "socks_open": False, "bootstrap": 0},
            "storage": storage,
            "queue": jobs,
            "workers": pipeline["workers"],
            "hls": {"ffmpeg": bool(tools.which("ffmpeg"))},
            "mode": "control",
        },
        "media": media,
        "remote": {key: value for key, value in coverage.items() if key in {"total", "backup"} or key.startswith("hd")},
        "keepalive_at": state.settings.str("keepalive_at"),
        "hosts": {
            "configured": hosts.configured_hosts(state.settings),
            "active": hosts.active_hosts(state.settings),
            "playback": {h: hosts.playback_ok(state.settings, h) for h in hosts.HOSTS},
        },
        "views": {"zero": 0, "views": 0},
        "queues": {
            kind: {
                "queued": jobs.get(kind, {}).get("queued", 0),
                "running": jobs.get(kind, {}).get("running", 0),
                "done": jobs.get(kind, {}).get("done", 0),
                "failed": jobs.get(kind, {}).get("failed", 0),
            }
            for kind in ("download", "upload", "crawl", "monitor")
        },
        "nodes": [
            {
                "node": job.get("node") or "",
                "running": 1,
                "downloading": int(job.get("kind") == "download"),
                "uploading": int(job.get("kind") == "upload"),
                "phase": job.get("phase") or "",
            }
            for job in state.db.running_jobs()
        ],
        "sites": {
            "total": len(state.db.sites()),
            "running": 0,
            "paused": len([s for s in state.db.sites() if not s.get("enabled")]),
        },
        "targets": {key: bool(client.configured()) for key, client in hosts.clients(state.settings).items()},
    }
    if public:
        # A visitor gets the size of the library and nothing about the work
        # behind it: no queue failures, no storage pressure, no crawler errors.
        payload["pipeline"] = {
            "running": pipeline["running"],
            "hls": {"ffmpeg": bool(tools.which("ffmpeg"))},
            "mode": "control",
        }
        payload["media"] = {"total": coverage["total"]}
        payload["queues"] = {
            kind: {"queued": jobs.get(kind, {}).get("queued", 0)} for kind in ("download", "upload", "crawl")
        }
        payload["hosts"] = {
            "configured": hosts.configured_hosts(state.settings),
            "playback": payload["hosts"]["playback"],
        }
        payload["nodes"] = []
        payload.pop("sites", None)
    return payload
