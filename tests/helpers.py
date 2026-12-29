"""Test harness: a real HTTP server that mocks crawl sources and hoster APIs.

Nothing here monkeypatches OnionVault code. Hosters, the source site, Turso and
the Supabase Management API are exercised over real sockets.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse


def _make_mp4() -> bytes:
    """A real 42-second clip: the downloader runs ffprobe and rejects previews.

    1 fps keeps it tiny while matching the duration the fixture page declares,
    so a downloaded preview is still caught by the quality guard.
    """
    try:
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "clip.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=1",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "42",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
                    str(target), "-y",
                ],
                check=True,
                capture_output=True,
                timeout=120,
            )
            return target.read_bytes()
    except Exception:
        return b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4000


MP4_BYTES = _make_mp4()

Route = Callable[[dict[str, Any]], tuple[int, Any, dict[str, str]]]


class MockHTTP:
    """Tiny router over ThreadingHTTPServer."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Route] = {}
        self.log: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # keep test output clean
                pass

            def _handle(self, method: str, head_only: bool = False) -> None:
                parsed = urlparse(self.path)
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                request = {
                    "method": method,
                    "path": parsed.path,
                    "query": {k: v[-1] for k, v in parse_qs(parsed.query).items()},
                    "headers": dict(self.headers),
                    "body": body,
                    "host": self.headers.get("host", ""),
                }
                outer.log.append(request)
                route = outer.routes.get((method, parsed.path))
                if route is None:
                    for (rmethod, rpath), candidate in outer.routes.items():
                        if rmethod == method and rpath.endswith("*") and parsed.path.startswith(rpath[:-1]):
                            route = candidate
                            break
                if route is None:
                    status, payload, headers = 404, {"error": "not found"}, {}
                else:
                    status, payload, headers = route(request)
                if isinstance(payload, (dict, list)):
                    data = json.dumps(payload).encode()
                    headers.setdefault("Content-Type", "application/json")
                elif isinstance(payload, bytes):
                    data = payload
                else:
                    data = str(payload).encode()
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if not head_only:
                    self.wfile.write(data)

            def do_HEAD(self):
                # Upload verification reads back what it just sent; answer HEAD
                # from the same route table so hosts look reachable.
                self._handle("GET", head_only=True)

            def do_PUT(self):
                self._handle("PUT")

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_DELETE(self):
                self._handle("DELETE")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def route(self, method: str, path: str, fn: Route) -> None:
        self.routes[(method, path)] = fn

    def get(self, path: str):
        return [entry for entry in self.log if entry["method"] == "GET" and entry["path"] == path]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def multipart_fields(body: bytes) -> dict[str, str]:
    """Extract simple text fields from a multipart body (enough for assertions)."""
    fields: dict[str, str] = {}
    for part in body.split(b"--"):
        if b"name=" not in part:
            continue
        head, _, content = part.partition(b"\r\n\r\n")
        try:
            name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
        except IndexError:
            continue
        if name == "file":
            fields["file_size"] = str(len(content.rstrip(b"\r\n-")))
            fields["file_present"] = "yes"
            continue
        fields[name] = content.rstrip(b"\r\n-").decode("utf-8", "replace")
    return fields


# --------------------------------------------------------------------- hosters


