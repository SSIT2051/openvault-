"""Publish the poster frames as static files beside the site.

A card picture that only exists on the sandbox disk is a card picture the edge
cannot cache: every cold colo has to wake the sandbox, wait for the file, and
fall back to a source-site image that has usually expired. Copying the posters
to a Pages project puts them on the same CDN as the site itself, so the first
visitor of a colo waits ~100 ms instead of ~1 s, and a sleeping sandbox costs
nothing at all.

Only the files change between deploys, and Pages uploads by hash, so a run that
adds ten posters sends ten files.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import thumbs
from .config import Settings

PROJECT = "onionvault-img"
BASE = f"https://{PROJECT}.pages.dev"
STATE = "poster-publish.json"

# Pages serves a static file with `max-age=0, must-revalidate`, which turns
# every card into a conditional request. The pictures never change, so say so.
HEADERS = "/*\n  Cache-Control: public, max-age=31536000, immutable\n  X-Robots-Tag: noindex\n"


def state_path(home: str | Path) -> Path:
    return Path(home) / STATE


def state(home: str | Path) -> dict[str, Any]:
    try:
        return json.loads(state_path(home).read_text())
    except (OSError, ValueError):
        return {}


def poster_count(home: str | Path) -> int:
    directory = thumbs.directory(home)
    return sum(1 for path in directory.glob("gen-*.jpg") if path.stat().st_size > 0)


def pending(home: str | Path) -> int:
    """How many posters the CDN does not have yet."""
    return max(0, poster_count(home) - int(state(home).get("published") or 0))


def url_for(media_id: int) -> str:
    return f"{BASE}/gen-{int(media_id)}.jpg"


def _wrangler() -> list[str] | None:
    binary = shutil.which("wrangler")
    if binary:
        return [binary]
    if shutil.which("npx"):
        return ["npx", "--yes", "wrangler"]
    return None


def due(home: str | Path, settings: Settings) -> bool:
    if not settings.bool("posters_enabled"):
        return False
    if not os.environ.get("CLOUDFLARE_API_TOKEN"):
        return False
    minutes = max(1, settings.int("poster_publish_minutes"))
    last = str(state(home).get("at") or "")
    if last:
        try:
            age = time.time() - datetime.fromisoformat(last).timestamp()
        except ValueError:
            age = minutes * 60
        if age < minutes * 60:
            return False
    return pending(home) > 0


def publish(home: str | Path, settings: Settings, *, timeout: int = 600) -> dict[str, Any]:
    """Deploy the poster directory to Pages and remember how many went out."""
    directory = thumbs.directory(home)
    (directory / "_headers").write_text(HEADERS)
    command = _wrangler()
    if command is None:
        return {"ok": False, "error": "wrangler is not installed"}
    started = time.time()
    try:
        done = subprocess.run(
            [
                *command,
                "pages",
                "deploy",
                str(directory),
                "--project-name",
                PROJECT,
                "--branch",
                "main",
                "--commit-dirty=true",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(directory),
            env={**os.environ, "CI": "1", "NO_COLOR": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result = {"ok": False, "error": str(exc)[:200]}
    else:
        output = (done.stdout or "") + (done.stderr or "")
        result = {
            "ok": done.returncode == 0,
            "error": "" if done.returncode == 0 else output[-300:],
            "output": output[-300:],
        }
    result["seconds"] = round(time.time() - started, 1)
    count = poster_count(home)
    marker = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "count": count}
    marker.update({"published": count if result["ok"] else int(state(home).get("published") or 0)})
    state_path(home).write_text(json.dumps(marker))
    result["published"] = marker["published"]
    return result
