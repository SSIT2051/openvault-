from __future__ import annotations

import pytest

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
    wired.db.set_status(media_id, "uploaded")

    first = wired.maintenance.repair()
    assert first["streamtape"] == 1
    assert wired.maintenance.repair() == {}

    second = wired.db.add_media("https://site/v/new")
    wired.db.set_host(second, "doodstream", remote_id="d2", url="https://dood.example/e/d2")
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
