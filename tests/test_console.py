"""The browser console: noVNC served by the app and its WebSocket bridge."""

from __future__ import annotations

import socket
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from onionvault import console


class FakeVnc:
    """A TCP server that behaves like a VNC server at the handshake."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.received = b""
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        try:
            conn, _addr = self.sock.accept()
        except OSError:
            return
        with conn:
            conn.sendall(b"RFB 003.008\n")
            conn.settimeout(5)
            try:
                self.received = conn.recv(64)
            except OSError:
                pass

    def __enter__(self) -> "FakeVnc":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.sock.close()


def _home(tmp_path, *, client: bool = True):
    home = tmp_path / "ov"
    directory = home / "novnc"
    if client:
        directory.mkdir(parents=True)
        (directory / "vnc.html").write_text("<html>noVNC</html>", encoding="utf-8")
    return home


def _app(home, **kwargs) -> FastAPI:
    app = FastAPI()
    assert console.mount_console(app, home, **kwargs) is True
    return app


def test_mount_skips_when_the_client_bundle_is_missing(tmp_path):
    app = FastAPI()

    assert console.mount_console(app, _home(tmp_path, client=False)) is False


def test_console_page_is_served_from_the_client_bundle(tmp_path):
    app = _app(_home(tmp_path))

    with TestClient(app) as client:
        response = client.get("/console/vnc.html")

    assert response.status_code == 200
    assert "noVNC" in response.text


def test_bridge_proxies_the_rfb_banner_both_ways(tmp_path):
    with FakeVnc() as vnc:
        app = _app(_home(tmp_path), vnc_port=vnc.port)
        with TestClient(app) as client:
            with client.websocket_connect("/console/websockify") as ws:
                assert ws.receive_bytes() == b"RFB 003.008\n"
                ws.send_bytes(b"RFB 003.008\n")
                vnc.thread.join(timeout=5)

    assert vnc.received == b"RFB 003.008\n"


def test_console_url_follows_the_public_base():
    class Settings:
        def __init__(self, base: str):
            self.base = base

        def str(self, key: str) -> str:
            return self.base if key == "public_base_url" else ""

    url = console.console_url(Settings("https://ov.example/"))
    assert url.startswith("https://ov.example/console/vnc.html?")
    assert "path=websockify" in url
    assert console.console_url(Settings("")) == ""


def test_bridge_refuses_an_unauthorised_viewer(tmp_path):
    with FakeVnc() as vnc:
        app = _app(_home(tmp_path), vnc_port=vnc.port, authorize=lambda _ws: False)
        with TestClient(app) as client:
            with pytest.raises(Exception):
                with client.websocket_connect("/console/websockify"):
                    pass