def install_hosters(mock: MockHTTP, prefix: str = "") -> dict[str, str]:
    """Register Doodstream/Streamtape/Vidmoly/UpVid style APIs; return settings."""
    base = mock.url
    mock.state.setdefault("files", {})

    # --- Doodstream -------------------------------------------------------
    mock.route("GET", f"{prefix}/dood/upload/server", lambda req: (200, {"result": f"{base}{prefix}/dood/upload"}, {}))
    mock.route("GET", f"{prefix}/dood/file/move", lambda req: (200, {"result": "ok"}, {}))
    mock.route("GET", f"{prefix}/dood/file/delete", lambda req: (200, {"result": "deleted"}, {}))
    mock.route(
        "GET",
        f"{prefix}/dood/file/list",
        lambda req: (
            200,
            {"result": {"files": [{"file_code": code, "size": 4096} for code in mock.state["files"].get("doodstream", {})]}},
            {},
        ),
    )

    def dood_upload(req: dict[str, Any]):
        code = f"dood{len(mock.state['files'].get('doodstream', {})) + 1}"
        mock.state["files"].setdefault("doodstream", {})[code] = len(req["body"])
        return 200, {"result": {"filecode": code}}, {}

    mock.route("POST", f"{prefix}/dood/upload", dood_upload)

    def dood_info(req: dict[str, Any]):
        code = req["query"].get("file_code", "")
        size = mock.state["files"].get("doodstream", {}).get(code)
        if size is None:
            return 200, {"result": []}, {}
        return 200, {"result": [{"filecode": code, "size": str(size), "title": code}]}, {}

    mock.route("GET", f"{prefix}/dood/file/info", dood_info)

    def dood_remote(req: dict[str, Any]):
        # Dood pulls the link itself: the file is on the account by the time the
        # call answers, which is what the size poll is there to see.
        url = req["query"].get("url", "")
        if not url:
            return 200, {"status": 200, "msg": "no url", "result": {}}, {}
        code = f"doodr{len(mock.state['files'].get('doodstream', {})) + 1}"
        mock.state["files"].setdefault("doodstream", {})[code] = 4096
        mock.state.setdefault("remote_pulls", []).append(url)
        return 200, {"status": 200, "msg": "OK", "result": {"filecode": code}}, {}

    mock.route("GET", f"{prefix}/dood/upload/url", dood_remote)

    # --- Streamtape -------------------------------------------------------
    mock.route("GET", f"{prefix}/st/file/ul", lambda req: (200, {"result": {"url": f"{base}{prefix}/st/upload"}}, {}))
    mock.route("GET", f"{prefix}/st/file/delete", lambda req: (200, {"result": "ok"}, {}))
    mock.route(
        "GET",
        f"{prefix}/st/file/list",
        lambda req: (
            200,
            {"result": {"files": [{"linkid": code, "size": 4096} for code in mock.state["files"].get("streamtape", {})]}},
            {},
        ),
    )
    mock.route("GET", f"{prefix}/st/file/dlticket", lambda req: (200, {"result": {"ticket": "tok123", "wait_time": 0}}, {}))
    mock.route(
        "GET",
        f"{prefix}/st/file/dl",
        lambda req: (200, {"result": {"url": f"{base}{prefix}/media/restored.mp4"}}, {}),
    )

    def st_upload(req: dict[str, Any]):
        code = f"st{len(mock.state['files'].get('streamtape', {})) + 1}"
        mock.state["files"].setdefault("streamtape", {})[code] = len(req["body"])
        return 200, {"result": {"id": code}}, {}

    mock.route("POST", f"{prefix}/st/upload", st_upload)

    # --- UpVid (multipart: ticket, part PUTs, complete, processed) --------
    def uv_start(req: dict[str, Any]):
        payload = json.loads(req["body"] or b"{}")
        size = int(payload.get("size") or 0)
        part_size = 4096
        parts = max(1, -(-size // part_size))
        code = f"uv{len(mock.state['files'].get('upvid', {})) + 1}"
        mock.state.setdefault("uv_uploads", {})[code] = {"size": size, "parts": parts}
        return 201, {
            "uploadId": f"ticket-{code}",
            "publicId": code,
            "partSize": part_size,
            "parts": [
                {"partNumber": n, "url": f"{base}{prefix}/uv/part/{code}/{n}"}
                for n in range(1, parts + 1)
            ],
        }, {}

    def uv_part(req: dict[str, Any]):
        mock.state.setdefault("uv_parts", []).append(len(req["body"]))
        number = req["path"].rsplit("/", 1)[-1]
        return 200, {"ok": True}, {"ETag": f'"etag-{number}"'}

    def uv_complete(req: dict[str, Any]):
        ticket = req["path"].split("/")[-2]
        code = ticket.split("-", 1)[-1]
        return 200, {"publicId": code, "status": "processing"}, {}

    def uv_status(req: dict[str, Any]):
        code = req["path"].split("/")[-2]
        if code not in mock.state.get("uv_uploads", {}):
            return 404, {"error": "not_found"}, {}
        return 200, {"publicId": code, "status": "live", "reason": None}, {}

    def uv_file(req: dict[str, Any]):
        code = req["path"].rsplit("/", 1)[-1]
        if code not in mock.state.get("uv_uploads", {}):
            return 404, {"error": "not_found"}, {}
        mock.state["files"].setdefault("upvid", {})[code] = 4096
        return 200, {
            "publicId": code,
            "status": "live",
            "url": f"{base}{prefix}/media/{code}.mp4",
            "pageUrl": f"https://upvid.example/f/{code}",
            "thumbnailUrl": f"https://upvid.example/t/{code}.webp",
            "embedUrl": None,
        }, {}

    def uv_uploads_any(req: dict[str, Any]):
        # The router only understands prefix wildcards, so the ticket id and
        # the trailing action are read off the path.
        if req["path"].endswith("/complete"):
            return uv_complete(req)
        return 404, {"error": "not found"}, {}

    def uv_files_any(req: dict[str, Any]):
        if req["path"].endswith("/status"):
            return uv_status(req)
        return uv_file(req)

    mock.route("POST", f"{prefix}/uv/uploads", uv_start)
    mock.route("POST", f"{prefix}/uv/uploads/*", uv_uploads_any)
    mock.route("PUT", f"{prefix}/uv/part/*", uv_part)
    mock.route("GET", f"{prefix}/uv/files/*", uv_files_any)
    mock.route(
        "GET",
        f"{prefix}/uv/me/files",
        lambda req: (
            200,
            {
                "page": 1,
                "pageSize": 50,
                "total": len(mock.state.get("uv_uploads", {})),
                "files": [
                    {"publicId": code, "name": f"{code}.mp4", "sizeBytes": 4096, "status": "live"}
                    for code in mock.state.get("uv_uploads", {})
                ],
            },
            {},
        ),
    )
    mock.route("DELETE", f"{prefix}/uv/files/*", lambda req: (200, {"ok": True}, {}))

    # --- hoster3 (a rebrand of the XFileSharing client) -------------------
    mock.route(
        "GET",
        f"{prefix}/hoster3/upload/server",
        lambda req: (200, {"result": f"{base}{prefix}/hoster3/upload", "sess_id": "sess"}, {}),
    )

    def hoster3_upload(req: dict[str, Any]):
        code = f"vh{len(mock.state['files'].get('hoster3', {})) + 1}"
        mock.state["files"].setdefault("hoster3", {})[code] = len(req["body"])
        return 200, {"result": {"file_code": code, "file_status": "OK"}}, {}

    mock.route("POST", f"{prefix}/hoster3/upload", hoster3_upload)
    # The router only knows trailing wildcards, so this serves the CDN mp4 that
    # UpVid hands back for any file it holds.
    mock.route("GET", f"{prefix}/media/*", lambda req: (200, MP4_BYTES, {"Content-Type": "video/mp4"}))

    # --- Byse (real REST API: parts, remote pulls, clones) ----------------
    def byse_file(code: str, size: int = 4096) -> dict[str, Any]:
        return {
            "code": code,
            "title": "clip",
            "status": "ready",
            "size_bytes": size,
            "watch_url": f"https://byse.example/d/{code}",
            "embed_url": f"https://byse.example/e/{code}",
            "images": {"poster": f"https://img.example/{code}.jpg"},
        }

    mock.route(
        "GET",
        f"{prefix}/byse/account",
        lambda req: (
            200,
            {"data": {"files": 1, "storage": {"used_bytes": 4096}, "limits": {"file_bytes": 10 ** 9}}},
            {},
        ),
    )

    def byse_upload_start(req: dict[str, Any]):
        payload = json.loads(req["body"] or b"{}")
        mock.state["byse_upload"] = payload
        size = int(payload.get("size_bytes") or 0)
        part_size = 4096
        parts = max(1, -(-size // part_size))
        return 200, {
            "data": {
                "id": "up1",
                "part_url": f"{base}{prefix}/byse/part/{{n}}",
                "part_size": part_size,
                "parts": parts,
                "state_url": f"{base}{prefix}/byse/uploads/up1",
            }
        }, {}

    def byse_part(req: dict[str, Any]):
        number = req["path"].rsplit("/", 1)[-1]
        mock.state.setdefault("byse_parts", {})[number] = len(req["body"])
        return 200, {"ok": True}, {}

    mock.route("POST", f"{prefix}/byse/uploads", byse_upload_start)
    mock.route("GET", f"{prefix}/byse/uploads/up1", lambda req: (200, {"state": "done", "code": "bysemulti"}, {}))
    # Byse takes the parts with POST. A PUT is what the node silently drops, so
    # the mock answers it the way the real one does: no answer at all.
    mock.route("POST", f"{prefix}/byse/part/*", byse_part)
    mock.route("PUT", f"{prefix}/byse/part/*", lambda req: (405, {"error": "method_not_allowed"}, {}))
    mock.route("GET", f"{prefix}/byse/files", lambda req: (200, {"data": [byse_file("bysemulti")]}, {}))
    mock.route("GET", f"{prefix}/byse/files/*", lambda req: (
        200,
        {"data": byse_file(req["path"].rsplit("/", 1)[-1])},
        {},
    ))

    def byse_remote(req: dict[str, Any]):
        payload = json.loads(req["body"] or b"{}")
        links = payload.get("links") or [{}]
        url = str(links[0].get("url") or "")
        mock.state.setdefault("byse_remote_calls", []).append(url)
        if "refuse" in url:
            return 200, {"data": [{"error": "not_found", "message": "source gone"}]}, {}
        code = f"remotemock{len(mock.state['byse_remote_calls'])}"
        mock.state.setdefault("byse_remote_state", {})[code] = (
            {"state": "failed", "reason": "not_found", "message": "gone"} if "fail" in url
            else {"state": "done", "done_bytes": 4096, "size_bytes": 4096}
        )
        return 200, {"data": [{"code": code}]}, {}

    def byse_remote_state(req: dict[str, Any]):
        code = req["path"].rsplit("/", 1)[-1]
        return 200, {"data": byse_file(code) | mock.state["byse_remote_state"].get(code, {"state": "done"})}, {}

    def byse_clone(req: dict[str, Any]):
        payload = json.loads(req["body"] or b"{}")
        mock.state.setdefault("byse_clones", []).append(payload)
        return 200, {"data": [{"code": "byseclone"}]}, {}

    mock.route("POST", f"{prefix}/byse/remote-uploads", byse_remote)
    mock.route("GET", f"{prefix}/byse/remote-uploads/*", byse_remote_state)
    mock.route("POST", f"{prefix}/byse/files/clone", byse_clone)

    # --- static media -----------------------------------------------------
    mock.route("GET", f"{prefix}/media/restored.mp4", lambda req: (200, MP4_BYTES, {"Content-Type": "video/mp4"}))
    return {
        "doodstream_api": f"{base}{prefix}/dood",
        "streamtape_api": f"{base}{prefix}/st",
        "upvid_api": f"{base}{prefix}/uv",
        "byse_api": f"{base}{prefix}/byse",
        "base": base,
        "prefix": prefix,
    }


def hoster_settings(mock: MockHTTP, prefix: str = "") -> dict[str, Any]:
    """Settings block that points every client at the mock, with keys set."""
    endpoints = install_hosters(mock, prefix)
    return {
        "doodstream_key": "dood-key",
        "doodstream_api": endpoints["doodstream_api"],
        "doodstream_domain": "https://dood.example",
        "streamtape_login": "st-user",
        "streamtape_key": "st-key",
        "streamtape_api": endpoints["streamtape_api"],
        "streamtape_domain": "https://streamtape.example",
        "byse_key": "byse-key",
        "byse_api": endpoints["byse_api"],
        "byse_domain": "byse.example",
        # UpVid is retired as a mirror but its client is still exercised.
        "upvid_key": "uv-key",
        "upvid_api": endpoints["upvid_api"],
        "upvid_domain": "https://upvid.example",
        "primary_host": "doodstream",
    }


# ------------------------------------------------------------------ source site


def install_site(mock: MockHTTP, prefix: str = "/site") -> str:
    """A crawlable source: list page, two video pages, sitemap, WP API, list pages."""
    pages = {
        1: ("First video", f"{mock.url}{prefix}/media/1.mp4"),
        2: ("Second video", f"{mock.url}{prefix}/media/2.mp4"),
    }

    def list_page(req: dict[str, Any]):
        links = "".join(f'<a href="{prefix}/v/{n}">{title}</a>' for n, (title, _) in pages.items())
        html = f"<html><head><title>Videos</title></head><body>{links}</body></html>"
        return 200, html, {"Content-Type": "text/html"}

    mock.route("GET", f"{prefix}/", list_page)

    for number, (title, stream) in pages.items():
        def video_page(req: dict[str, Any], number=number, title=title, stream=stream):
            html = (
                f"<html><head><title>{title}</title>"
                f'<meta property="og:image" content="{mock.url}{prefix}/thumb/{number}.jpg">'
                f'<meta property="og:video:duration" content="{42 if number == 1 else 43}"></head>'
                f'<body><video src="{stream}" poster="{mock.url}{prefix}/thumb/{number}.jpg"></video></body></html>'
            )
            return 200, html, {"Content-Type": "text/html"}

        mock.route("GET", f"{prefix}/v/{number}", video_page)
        mock.route("GET", f"{prefix}/media/{number}.mp4", lambda req: (200, MP4_BYTES, {"Content-Type": "video/mp4"}))
        mock.route("GET", f"{prefix}/thumb/{number}.jpg", lambda req: (200, b"\xff\xd8\xff\xd9", {"Content-Type": "image/jpeg"}))

    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?><urlset>'
        f"<loc>{mock.url}{prefix}/v/1</loc><loc>{mock.url}{prefix}/v/2</loc>"
        "</urlset>"
    )
    mock.route("GET", f"{prefix}/sitemap.xml", lambda req: (200, sitemap, {"Content-Type": "application/xml"}))
    # Sitemap adapters look at the host root, so serve it there too
    mock.route("GET", "/sitemap.xml", lambda req: (200, sitemap, {"Content-Type": "application/xml"}))

    def wp_api(req: dict[str, Any]):
        items = [
            {"link": f"{mock.url}{prefix}/v/1", "title": {"rendered": "First video"}},
            {"link": f"{mock.url}{prefix}/v/2", "title": {"rendered": "Second video"}},
        ]
        return 200, items, {"Content-Type": "application/json"}

    mock.route("GET", "/wp-json/wp/v2/posts", wp_api)

    def list_page_two(req: dict[str, Any]):
        number = int(req["query"].get("page", "1"))
        link = f'{mock.url}{prefix}/v/{number}'
        html = f'<html><body><a href="{link}">Video {number}</a></body></html>'
        return 200, html, {"Content-Type": "text/html"}

    mock.route("GET", "/list", list_page_two)
    return f"{mock.url}{prefix}/"


# ------------------------------------------------------------- cloud endpoints


def install_turso(mock: MockHTTP, rows: list[dict[str, Any]] | None = None, prefix: str = "/turso") -> str:
    """Minimal libSQL pipeline endpoint: answers selects, records upserts."""
    store = {"rows": rows or [], "upserts": []}

    def pipeline(req: dict[str, Any]):
        payload = json.loads(req["body"] or b"{}")
        results = []
        for item in payload.get("requests", []):
            if item.get("type") != "execute":
                continue
            sql = (item["stmt"].get("sql") or "").strip().lower()
            if sql.startswith("select"):
                window = _window(sql, len(store["rows"]))
                results.append(
                    {
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": [{"name": key} for key in (store["rows"][0].keys() if store["rows"] else ["id"])],
                                "rows": [
                                    [
                                        {"type": "null"}
                                        if row.get(col) is None
                                        else {"type": "text", "value": str(row.get(col))}
                                        for col in (store["rows"][0].keys() if store["rows"] else ["id"])
                                    ]
                                    for row in store["rows"][window]
                                ],
                            },
                        },
                    }
                )
            else:
                store["upserts"].append(sql)
                results.append({"type": "ok", "response": {"type": "execute", "result": {"cols": [], "rows": []}}})
        return 200, {"results": results}, {}

    mock.route("POST", f"{prefix}/v2/pipeline", pipeline)
    mock.state["turso"] = store
    return f"{mock.url}{prefix}"


def install_supabase_mgmt(mock: MockHTTP, rows: list[dict[str, Any]] | None = None) -> str:
    store = {"rows": rows or [], "queries": []}

    def query(req: dict[str, Any]):
        payload = json.loads(req["body"] or b"{}")
        sql = (payload.get("query") or "").strip().lower()
        store["queries"].append(sql)
        if sql.startswith("select"):
            return 200, store["rows"][_window(sql, len(store["rows"]))], {}
        return 200, [], {}

    mock.route("POST", "/v1/projects/test-project/database/query", query)
    mock.state["supabase"] = store
    return mock.url


def _window(sql: str, total: int) -> slice:
    """Apply the LIMIT/OFFSET in a SQL string to a Python row list."""
    import re

    limit_match = re.search(r"limit\s+(\d+)", sql)
    offset_match = re.search(r"offset\s+(\d+)", sql)
    limit = int(limit_match.group(1)) if limit_match else total
    offset = int(offset_match.group(1)) if offset_match else 0
    return slice(offset, offset + limit)


def byse_settings(mock: MockHTTP, prefix: str = "") -> dict[str, Any]:
    """Keys for the Byse pair, on top of :func:`hoster_settings`.

    Kept separate so tests about the original three hosters still see exactly
    those three: enabling Byse adds two more upload targets.
    """
    endpoints = install_hosters(mock, prefix)
    return hoster_settings(mock, prefix) | {
        "byse_key": "byse-key",
        "byse_api": endpoints["byse_api"],
        "byse_domain": "byse.example",
        "byse_wait_seconds": "20",
        "byse_poll_seconds": "1",
        "byse_backup_key": "byse-backup-key",
        "byse_backup_api": endpoints["byse_api"],
        "byse_backup_domain": "byse.example",
    }
