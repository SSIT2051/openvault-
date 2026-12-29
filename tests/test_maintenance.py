from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from onionvault import hosts
from onionvault.maintenance import Maintenance

from .helpers import MP4_BYTES, MockHTTP, hoster_settings, install_site


@pytest.fixture()
def mock():
    server = MockHTTP()
    server.site_root = install_site(server)  # type: ignore[attr-defined]
    yield server
    server.close()


@pytest.fixture()
def wired(state, mock):
    state.settings.set_many(hoster_settings(mock))
    state.settings.set("crawl_delay_seconds", 0)
    return state


def _seed(state, count: int) -> list[int]:
    ids = []
    for index in range(count):
        ids.append(state.db.add_media(f"https://site/v/{index}", title=f"Video {index}"))
    return ids


def test_refill_respects_queue_limit(wired):
    _seed(wired, 8)
    wired.settings.set("max_download_queue", 3)
    assert wired.maintenance.refill_downloads() == 3
    assert wired.db.job_counts()["download"]["queued"] == 3
    # a second pass adds nothing while the queue is full
    assert wired.maintenance.refill_downloads() == 0


def test_tick_requeues_stale_jobs(wired):
    media_id = _seed(wired, 1)[0]
    wired.db.enqueue("download", media_id)
    wired.db.claim_job("download", "remote-vps")
    wired.db.execute("UPDATE jobs SET heartbeat_at = '2000-01-01T00:00:00+00:00'")

    result = wired.maintenance.tick()
    assert result["stale_jobs"] == 1
    assert wired.db.job_counts()["download"]["queued"] == 1


