"""VPS and noVNC status, measured rather than linked.

The sandbox stays awake because a VPS keeps a browser session open, so the
dashboard has to answer a sharper question than "is a link configured": does the
VPS answer, does the noVNC console really accept a WebSocket upgrade, and are the
remote worker nodes still checking in? Each answer here comes from a real
connection, and a failure names the step that failed.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import time
from datetime import UTC
from typing import Any
from urllib.parse import urlsplit

import requests

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _parts(url: str) -> tuple[str, str, int, str, bool]:
    parsed = urlsplit(url if "//" in url else f"https://{url}")
    scheme = parsed.scheme or "https"
    secure = scheme == "https"
    host = parsed.hostname or ""
    port = parsed.port or (443 if secure else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return scheme, host, port, path, secure


def http_probe(url: str, *, token: str = "", timeout: float = 8.0) -> dict[str, Any]:
    """GET a health endpoint and report how long it took."""
    started = time.monotonic()
    headers = {"User-Agent": "onionvault-vps-probe/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        return {"ok": False, "error": str(exc)[:200], "ms": int((time.monotonic() - started) * 1000)}
    body = ""
    try:
        body = resp.text[:2000]
    except requests.RequestException:
        pass
    payload: Any = None
    if body.strip().startswith(("{", "[")):
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
    return {
        "ok": resp.status_code < 400,
        "status": resp.status_code,
        "ms": int((time.monotonic() - started) * 1000),
        "json": payload,
        "error": "" if resp.status_code < 400 else f"HTTP {resp.status_code}",
    }


def tcp_probe(host: str, port: int, *, timeout: float = 6.0) -> dict[str, Any]:
    started = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError as exc:
        return {"ok": False, "error": str(exc)[:160], "ms": int((time.monotonic() - started) * 1000)}
    return {"ok": True, "ms": int((time.monotonic() - started) * 1000)}


def websocket_probe(url: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """Ask for a WebSocket upgrade on the noVNC bridge and read the answer.

    This is the handshake websockify answers; a page that loads but cannot
    upgrade is a console that will sit on "connecting" forever.
    """
    _scheme, host, port, path, secure = _parts(url)
    if not host:
        return {"ok": False, "error": "no host in the noVNC URL"}
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "Sec-WebSocket-Protocol: binary\r\n"
        "Origin: https://" + host + "\r\n"
        "\r\n"
    )
    started = time.monotonic()
    try:
        raw = socket.create_connection((host, port), timeout=timeout)
        if secure:
            context = ssl.create_default_context()
            raw = context.wrap_socket(raw, server_hostname=host)
        after = b""
        with raw:
            raw.sendall(request.encode())
            head = b""
            while b"\r\n\r\n" not in head and len(head) < 8192:
                chunk = raw.recv(2048)
                if not chunk:
                    break
                head += chunk
            if b"\r\n\r\n" in head:
                _headers, after = head.split(b"\r\n\r\n", 1)
            if " 101 " in head.split(b"\r\n", 1)[0].decode("latin-1", "replace") + " ":
                # A VNC server speaks first, so a real bridge hands back the
                # "RFB 003.008" banner; an upgrade with nothing behind it does not.
                raw.settimeout(min(timeout, 5.0))
                try:
                    after += raw.recv(2048)
                except OSError:
                    pass
    except OSError as exc:
        return {"ok": False, "error": str(exc)[:160], "ms": int((time.monotonic() - started) * 1000)}
    text = head.decode("latin-1", "replace")
    status_line = text.split("\r\n", 1)[0]
    upgraded = " 101 " in status_line or status_line.endswith("101")
    banner = b"RFB " in after
    return {
        "ok": upgraded,
        "status": status_line.strip(),
        "upgrade": upgraded,
        "rfb": banner,
        "ms": int((time.monotonic() - started) * 1000),
        "error": "" if upgraded else f"no upgrade: {status_line.strip()[:80]}",
    }


def nodes_report(db) -> dict[str, Any]:
    """Remote worker nodes and how long ago each one checked in."""
    from datetime import datetime

    rows = db.query("SELECT name, kind, last_seen, detail FROM nodes ORDER BY last_seen DESC")
    now = datetime.now(UTC)
    out = []
    for row in rows:
        age = None
        if row["last_seen"]:
            try:
                age = int((now - datetime.fromisoformat(row["last_seen"])).total_seconds())
            except ValueError:
                age = None
        out.append(
            {
                "name": row["name"],
                "kind": row["kind"],
                "last_seen": row["last_seen"],
                "age_seconds": age,
                "alive": age is not None and age < 300,
                "detail": json.loads(row["detail"] or "{}"),
            }
        )
    remote = [node for node in out if not node["name"].startswith("local")]
    return {"nodes": out, "remote": remote, "remote_alive": sum(1 for node in remote if node["alive"])}


def status(db, settings) -> dict[str, Any]:
    """Everything the dashboard shows about the VPS, measured now."""
    novnc = settings.str("vps_novnc_url").strip()
    # The public link is what a viewer opens; the probe reads the same console on
    # loopback so the answer is about the bridge here, not about the CDN in front.
    probe_url = settings.str("vps_probe_url").strip() or novnc
    status_url = settings.str("vps_status_url").strip()
    worker_url = settings.str("vps_worker_url").strip()
    token = settings.str("vps_token")
    report: dict[str, Any] = {
        "label": settings.str("vps_label") or "VPS",
        "novnc_url": novnc,
        "status_url": status_url,
        "worker_url": worker_url,
        "configured": bool(novnc or status_url or worker_url),
    }
    if status_url:
        report["control"] = http_probe(status_url, token=token)
    report["probe_url"] = probe_url
    if probe_url:
        host, port = _parts(probe_url)[1], _parts(probe_url)[2]
        report["tcp"] = tcp_probe(host, port)
        report["page"] = http_probe(probe_url, timeout=8.0)
        bridge = probe_url.replace("/vnc.html", "/websockify").replace("/vnc_lite.html", "/websockify")
        report["websocket"] = websocket_probe(bridge)
    if worker_url:
        report["worker"] = http_probe(worker_url, token=token)
    report.update(nodes_report(db))
    report["console_live"] = bool(report.get("websocket", {}).get("rfb"))
    report["ok"] = bool(
        report.get("websocket", {}).get("ok")
        or report.get("control", {}).get("ok")
        or report.get("worker", {}).get("ok")
    )
    return report
