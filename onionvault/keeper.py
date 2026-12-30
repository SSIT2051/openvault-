"""Keep the edge keeper able to act for this box.

The cron keeper on the Worker is the only thing that can wake a paused sandbox,
and it proves itself with a copy of this sandbox's API key that lives as a
Worker secret. When the sandbox is replaced the key rotates, the copy goes
stale, the keeper answers `unauthorized` to every run, and nothing wakes the
box: an overnight pause became a six hour outage with no error on either side,
because the keeper logs its refusal where nobody reads it and the sandbox was
asleep and could not. This checks the keeper on a timer and puts the live key
back when it refuses it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import requests

DEFAULT_KEEPER_URL = "https://onionvault-api.pns2051gaimer.workers.dev"
DEFAULT_SCRIPT = "onionvault-api"
KEY_FILE = "openhhands_key"


def key(home: str | Path) -> str:
    """This sandbox's API key: the environment first, then the file on disk."""
    live = os.environ.get("OPENHANDS_API_KEY", "").strip()
    if live:
        return live
    try:
        return (Path(home) / KEY_FILE).read_text().strip()
    except OSError:
        return ""


def remember(home: str | Path) -> bool:
    """Write the environment key to disk so a keeper-started process finds it."""
    live = os.environ.get("OPENHANDS_API_KEY", "").strip()
    if not live:
        return False
    path = Path(home) / KEY_FILE
    try:
        path.write_text(live)
        path.chmod(0o600)
    except OSError:
        return False
    return True


def keeper_url(settings) -> str:
    return (settings.str("keeper_url").strip() or DEFAULT_KEEPER_URL).rstrip("/")


def probe(settings, home: str | Path, *, timeout: int = 20) -> dict:
    """Ask the keeper for its last run, which is also an auth check."""
    token = key(home)
    if not token:
        return {"ok": False, "status": 0, "error": "no API key on this box"}
    url = f"{keeper_url(settings)}/__keeper"
    try:
        response = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    except requests.RequestException as error:
        return {"ok": False, "status": 0, "error": f"{type(error).__name__}: {error}"[:200]}
    try:
        body = response.json()
    except ValueError:
        body = {"raw": response.text[:200]}
    return {"ok": bool(response.ok and body.get("ok")), "status": response.status_code, "body": body}


def push_secret(settings, home: str | Path, *, timeout: int = 30) -> dict:
    """Store this box's key as the Worker secret, which is what the keeper reads."""
    token = key(home)
    account = settings.str("cloudflare_account_id").strip()
    cf_token = settings.str("cloudflare_api_token").strip() or os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    script = settings.str("keeper_script").strip() or DEFAULT_SCRIPT
    if not (token and account and cf_token):
        return {"ok": False, "error": "keeper key, account id or Cloudflare token is missing"}
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/workers/scripts/{script}/secrets"
    payload = json.dumps({"name": "OPENHANDS_API_KEY", "text": token, "type": "secret_text"})
    try:
        response = requests.put(
            url,
            data=payload,
            headers={"Authorization": f"Bearer {cf_token}", "Content-Type": "application/json"},
            timeout=timeout,
        )
    except requests.RequestException as error:
        return {"ok": False, "error": f"{type(error).__name__}: {error}"[:200]}
    if not response.ok:
        return {"ok": False, "error": f"HTTP {response.status_code}: {response.text[:160]}"}
    return {"ok": True}


def ensure(settings, home: str | Path) -> dict:
    """Probe the keeper, and repair its key when it answers that it does not know us."""
    state = probe(settings, home)
    if state["ok"]:
        return state
    if state["status"] not in (401, 403):
        return state
    pushed = push_secret(settings, home)
    if not pushed["ok"]:
        return {**state, "rekeyed": False, "rekey_error": pushed["error"]}
    # A secret change reaches the running Worker within a second or two.
    for _ in range(5):
        again = probe(settings, home, timeout=10)
        if again["ok"]:
            return {**again, "rekeyed": True}
    return {**state, "rekeyed": False, "rekey_error": "the keeper still refuses the new key"}