def test_purge_uploads_deletes_mirrored_files(wired, mock):
    media_id = _seed(wired, 1)[0]
    path = wired.storage.path_for(wired.db.media(media_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MP4_BYTES)
    wired.db.update_media(media_id, local_path=str(path), size=len(MP4_BYTES), status="uploaded")

    result = wired.maintenance.purge_uploads()
    assert result["files"] == 1
    assert not path.exists()
    assert wired.db.media(media_id)["local_path"] == ""


def test_purge_disabled_keeps_files(wired):
    media_id = _seed(wired, 1)[0]
    wired.settings.set("delete_after_upload", False)
    path = wired.storage.path_for(wired.db.media(media_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MP4_BYTES)
    wired.db.update_media(media_id, local_path=str(path), status="uploaded")

    assert wired.maintenance.purge_uploads() == {"files": 0, "bytes": 0}
    assert path.exists()


def test_storage_pressure_evicts_uploaded_files(wired):
    ids = _seed(wired, 3)
    relevant = []
    for media_id in ids:
        path = wired.storage.path_for(wired.db.media(media_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"a" * 1024)
        wired.db.update_media(media_id, local_path=str(path), size=1024, status="uploaded")
        relevant.append(path)

    wired.settings.set("storage_budget_gb", 0.000001)
    report = wired.maintenance.storage_pressure()
    assert report["freed"] > 0
    assert wired.storage.used_bytes() <= wired.settings.budget_bytes()
    assert report["ok"] is True
    assert sum(1 for path in relevant if not path.exists()) >= 2


def test_repair_is_throttled(wired):
    media_id = _seed(wired, 1)[0]
    wired.db.set_host(media_id, "doodstream", remote_id="d1", url="https://dood.example/e/d1")
    wired.db.set_host(media_id, "byse", remote_id="b1", url="https://byse.example/e/b1")
    wired.db.set_status(media_id, "uploaded")

    first = wired.maintenance.repair()
    assert first["streamtape"] == 1
    assert wired.maintenance.repair() == {}

    second = wired.db.add_media("https://site/v/new")
    wired.db.set_host(second, "doodstream", remote_id="d2", url="https://dood.example/e/d2")
    wired.db.set_host(second, "byse", remote_id="b2", url="https://byse.example/e/b2")
    wired.db.set_status(second, "uploaded")
    assert wired.maintenance.repair(force=True)["streamtape"] == 1


def test_sync_uses_cloud_mirror(wired):
    class StubCloud:
        def __init__(self):
            self.calls = 0

        def configured(self):
            return True

        def sync(self, db):
            self.calls += 1
            return {"pushed": 1, "backends": ["stub"]}

    cloud = StubCloud()
    wired.cloud = cloud
    maintenance = Maintenance(
        wired.db, wired.settings, wired.storage, pipeline=wired.pipeline, cloud=cloud
    )
    assert maintenance.sync()["pushed"] == 1
    assert maintenance.sync() == {}
    assert maintenance.sync(force=True)["pushed"] == 1
    assert cloud.calls == 2


def test_tick_runs_full_pass(wired):
    _seed(wired, 2)
    wired.settings.set("max_download_queue", 5)
    report = wired.maintenance.tick()
    for key in ("stale_jobs", "queued_downloads", "purged", "trimmed", "storage", "repair"):
        assert key in report
    assert wired.db.job_counts()["download"]["queued"] == 2


def test_a_restart_does_not_strand_a_downloading_row(state):
    """The worker that owned the row is gone, so nothing would move it again."""
    stuck = state.db.add_media("https://site.example/v/1", title="stuck")
    state.db.set_status(stuck, "downloading")
    working = state.db.add_media("https://site.example/v/2", title="working")
    state.db.set_status(working, "downloading")
    state.db.enqueue("download", working, {"host": "byse", "reason": "repair"})

    assert state.db.orphaned_downloads(10) == [state.db.media(stuck)][:1]
    state.maintenance.rescue_stale_downloads()

    assert state.db.media(stuck)["status"] == "pending"
    assert state.db.media(working)["status"] == "downloading"


def _stuck_upload(state, *, attempts: int, minutes_ago: int = 120) -> tuple[int, Path]:
    """A media row holding a local file that an upload stopped working on."""
    from datetime import datetime, timedelta

    media_id = state.db.add_media("https://site/v/stuck", title="Stuck upload")
    path = Path(state.storage.path_for({"id": media_id, "title": "stuck"}))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 1024)
    state.db.update_media(media_id, status="uploading", local_path=str(path), size=1024)
    state.db.enqueue("upload", media_id, {"host": "doodstream"})
    with state.db.conn() as conn:
        conn.execute(
            "UPDATE jobs SET attempts = ? WHERE kind = 'upload' AND media_id = ?",
            (attempts, media_id),
        )
    stamp = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")
    with state.db.conn() as conn:
        conn.execute("UPDATE media SET updated_at = ? WHERE id = ?", (stamp, media_id))
    return media_id, path


def test_a_stalled_upload_is_requeued_before_it_is_given_up_on(wired):
    media_id, path = _stuck_upload(wired, attempts=1)

    report = wired.maintenance.reclaim_stale_uploads()

    assert report == {"requeued": 1, "failed": 0}
    assert wired.db.media(media_id)["status"] == "downloaded"
    assert path.exists()


def test_a_hopeless_upload_is_failed_and_its_bytes_are_reclaimed(wired):
    media_id, path = _stuck_upload(wired, attempts=3)

    report = wired.maintenance.reclaim_stale_uploads()

    assert report == {"requeued": 0, "failed": 1}
    media = wired.db.media(media_id)
    assert media["status"] == "failed"
    assert "stalled after 3 attempts" in media["error"]

    wired.maintenance.purge_uploads()
    assert not path.exists()
    assert wired.db.media(media_id)["local_path"] == ""


def test_an_upload_that_is_still_moving_is_left_alone(wired):
    media_id, _path = _stuck_upload(wired, attempts=5, minutes_ago=1)

    assert wired.maintenance.reclaim_stale_uploads() == {"requeued": 0, "failed": 0}
    assert wired.db.media(media_id)["status"] == "uploading"


def test_a_deferred_download_does_not_hold_the_whole_queue(wired):
    from datetime import datetime, timedelta

    _seed(wired, 10)
    wired.settings.set("max_download_queue", 2)
    assert wired.maintenance.refill_downloads() == 2

    def defer_everything() -> None:
        # What a storage or hoster deferral looks like: queued, not runnable yet.
        later = (datetime.now(UTC) + timedelta(hours=2)).isoformat(timespec="seconds")
        with wired.db.conn() as conn:
            conn.execute("UPDATE jobs SET run_after = ? WHERE kind = 'download'", (later,))

    # Every waiting job frees its slot, so fresh work keeps arriving...
    for _ in range(3):
        defer_everything()
        assert wired.maintenance.refill_downloads() == 2
    # ...up to the larger allowance for waiting work.
    defer_everything()
    assert wired.maintenance.refill_downloads() == 0
    assert wired.db.job_counts()["download"]["queued"] == 8


def test_same_file_under_two_rows_folds_and_deletes_the_extra_copies(wired, mock):
    keep = wired.db.add_media("https://site/v/10", title="Same Clip")
    drop = wired.db.add_media("https://mirror/v/99", title="Same Clip")
    wired.db.execute("UPDATE media SET size = 4096, status = 'purged' WHERE id IN (?, ?)", (keep, drop))
    for media_id in (keep, drop):
        wired.db.execute(
            "INSERT INTO media_hosts (media_id, host, remote_id, url, status, updated_at) "
            "VALUES (?, 'streamtape', ?, ?, 'uploaded', '2026-01-01T00:00:00+00:00')",
            (media_id, f"st{media_id}", "https://streamtape.example/e/x"),
        )

    folded = wired.maintenance.dedupe_library()

    assert folded == 1
    assert wired.db.media(drop)["status"] == "duplicate"
    assert wired.db.hosts_for(drop) == {}
    assert "st" in (wired.db.hosts_for(keep)["streamtape"]["remote_id"])
    # the hoster was asked to remove the copy that belonged only to the folded row
    deletes = [entry for entry in mock.log if entry["path"].endswith("/st/file/delete")]
    assert deletes


def test_a_copy_the_hoster_lost_is_marked_lost_when_nothing_can_rebuild_it(wired):
    media_id = wired.db.add_media("https://site/v/11", title="Gone Clip")
    # no page left to re-download and no other mirror: nothing can rebuild it
    wired.db.execute("UPDATE media SET size = 4096, page_url = '' WHERE id = ?", (media_id,))
    _host_row(wired, media_id, "byse", "bysegone")
    wired.settings.set("mirror_audit_per_pass", 4)

    broken = _with_dead_byse(wired)

    assert broken == 1
    row = wired.db.hosts_for(media_id)["byse"]
    assert row["status"] == "lost"
    assert row["remote_id"] == ""
    # nothing can rebuild it, so no upload job is queued to fail three times
    assert not wired.db.query("SELECT * FROM jobs WHERE kind = 'upload' AND media_id = ?", (media_id,))


def test_a_lost_copy_with_another_mirror_is_dropped_and_queued(wired):
    media_id = wired.db.add_media("https://site/v/12", title="Still Alive Clip")
    wired.db.execute("UPDATE media SET size = 4096 WHERE id = ?", (media_id,))
    _host_row(wired, media_id, "streamtape", "st-alive")
    _host_row(wired, media_id, "byse", "bysegone")
    wired.settings.set("mirror_audit_per_pass", 4)

    broken = _with_dead_byse(wired)

    assert broken == 1
    assert "byse" not in wired.db.hosts_for(media_id)
    queued = wired.db.query("SELECT * FROM jobs WHERE kind = 'upload' AND media_id = ?", (media_id,))
    assert queued, "a rebuildable mirror is queued again"


def test_the_audit_walks_every_mirror_of_a_row(wired):
    """A budget cut between the two mirrors must not skip the second one."""
    media_id = wired.db.add_media("https://site/v/13", title="Two Mirrors")
    wired.db.execute("UPDATE media SET size = 4096 WHERE id = ?", (media_id,))
    _host_row(wired, media_id, "streamtape", "st-13")
    _host_row(wired, media_id, "byse", "byse-13")
    wired.settings.set_many({"mirror_audit_per_pass": 1, "mirror_audit_cursor": 0, "mirror_audit_cursor_host": ""})

    probed = []
    real_clients = hosts.clients

    def stub(settings):
        clients = real_clients(settings)
        for host in ("streamtape", "byse"):
            clients[host].copy_alive = lambda remote_id, host=host: probed.append((host, remote_id)) or True
        return clients

    hosts.clients = stub
    try:
        wired.maintenance.audit_mirrors()
        wired.maintenance.audit_mirrors()
    finally:
        hosts.clients = real_clients

    assert [host for host, _ in probed] == ["byse", "streamtape"]


def test_folding_keeps_the_mirror_only_the_duplicate_has(wired):
    keep = wired.db.add_media("https://site/v/14", title="One Copy Each")
    drop = wired.db.add_media("https://mirror/v/14", title="One Copy Each")
    wired.db.execute("UPDATE media SET size = 4096, status = 'purged' WHERE id IN (?, ?)", (keep, drop))
    _host_row(wired, keep, "doodstream", "d-keep")
    _host_row(wired, drop, "streamtape", "st-drop")

    assert wired.maintenance.dedupe_library() == 1

    kept = wired.db.hosts_for(keep)
    assert set(kept) == {"doodstream", "streamtape"}
    assert kept["streamtape"]["remote_id"] == "st-drop"
    assert wired.db.hosts_for(drop) == {}


def test_folding_keeps_the_row_when_the_hoster_refuses_the_delete(wired):
    keep = wired.db.add_media("https://site/v/15", title="Stubborn Copy")
    drop = wired.db.add_media("https://mirror/v/15", title="Stubborn Copy")
    wired.db.execute("UPDATE media SET size = 4096, status = 'purged' WHERE id IN (?, ?)", (keep, drop))
    _host_row(wired, keep, "streamtape", "st-keep")
    _host_row(wired, drop, "streamtape", "st-stubborn")

    real_clients = hosts.clients

    def stub(settings):
        clients = real_clients(settings)
        clients["streamtape"].delete = lambda remote_id: False
        return clients

    hosts.clients = stub
    try:
        assert wired.maintenance.dedupe_library() == 1
    finally:
        hosts.clients = real_clients

    # the copy is still on the hoster, so the row stays and a later pass retries
    assert wired.db.hosts_for(drop)["streamtape"]["remote_id"] == "st-stubborn"
    assert "streamtape" in (wired.db.media(drop)["error"] or "")


def _host_row(state, media_id: int, host: str, remote_id: str) -> None:
    state.db.execute(
        "INSERT INTO media_hosts (media_id, host, remote_id, url, status, updated_at) "
        "VALUES (?, ?, ?, ?, 'uploaded', '2026-01-01T00:00:00+00:00')",
        (media_id, host, remote_id, f"https://{host}.example/e/{remote_id}"),
    )


def _with_dead_byse(state) -> int:
    real_clients = hosts.clients

    def stub(settings):
        clients = real_clients(settings)
        clients["byse"].copy_alive = lambda remote_id: False
        return clients

    hosts.clients = stub
    try:
        return state.maintenance.audit_mirrors()
    finally:
        hosts.clients = real_clients


def test_a_quiet_node_is_reported_once_an_hour(wired):
    wired.db.touch_node("vps-eeee", "worker")
    wired.db.execute(
        "UPDATE nodes SET last_seen = ? WHERE name = ?",
        ((datetime.now(UTC) - timedelta(minutes=40)).isoformat(timespec="seconds"), "vps-eeee"),
    )
    assert wired.maintenance.node_silence() == ["vps-eeee"]
    assert wired.maintenance.node_silence() == []
    said = [e for e in wired.db.query("SELECT message FROM events WHERE message LIKE '%checked in%'")]
    assert len(said) == 1
    assert "40 minutes" in said[0]["message"]


def test_a_node_that_checked_in_just_now_is_not_reported(wired):
    wired.db.touch_node("vps-eeee", "worker")
    assert wired.maintenance.node_silence() == []


def test_the_silence_alarm_can_be_turned_off(wired):
    wired.db.touch_node("vps-eeee", "worker")
    wired.db.execute(
        "UPDATE nodes SET last_seen = ? WHERE name = ?",
        ((datetime.now(UTC) - timedelta(hours=5)).isoformat(timespec="seconds"), "vps-eeee"),
    )
    wired.settings.set("node_silent_minutes", "0")
    assert wired.maintenance.node_silence() == []


def test_a_failing_step_does_not_take_the_pass_with_it(wired, monkeypatch):
    """One broken step used to end the pass, so purge, repair, backup and sync
    never ran again while a hoster kept answering badly."""
    ran: list[str] = []

    def boom():
        raise RuntimeError("hoster answered nothing")

    real_sync = wired.maintenance.sync
    real_purge = wired.maintenance.purge_uploads

    def spy_sync(**kwargs):
        ran.append("sync")
        return real_sync(**kwargs)

    def spy_purge():
        ran.append("purge")
        return real_purge()

    monkeypatch.setattr(wired.maintenance, "audit_mirrors", boom)
    monkeypatch.setattr(wired.maintenance, "sync", spy_sync)
    monkeypatch.setattr(wired.maintenance, "purge_uploads", spy_purge)

    report = wired.maintenance.tick()

    assert "mirrors_checked" in report["failed"]
    assert "hoster answered nothing" in report["failed"]["mirrors_checked"]
    assert report["mirrors_checked"] is None
    assert ran == ["purge", "sync"], "the steps after the broken one still ran"
    assert "report" in report, "the last step ran too"


def test_every_step_is_named_and_ordered(wired):
    names = [name for name, _step in wired.maintenance.steps()]
    assert names[:3] == ["stale_jobs", "expired_jobs", "pruned_nodes"]
    assert names[-1] == "report"
    assert len(names) == len(set(names))
    assert "reaped_holds" in names


def test_the_pass_reaps_disk_holds_of_dead_jobs(wired):
    wired.storage.try_reserve(64 * 1024 * 1024, key="download-999999")
    assert wired.storage.reserved_bytes() > 0
    wired.maintenance.reap_holds()
    assert wired.storage.reserved_bytes() == 0
