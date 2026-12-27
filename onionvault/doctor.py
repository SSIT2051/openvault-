"""Watch the box rather than the data.

The maintenance pass looks after rows and hosters; this looks after the
process, the disk, the database file and the worker nodes, and it can run when
the API is down. It only ever does things that are safe to do twice, so the
watchdog can call it every couple of minutes.

    python -m onionvault.doctor              one check, print what is wrong
    python -m onionvault.doctor --loop 300    keep checking, forever
    python -m onionvault.doctor --json        machine-readable snapshot
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import Db
from .config import Settings, home_dir

LEVELS = {"ok": 0, "warn": 1, "bad": 2}


def _probe(port: int, timeout: float = 6.0) -> tuple[int, str]:
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as answer:
            return int(answer.status), answer.read(400).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), ""
    except Exception as exc:  # connection refused, timeout, DNS
        return 0, str(exc)[:120]


def _pid_alive(path: Path) -> int:
    try:
        pid = int(path.read_text().strip())
    except (OSError, ValueError):
        return 0
    if pid <= 0:
        return 0
    try:
        os.kill(pid, 0)
    except OSError:
        return 0
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split()[2]
    except (OSError, IndexError):
        return pid
    return 0 if state == "Z" else pid


def _tail(path: Path, lines: int = 400) -> list[str]:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 64 * 1024))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


class Doctor:
    def __init__(self, home: str | Path | None = None, port: int | None = None):
        self.home = Path(home or home_dir())
        self.port = int(port or os.environ.get("OV_PORT", "12000"))
        self.db_path = self.home / "ov.db"
        self.findings: list[dict[str, Any]] = []
        self.actions: list[str] = []
        self.api_up = False

    # ------------------------------------------------------------ findings

    def note(self, level: str, code: str, message: str, **extra: Any) -> None:
        self.findings.append({"level": level, "code": code, "message": message, **extra})

    def _clear(self, code: str) -> None:
        self.findings = [finding for finding in self.findings if finding["code"] != code]

    def worst(self) -> str:
        level = "ok"
        for finding in self.findings:
            if LEVELS[finding["level"]] > LEVELS[level]:
                level = finding["level"]
        return level

    # -------------------------------------------------------------- checks

    def check_process(self) -> None:
        code, body = _probe(self.port)
        self.api_up = code == 200
        if code != 200:
            self.note("bad", "health", f"API on port {self.port} answers {code or 'nothing'}", body=body[:200])
        else:
            self.note("ok", "health", "API answers 200")
        for name, label in (("watchdog.pid", "watchdog"), ("server.pid", "control plane")):
            if not _pid_alive(self.home / name):
                level = "bad" if name == "server.pid" else "warn"
                self.note(level, name, f"{label} is not running")

    def check_disk(self) -> None:
        usage = shutil.disk_usage(self.home)
        free_gb = usage.free / 1024 ** 3
        total_gb = usage.total / 1024 ** 3
        if free_gb < 1.5:
            self.note("bad", "disk", f"only {free_gb:.1f} GB free of {total_gb:.0f} GB")
        elif free_gb < 3:
            self.note("warn", "disk", f"{free_gb:.1f} GB free of {total_gb:.0f} GB")
        else:
            self.note("ok", "disk", f"{free_gb:.1f} GB free")

    def check_database(self) -> Db | None:
        if not self.db_path.exists():
            self.note("bad", "db", "ov.db is missing")
            return None
        try:
            db = Db(str(self.db_path))
        except Exception as exc:
            self.note("bad", "db", f"ov.db does not open: {exc}")
            return None
        try:
            verdict = db.scalar("PRAGMA quick_check", (), default="?")
        except Exception as exc:
            self.note("bad", "db", f"quick_check failed: {exc}")
            return db
        if str(verdict).lower() != "ok":
            self.note("bad", "db", f"integrity check says {str(verdict)[:160]}")
        else:
            self.note("ok", "db", "integrity check ok")

        wal = Path(f"{self.db_path}-wal")
        if wal.exists():
            size_mb = wal.stat().st_size / 1024 ** 2
            if size_mb > 200:
                self.note("warn", "wal", f"write-ahead log is {size_mb:.0f} MB", mb=round(size_mb))
            else:
                self.note("ok", "wal", f"{size_mb:.0f} MB")
        return db

    def check_queue(self, db: Db | None) -> None:
        if db is None:
            return
        try:
            lease = Settings(db).int("job_lease_seconds") or 180
            rows = db.query(
                "SELECT status, COUNT(*) AS n FROM jobs WHERE kind IN ('download','upload') GROUP BY status"
            )
        except Exception as exc:
            self.note("warn", "queue", f"cannot read the queue: {exc}")
            return
        # A job whose worker died still says "running", so the counts alone
        # cannot tell a busy queue from a stalled one. The lease can.
        stale = db.reset_stale_jobs(lease)
        if stale:
            self.actions.append(f"reset {stale} stale job leases")
            rows = db.query(
                "SELECT status, COUNT(*) AS n FROM jobs WHERE kind IN ('download','upload') GROUP BY status"
            )
        counts = {str(row["status"]): int(row["n"]) for row in rows}
        if counts.get("queued") and not counts.get("running"):
            self.note("warn", "queue-idle", f"{counts['queued']} jobs queued, nothing is running")
        self.note(
            "ok",
            "queue",
            f"{counts.get('queued', 0)} queued, {counts.get('running', 0)} running, "
            f"{counts.get('failed', 0)} failed",
            **counts,
        )

    def check_nodes(self, db: Db | None) -> None:
        if db is None:
            return
        try:
            nodes = db.nodes()
        except Exception:
            return
        if not nodes:
            return
        live = 0
        for node in nodes:
            seen = str(node.get("last_seen") or "")
            age_min = _minutes_since(seen)
            if age_min is not None and age_min > 30:
                self.note("warn", "node", f"{node.get('name')} last reported {age_min:.0f} min ago", node=node.get("name"))
            else:
                live += 1
        if live:
            self.note("ok", "nodes", f"{live} node(s) reporting")

    def check_logs(self) -> None:
        lines = _tail(self.home / "server.log")
        if not lines:
            return
        errors = [line for line in lines if "Maintenance error" in line or "Traceback (most recent call last)" in line]
        if errors:
            self.note("warn", "log", f"{len(errors)} error line(s) in the last 400", sample=errors[-1][:200])
        else:
            self.note("ok", "log", "no recent errors")

    # -------------------------------------------------------------- repairs

    def heal(self, db: Db | None) -> None:
        """Only things that are safe to repeat: checkpoint, trim, forget."""
        if not _pid_alive(self.home / "watchdog.pid") and self.api_up:
            # Nothing supervises the supervisor. `start` only adds the missing
            # loop when the server is already answering.
            try:
                subprocess.run(
                    [str(Path(__file__).resolve().parent.parent / "deploy" / "sandbox.sh"), "start"],
                    capture_output=True,
                    timeout=30,
                    env={**os.environ, "OV_HOME": str(self.home), "OV_PORT": str(self.port)},
                )
                self.actions.append("restarted the watchdog")
                self._clear("watchdog.pid")
                self.note("ok", "watchdog.pid", "watchdog was down and has been started")
            except (OSError, subprocess.SubprocessError):
                pass
        wal = Path(f"{self.db_path}-wal")
        if db is not None and wal.exists() and wal.stat().st_size > 200 * 1024 ** 2:
            try:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.actions.append("checkpointed the write-ahead log")
            except Exception:
                pass
        for name in ("doctor.log", "watchdog.log", "server.log"):
            path = self.home / name
            try:
                if path.exists() and path.stat().st_size > 4 * 1024 ** 2:
                    kept = _tail(path, 800)
                    path.write_text("\n".join(kept) + "\n")
                    self.actions.append(f"trimmed {name}")
            except OSError:
                pass
        if db is not None:
            try:
                forgotten = db.prune_nodes(days=2)
                if forgotten:
                    self.actions.append(f"forgot {forgotten} node(s) silent for 2 days")
            except Exception:
                pass

    # ----------------------------------------------------------------- run

    def run(self) -> dict[str, Any]:
        db = self.check_database()
        self.check_process()
        self.check_disk()
        self.check_queue(db)
        self.check_nodes(db)
        self.check_logs()
        self.heal(db)
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
        snapshot = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "level": self.worst(),
            "findings": self.findings,
            "actions": self.actions,
        }
        return snapshot

    def record(self, snapshot: dict[str, Any]) -> None:
        summary = ", ".join(
            finding["message"] for finding in snapshot["findings"] if finding["level"] != "ok"
        ) or "all clear"
        line = f"{snapshot['at']} {snapshot['level'].upper()} {summary}"
        if snapshot["actions"]:
            line += f" [{'; '.join(snapshot['actions'])}]"
        try:
            with open(self.home / "doctor.log", "a") as handle:
                handle.write(line + "\n")
            (self.home / "doctor.json").write_text(json.dumps(snapshot, indent=1))
        except OSError:
            pass


def _minutes_since(stamp: str) -> float | None:
    if not stamp:
        return None
    text = stamp.replace("Z", "+00:00").replace("+00:00", "+00:00")
    try:
        when = datetime.fromisoformat(text[:32])
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 60


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="onionvault.doctor")
    parser.add_argument("--home", default=os.environ.get("OV_HOME", ""))
    parser.add_argument("--port", type=int, default=int(os.environ.get("OV_PORT", "12000")))
    parser.add_argument("--loop", type=int, default=0, help="seconds between checks (0 = once)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    while True:
        doctor = Doctor(args.home or None, args.port)
        snapshot = doctor.run()
        doctor.record(snapshot)
        if args.json:
            print(json.dumps(snapshot))
        elif not args.quiet or snapshot["level"] != "ok":
            print(f"{snapshot['at']} {snapshot['level'].upper()}")
            for finding in snapshot["findings"]:
                if finding["level"] != "ok":
                    print(f"  {finding['level']}: {finding['message']}")
            for action in snapshot["actions"]:
                print(f"  did: {action}")
        if not args.loop:
            return 0 if snapshot["level"] != "bad" else 1
        time.sleep(max(30, args.loop))


if __name__ == "__main__":
    raise SystemExit(main())
