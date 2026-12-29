"""Hourly off-box backup: SQLite snapshot, settings and manifest to GitHub.

Media bytes are not shipped: a single file runs to gigabytes and the hosters
already hold the copies, so the bundle carries the database, the settings
(secrets included), and a manifest of every media row with its mirrors and
local file, which is what a restore actually needs to rebuild the catalogue
and re-fetch whatever is missing.

The bundle is tar.gz + AES-256 (openssl, PBKDF2) because it holds API keys,
and it is force-pushed as a single commit on a dedicated branch so the
repository does not grow by one snapshot per hour.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

BUNDLE_NAME = "onionvault-backup.tar.gz.enc"
MARKER = "backup.json"


def work_dir(db, settings) -> Path:
    """Where bundles live: the app home, derived from the database file.

    The ``home`` setting is only a hint; the database path is authoritative, so
    a test or a second instance never writes backups into the source tree.
    """
    home = settings.str("home")
    if home:
        return Path(home)
    return Path(getattr(db, "path", "ov.db")).parent


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def passphrase(settings, db=None) -> str:
    """Backup key: setting first, then an env var, then a file outside the repo."""
    value = settings.str("backup_passphrase")
    if value:
        return value
    env = os.environ.get("OV_BACKUP_PASSPHRASE", "")
    if env:
        settings.set_many({"backup_passphrase": env})
        return env
    home = Path(settings.str("home")) if settings.str("home") else Path(getattr(db, "path", "ov.db")).parent
    path = home / "backup_passphrase"
    if path.exists():
        value = path.read_text().strip()
    else:
        value = hashlib.sha256(os.urandom(32)).hexdigest()
        path.write_text(value + "\n")
        os.chmod(path, 0o600)
    settings.set_many({"backup_passphrase": value})
    return value


def _snapshot(db_path: Path, target: Path) -> None:
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    dest = sqlite3.connect(target)
    try:
        source.backup(dest)
    finally:
        dest.close()
        source.close()


def _manifest(db) -> dict[str, Any]:
    media = db.query(
        "SELECT id, site_id, page_url, title, status, size, duration, local_path, error FROM media"
    )
    hosts: dict[int, dict[str, str]] = {}
    for row in db.query("SELECT media_id, host, remote_id, url, status FROM media_hosts"):
        hosts.setdefault(int(row["media_id"]), {})[row["host"]] = row["url"] or row["remote_id"]
    local_bytes = 0
    for row in media:
        path = row.get("local_path") or ""
        if path and Path(path).exists():
            local_bytes += Path(path).stat().st_size
        row["hosts"] = hosts.get(int(row["id"]), {})
    return {
        "generated_at": _now(),
        "media_count": len(media),
        "media_local_bytes": local_bytes,
        "hosts": {row["host"]: int(row["n"]) for row in db.query(
            "SELECT host, COUNT(*) AS n FROM media_hosts WHERE status = 'uploaded' GROUP BY host"
        )},
        "media": media,
    }


def build(db, settings, *, keep_local: int = 3) -> dict[str, Any]:
    """Write an encrypted bundle; returns its path, size, digest and contents."""
    home = work_dir(db, settings)
    work = home / "backups"
    work.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    plain = work / f"onionvault-{stamp}.tar.gz"
    encrypted = work / f"onionvault-{stamp}.tar.gz.enc"
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        _snapshot(Path(getattr(db, "path", home / "ov.db")), stage / "ov.db")
        (stage / "settings.json").write_text(
            json.dumps(settings.all(), indent=2, sort_keys=True), encoding="utf-8"
        )
        manifest = _manifest(db)
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        (stage / "README.txt").write_text(
            "OnionVault backup\n"
            "1. decrypt:  OV_BACKUP_KEY=<passphrase> openssl enc -d -aes-256-cbc -pbkdf2 -in <bundle> -out ov.tar.gz -pass env:OV_BACKUP_KEY\n"
            "2. unpack:   tar xzf ov.tar.gz   (ov.db, settings.json, manifest.json)\n"
            "3. restore:  start with OV_HOME pointing at a directory holding ov.db, then sync + repair.\n"
            "Media bytes are not in the bundle; manifest.json lists the hoster links for each row.\n",
            encoding="utf-8",
        )
        with tarfile.open(plain, "w:gz") as tar:
            for name in ("ov.db", "settings.json", "manifest.json", "README.txt"):
                tar.add(stage / name, arcname=name)
    try:
        subprocess.run(
            [
                "openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt",
                "-in", str(plain), "-out", str(encrypted),
                "-pass", "env:OV_BACKUP_KEY",
            ],
            check=True,
            env={**os.environ, "OV_BACKUP_KEY": passphrase(settings, db)},
            capture_output=True,
            timeout=1800,
        )
    finally:
        # The plain bundle holds settings.json, which holds every hoster key.
        # Leaving it behind when openssl failed put the lot in the backups
        # directory in the clear, where nothing ever deleted it.
        plain.unlink(missing_ok=True)
        if not encrypted.exists():
            encrypted.unlink(missing_ok=True)
    digest = _digest(encrypted)
    info = {
        "path": str(encrypted),
        "bytes": encrypted.stat().st_size,
        "sha256": digest,
        "created_at": _now(),
        "media_count": manifest["media_count"],
        "hosts": manifest["hosts"],
    }
    _prune(work, keep_local)
    return info


def _prune(work: Path, keep: int) -> None:
    bundles = sorted(work.glob("onionvault-*.tar.gz.enc"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in bundles[max(1, keep):]:
        stale.unlink(missing_ok=True)
    # A plain bundle is only ever a leftover from a failed encryption.
    for stray in work.glob("onionvault-*.tar.gz"):
        stray.unlink(missing_ok=True)


def _digest(path: Path) -> str:
    """SHA-256 of a file, read in chunks: a bundle can be larger than memory."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def remote_url(repo: Path, token: str = "") -> str:
    """HTTPS URL of the repository's origin, with a token when one is given."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"],
        capture_output=True, text=True, check=False, timeout=60,
    )
    url = proc.stdout.strip()
    if not url:
        raise RuntimeError(f"{repo} has no origin remote")
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url.split(":", 1)[1]
    if token and url.startswith("https://github.com/"):
        url = "https://x-access-token:%s@github.com/%s" % (token, url.split("github.com/", 1)[1])
    return url


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False, timeout=600
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def push(repo: Path, bundle: Path, *, branch: str, token: str = "", message: str = "") -> str:
    """Force-push a one-commit branch holding the bundle (no growing history)."""
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        _git(stage, "init", "-q", "-b", branch)
        shutil.copy2(bundle, stage / BUNDLE_NAME)
        (stage / MARKER).write_text(
            json.dumps(
                {
                    "created_at": _now(),
                    "bytes": bundle.stat().st_size,
                    "sha256": _digest(bundle),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        _git(stage, "add", "-A")
        _git(
            stage,
            "-c", "user.name=onionvault-backup",
            "-c", "user.email=backup@onionvault.local",
            "commit", "-q", "-m", message or f"backup {_now()}",
        )
        _git(stage, "push", "--force", "-q", remote_url(repo, token), f"HEAD:refs/heads/{branch}")
    return branch


def due(settings) -> bool:
    if not settings.bool("backup_enabled"):
        return False
    last = settings.str("backup_last_at")
    if not last:
        return True
    try:
        # The stamp is UTC; time.mktime reads local time, so on any box that is
        # not on UTC the interval ran hours early or late.
        last_ts = calendar.timegm(time.strptime(last, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return True
    return (time.time() - last_ts) >= max(5, settings.int("backup_interval_minutes")) * 60


def run(db, settings, *, force: bool = False, token: str = "") -> dict[str, Any]:
    """Build and push a bundle when the interval elapsed (or `force`)."""
    if not force and not due(settings):
        return {"ran": False, "reason": "not due", "last_at": settings.str("backup_last_at")}
    try:
        passphrase(settings, db)
        info = build(db, settings, keep_local=settings.int("backup_keep_local") or 3)
        repo = Path(settings.str("backup_repo") or Path.cwd())
        branch = settings.str("backup_branch") or "backup"
        pushed = ""
        error = ""
        if settings.bool("backup_push"):
            try:
                pushed = push(
                    repo, Path(info["path"]), branch=branch, token=token or os.environ.get("GITHUB_TOKEN", "")
                )
            except Exception as exc:
                error = str(exc)[:300]
        settings.set_many({"backup_last_at": info["created_at"]})
        db.event(
            "backup",
            f"bundle {info['bytes'] // 1024} KiB, {info['media_count']} rows"
            + (f", pushed to {pushed}" if pushed else "")
            + (f", push failed: {error}" if error else ""),
            level="warn" if error else "info",
            meta=info,
        )
        return {"ran": True, "pushed": pushed, "error": error, **info}
    except Exception as exc:  # keep the maintenance loop alive
        db.event("backup", f"failed: {exc}"[:300], level="error")
        return {"ran": True, "error": str(exc)[:300]}


def status(settings, db=None) -> dict[str, Any]:
    home = work_dir(db, settings)
    work = home / "backups"
    bundles = []
    for path in sorted(work.glob("onionvault-*.tar.gz.enc"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]:
        bundles.append({"name": path.name, "bytes": path.stat().st_size,
                        "mtime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(path.stat().st_mtime))})
    return {
        "enabled": settings.bool("backup_enabled"),
        "interval_minutes": settings.int("backup_interval_minutes"),
        "last_at": settings.str("backup_last_at"),
        "branch": settings.str("backup_branch") or "backup",
        "push": settings.bool("backup_push"),
        "due": due(settings),
        "bundles": bundles,
    }
