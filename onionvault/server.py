"""Entrypoint: python -m onionvault [--port N]."""

from __future__ import annotations

import argparse
import os

import uvicorn

from . import tools
from .api import AppState, create_app
from .config import ensure_dirs


def main() -> None:
    parser = argparse.ArgumentParser(prog="onionvault")
    parser.add_argument("--host", default=os.environ.get("OV_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("OV_PORT", "12000")))
    parser.add_argument("--home", default=os.environ.get("OV_HOME", ""))
    parser.add_argument("--no-workers", action="store_true", help="serve the API only")
    args = parser.parse_args()

    if args.home:
        os.environ["OV_HOME"] = args.home
    ensure_dirs()
    tools.prepare()
    missing = tools.missing()
    if missing:
        print(f"warning: missing tools: {', '.join(missing)}", flush=True)
    if args.no_workers:
        os.environ["OV_AUTOSTART_PIPELINE"] = "0"

    state = AppState()
    app = create_app(state)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
