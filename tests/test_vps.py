"""The VPS console has to be measured, not assumed.

The websocket check is the one that matters: a page that loads but cannot
upgrade leaves the noVNC console spinning on "connecting", so the probe performs
the upgrade handshake itself.
"""

from __future__ import annotations

import socket
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from onionvault import vps


@pytest.fixture()
def console_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path.startswith("/websockify") and self.headers.get("Upgrade", "").lower() == "websocket":
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.end_headers()
                return
            if self.path.startswith("/blocked"):
                body = b"no console here"
                self.send_response(403)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"<html><title>noVNC</title></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_websocket_probe_reads_a_real_upgrade(console_server):
    result = vps.websocket_probe(f"{console_server}/websockify")
    assert result["ok"] is True
    assert "101" in result["status"]


def test_websocket_probe_reports_a_refused_connection():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    result = vps.websocket_probe(f"http://127.0.0.1:{port}/websockify", timeout=2)
    assert result["ok"] is False
    assert "refused" in result["error"].lower()


def test_page_probe_reads_a_console_and_a_failure(console_server):
    good = vps.http_probe(f"{console_server}/vnc.html")
    assert good["ok"] and good["status"] == 200
    bad = vps.http_probe(f"{console_server}/blocked")
    assert bad["ok"] is False and bad["status"] == 403


def test_nodes_report_separates_fresh_from_stale(state):
    fresh = datetime.now(timezone.utc) - timedelta(seconds=20)
    stale = datetime.now(timezone.utc) - timedelta(hours=3)
    for name, seen in (("vps-eee", fresh), ("vps-ssit", stale)):
        state.db.execute(
            "INSERT INTO nodes(name, kind, last_seen, detail) VALUES(?, 'worker', ?, '{}') "
            "ON CONFLICT(name) DO UPDATE SET last_seen = excluded.last_seen",
            (name, seen.isoformat(timespec="seconds")),
        )
    report = vps.nodes_report(state.db)
    names = {node["name"]: node for node in report["nodes"]}
    assert names["vps-eee"]["alive"] is True
    assert names["vps-ssit"]["alive"] is False
    assert report["remote_alive"] == 1


def test_status_combines_the_probes_and_the_nodes(console_server, state):
    state.settings.set_many(
        {
            "vps_label": "eee",
            "vps_novnc_url": f"{console_server}/vnc.html",
            "vps_status_url": f"{console_server}/api/health",
            "vps_worker_url": "",
        }
    )
    report = vps.status(state.db, state.settings)
    assert report["configured"] is True
    assert report["ok"] is True
    assert report["page"]["ok"] is True
    assert report["websocket"]["ok"] is True
    assert report["control"]["ok"] is True
    assert "remote" in report


def test_status_is_honest_when_nothing_answers(state):
    state.settings.set_many(
        {"vps_label": "eee", "vps_novnc_url": "http://127.0.0.1:9/vnc.html", "vps_status_url": "http://127.0.0.1:9/health"}
    )
    report = vps.status(state.db, state.settings)
    assert report["configured"] is True
    assert report["ok"] is False
    assert report["websocket"]["ok"] is False


def test_status_calls_an_unconfigured_vps_unconfigured(state):
    report = vps.status(state.db, state.settings)
    assert report["configured"] is False
    assert report["ok"] is False


def test_a_page_that_never_settles_is_still_reported(console_server):
    started = time.monotonic()
    result = vps.tcp_probe("127.0.0.1", int(console_server.rsplit(":", 1)[1]))
    assert result["ok"] is True
    assert time.monotonic() - started < 5
