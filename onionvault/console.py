"""A browser console for this box: noVNC over the control plane's origin.

The dashboard has to prove it can open a console, not just print a link that
spins on "connecting". Nothing here starts a desktop -- ``deploy/console.sh``
runs Xvfb and x11vnc -- this module serves the noVNC client and proxies the
WebSocket to the VNC server, so the console is reachable on the same public
origin as the API instead of a port nobody can route to.

noVNC talks raw RFB inside binary WebSocket frames, so the proxy only copies
bytes in both directions.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

CLIENT_DIR = "novnc"
VNC_HOST = "127.0.0.1"
VNC_PORT = 5900
CONSOLE_PREFIX = "/console"


def client_dir(home: str | Path) -> Path:
    return Path(home) / CLIENT_DIR


def console_url(settings: Any) -> str:
    """The address a viewer opens; empty unless a public base is configured."""
    base = str(settings.str("public_base_url") or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}{CONSOLE_PREFIX}/vnc.html?autoconnect=1&resize=scale&reconnect=1&path=websockify"


async def _pump_ws_to_socket(ws: WebSocket, writer: asyncio.StreamWriter) -> None:
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return
        chunk = message.get("bytes")
        if chunk is None:
            text = message.get("text")
            if text is None:
                continue
            chunk = text.encode()
        writer.write(chunk)
        await writer.drain()


async def _pump_socket_to_ws(reader: asyncio.StreamReader, ws: WebSocket) -> None:
    while True:
        chunk = await reader.read(65536)
        if not chunk:
            return
        await ws.send_bytes(chunk)


def mount_console(
    app: FastAPI,
    home: str | Path,
    *,
    authorize=None,
    vnc_host: str = VNC_HOST,
    vnc_port: int = VNC_PORT,
) -> bool:
    """Serve noVNC and its WebSocket when the client bundle is installed."""
    directory = client_dir(home)
    if not (directory / "vnc.html").exists():
        return False

    @app.websocket(f"{CONSOLE_PREFIX}/websockify")
    async def console_websockify(ws: WebSocket) -> None:
        # A console is a remote keyboard: only a signed-in dashboard, or the
        # probe on this very machine, may drive it.
        if authorize is not None and not authorize(ws):
            await ws.close(code=1008)
            return
        await ws.accept(subprotocol=(ws.scope.get("subprotocols") or [None])[0])
        try:
            reader, writer = await asyncio.open_connection(vnc_host, vnc_port)
        except OSError:
            await ws.close(code=1011)
            return
        try:
            await asyncio.gather(
                _pump_ws_to_socket(ws, writer),
                _pump_socket_to_ws(reader, ws),
            )
        except (WebSocketDisconnect, ConnectionResetError, BrokenPipeError, RuntimeError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionResetError, BrokenPipeError):
                await writer.wait_closed()
            try:
                await ws.close()
            except RuntimeError:
                pass

    # The static mount swallows every path under the prefix, so it has to be
    # registered after the bridge or the WebSocket never reaches its handler.
    app.mount(f"{CONSOLE_PREFIX}", StaticFiles(directory=str(directory), html=True), name="console")
    return True
