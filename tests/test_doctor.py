"""The doctor watches the box: process, disk, database, queue and nodes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from onionvault import doctor as doctor_mod


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A home directory with a database, no processes and no listeners."""
    from onionvault.db import Db

    home = tmp_path / "ov"
    home.mkdir()
    db = Db(str(home / "ov.db"))
    monkeypatch.setattr(doctor_mod.shutil, "disk_usage", lambda _p: _Usage(60 * 1024 ** 3, 50 * 1024 ** 3, 10 * 1024 ** 3))
    return home, db


class _Usage:
    def __init__(self, total, used, free):
        self.total = total
        self.used = used
        self.free = free


def test_a_missing_process_and_a_dead_api_are_reported(box):
    home, _db = box

    snapshot = doctor_mod.Doctor(home, port=1).run()

    codes = {finding["code"]: finding["level"] for finding in snapshot["findings"]}
    assert codes["health"] == "bad"
    assert codes["server.pid"] == "bad"
    assert codes["watchdog.pid"] == "warn"
    assert snapshot["level"] == "bad"


def test_a_healthy_box_is_all_clear(box, monkeypatch):
    home, _db = box
    monkeypatch.setattr(doctor_mod, "_probe", lambda port, timeout=6.0: (200, '{"ok":true}'))
    (home / "server.pid").write_text(str(__import__("os").getpid()))
    (home / "watchdog.pid").write_text(str(__import__("os").getpid()))

    snapshot = doctor_mod.Doctor(home, port=1).run()

    assert snapshot["level"] == "ok"
    assert (home / "doctor.json").exists() is False  # record() writes it, run() does not
    doctor_mod.Doctor(home, port=1).record(snapshot)
    assert json.loads((home / "doctor.json").read_text())["level"] == "ok"
    assert "all clear" in (home / "doctor.log").read_text()


def test_a_low_disk_is_a_fault_not_a_note(box, monkeypatch):
    home, _db = box
    monkeypatch.setattr(doctor_mod.shutil, "disk_usage", lambda _p: _Usage(60 * 1024 ** 3, 59 * 1024 ** 3, 1024 ** 3))

    snapshot = doctor_mod.Doctor(home, port=1).run()

    disk = [finding for finding in snapshot["findings"] if finding["code"] == "disk"][0]
    assert disk["level"] == "bad"


def test_queued_work_with_nothing_running_resets_the_lease(box):
    home, db = box
    db.add_media("https://site/v/one")
    db.add_media("https://site/v/two")
    db.queue_downloads(4)
    jobs = db.query("SELECT id FROM jobs WHERE kind = 'download' AND status = 'queued' ORDER BY id")
    assert len(jobs) == 2
    # One worker died holding a lease; the other job is still waiting.
    db.execute(
        "UPDATE jobs SET status = 'running', lease_id = 'dead', updated_at = datetime('now','-2 hours') "
        "WHERE id = ?",
        (jobs[0]["id"],),
    )

    snapshot = doctor_mod.Doctor(home, port=1).run()

    assert any("stale job leases" in action for action in snapshot["actions"])
    assert any(finding["code"] == "queue-idle" for finding in snapshot["findings"])
    assert db.scalar("SELECT COUNT(*) FROM jobs WHERE kind = 'download' AND status = 'running'") == 0
    assert db.scalar("SELECT COUNT(*) FROM jobs WHERE kind = 'download' AND status = 'queued'") == 2


def test_a_silent_node_is_reported(box):
    home, db = box
    db.touch_node("vps-gone", "worker")
    db.execute("UPDATE nodes SET last_seen = '2026-01-01T00:00:00+00:00' WHERE name = 'vps-gone'")

    snapshot = doctor_mod.Doctor(home, port=1).run()

    assert any(finding["code"] == "node" and finding["level"] == "warn" for finding in snapshot["findings"])


def test_old_node_rows_are_forgotten(box):
    home, db = box
    db.touch_node("vps-gone", "worker")
    db.execute("UPDATE nodes SET last_seen = '2026-01-01T00:00:00+00:00' WHERE name = 'vps-gone'")

    snapshot = doctor_mod.Doctor(home, port=1).run()

    assert any("forgot 1 node" in action for action in snapshot["actions"])
    assert db.nodes() == []


def test_a_huge_log_is_trimmed(box):
    home, _db = box
    log = home / "doctor.log"
    log.write_text("x" * 120 + "\n" + ("y" * 120 + "\n") * 40_000)

    snapshot = doctor_mod.Doctor(home, port=1).run()

    assert any("trimmed doctor.log" in action for action in snapshot["actions"])
    assert log.stat().st_size < 4 * 1024 ** 2


def test_minutes_since_reads_the_stamps_the_database_writes():
    assert doctor_mod._minutes_since("") is None
    assert doctor_mod._minutes_since("not a date") is None
    assert doctor_mod._minutes_since("2026-12-27T11:00:00+00:00") > 1


def test_a_dead_watchdog_is_started_again(box, monkeypatch):
    home, _db = box
    monkeypatch.setattr(doctor_mod, "_probe", lambda port, timeout=6.0: (200, '{"ok":true}'))
    (home / "server.pid").write_text(str(__import__("os").getpid()))
    calls = []

    class Done:
        returncode = 0

    def fake_run(argv, **kwargs):
        calls.append(argv)
        (home / "watchdog.pid").write_text(str(__import__("os").getpid()))
        return Done()

    monkeypatch.setattr(doctor_mod.subprocess, "run", fake_run)

    snapshot = doctor_mod.Doctor(home, port=1).run()

    assert calls and calls[0][-1] == "start"
    assert "restarted the watchdog" in snapshot["actions"]
    levels = {finding["code"]: finding["level"] for finding in snapshot["findings"]}
    assert levels["watchdog.pid"] == "ok"
    assert snapshot["level"] == "ok"


def test_a_dead_watchdog_is_left_alone_while_the_api_is_down(box, monkeypatch):
    home, _db = box
    monkeypatch.setattr(doctor_mod, "_probe", lambda port, timeout=6.0: (0, "refused"))
    calls = []
    monkeypatch.setattr(doctor_mod.subprocess, "run", lambda argv, **kw: calls.append(argv))

    doctor_mod.Doctor(home, port=1).run()

    assert calls == []
