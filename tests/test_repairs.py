"""The repair buttons and the hourly report.

Both are operator-facing: a button that deletes a row, or a report that blocks
the maintenance loop, would be worse than no button and no report at all.
"""

from __future__ import annotations

import json

import pytest

from onionvault import hosts
from onionvault.pipeline import Pipeline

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
    state.settings.set("delete_after_upload", False)
    return state


def _pipeline(state) -> Pipeline:
    return state.pipeline


def test_every_preset_is_listed_with_its_last_run(state):
    presets = state.maintenance.presets()
    ids = [preset["id"] for preset in presets]
    assert ids == [
        "resume",
        "retry_failed",
        "refill",
        "backfill",
        "settle",
        "curate",
        "restore_rejected",
        "recheck",
    ]
    assert all(preset["last_run"] == "" for preset in presets)

    assert state.maintenance.run_preset("resume")["ok"] is True
    again = {preset["id"]: preset["last_run"] for preset in state.maintenance.presets()}
    assert again["resume"], "the button remembers when it last ran"


def test_an_unknown_preset_is_refused_without_touching_anything(state):
    before = state.db.job_counts()
    result = state.maintenance.run_preset("drop_everything")
    assert result["ok"] is False
    assert "unknown preset" in result["error"]
    assert state.db.job_counts() == before


def test_resume_clears_pauses_on_hosters_and_pipeline(state):
    hosts.pause_host(state.settings, "streamtape", minutes=30)
    state.settings.set("pipeline_paused", "1")

    result = state.maintenance.run_preset("resume")
    assert result["unpaused_hosts"] == 1
    assert result["pipeline_resumed"] is True
    assert hosts.is_paused(state.settings, "streamtape") is False
    assert state.settings.bool("pipeline_paused") is False


def test_retry_failed_is_capped_and_keeps_done_jobs_alone(wired):
    for index in range(5):
        media_id = wired.db.add_media(f"https://site/v/{index}")
        job_id = wired.db.enqueue("upload", media_id, {"host": "upvid"})
        assert job_id is not None
        wired.db.job_fail(job_id, "boom", retry=False)
    done_id = wired.db.enqueue("download", 999, {})
    wired.db.job_done(done_id)

    result = wired.maintenance.run_preset("retry_failed")
    assert result["requeued"] == 5
    assert wired.db.job_counts()["upload"]["queued"] == 5
    assert wired.db.job_counts()["download"]["done"] == 1

    # A second press has nothing left to requeue.
    assert wired.maintenance.run_preset("retry_failed")["requeued"] == 0


def test_a_doodstream_rescue_job_is_not_cancelled_as_a_dead_hoster(wired):
    media_id = wired.db.add_media("https://site/v/9")
    job_id = wired.db.enqueue("upload", media_id, {"host": "doodstream"})
    assert job_id is not None

    assert wired.maintenance.cancel_jobs_for_dead_hosts() == 0
    assert wired.db.job(job_id)["status"] == "queued"


def test_a_paused_hoster_keeps_its_job_waiting(wired):
    """A rate-limit backoff must not throw away work that is still wanted."""
    media_id = wired.db.add_media("https://site/v/11")
    job_id = wired.db.enqueue("upload", media_id, {"host": "upvid"})
    assert job_id is not None
    hosts.pause_host(wired.settings, "upvid", minutes=30)

    assert wired.maintenance.cancel_jobs_for_dead_hosts() == 0
    assert wired.db.job(job_id)["status"] == "queued"


def test_a_retired_hosters_job_is_cancelled(wired):
    media_id = wired.db.add_media("https://site/v/10")
    job_id = wired.db.enqueue("upload", media_id, {"host": "anonmp4"})
    assert job_id is not None

    assert wired.maintenance.cancel_jobs_for_dead_hosts() == 1
    assert wired.db.job(job_id)["status"] == "failed"


def test_refill_queues_uploads_for_a_downloaded_row(wired, mock):
    wired.db.add_site(mock.site_root, adapter="generic", depth=-1, max_pages=10)  # type: ignore[attr-defined]
    wired.pipeline.crawl_once()
    wired.maintenance.refill_downloads()
    job = wired.db.claim_job("download", "sandbox", local_only=True)
    wired.pipeline.run_download_job(job)

    wired.db.execute("DELETE FROM jobs WHERE kind = 'upload'")
    result = wired.maintenance.run_preset("refill")
    assert result["uploads"] == 4
    assert wired.db.job_counts()["upload"]["queued"] == 4


def test_settle_purges_a_row_whose_mirrors_are_complete(wired):
    wired.settings.set("delete_after_upload", True)
    media_id = wired.db.add_media("https://site/v/1")
    path = wired.home / "media" / "clip.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MP4_BYTES)
    wired.db.update_media(media_id, local_path=str(path), filename="clip.mp4", status="downloaded")
    for host in ("streamtape", "byse", "upvid", "doodstream"):
        wired.db.set_host(media_id, host, remote_id=f"{host}1", url=f"https://{host}.example/1", status="uploaded")

    result = wired.maintenance.run_preset("settle")
    assert result["settled"]["settled"] == 1
    assert not path.exists(), "the file went once every mirror held it"
    assert wired.db.media(media_id)["status"] == "uploaded"


def test_the_hourly_report_is_written_once_and_reads_numbers(state):
    first = state.maintenance.hourly_report()
    assert first["ok"] is True and first["source"] == "numbers"
    # The second call inside the hour is skipped: the loop runs every minute.
    assert state.maintenance.hourly_report() == {"skipped": "recent"}

    report = json.loads(state.settings.str("ai_report"))
    assert "A)" in report["summary"] and "B)" in report["summary"] and "C)" in report["summary"]
    assert report["actions"], "a report without a suggested action is not actionable"
    assert set(report["actions"]) <= {preset["id"] for preset in state.maintenance.presets()}
    assert report["snapshot"]["hosters"], "the report is grounded in the hoster states"


def test_the_report_counts_failures_of_the_last_hour_not_a_month(state, wired):
    media_id = wired.db.add_media("https://site/v/old")
    old_job = wired.db.enqueue("download", media_id, {})
    wired.db.job_fail(old_job, "ancient failure", retry=False)
    wired.db.execute("UPDATE jobs SET updated_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (old_job,))
    fresh_job = wired.db.enqueue("download", media_id + 1, {})
    wired.db.job_fail(fresh_job, "current failure", retry=False)

    snapshot = wired.maintenance.snapshot()
    assert snapshot["failed_last_hour"] == {"download": 1}
    wired.maintenance.hourly_report(force=True)
    summary = json.loads(wired.settings.str("ai_report"))["summary"]
    assert "1 failed in the last hour" in summary


def test_the_report_names_a_paused_hoster_and_suggests_resume(state):
    hosts.pause_host(state.settings, "upvid", minutes=60)
    state.maintenance.hourly_report(force=True)
    report = json.loads(state.settings.str("ai_report"))
    assert "upvid" in report["summary"]
    assert report["actions"][0] == "resume"


def test_a_broken_report_call_never_breaks_the_loop(state, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("model is down")

    monkeypatch.setattr(state.pipeline.advisor, "summary", explode)
    result = state.maintenance.hourly_report(force=True)
    assert result["ok"] is True and result["source"] == "numbers"
    assert json.loads(state.settings.str("ai_report"))["summary"]


def test_a_purge_never_takes_the_file_an_upload_is_waiting_for(wired):
    """The #114 loop: the file was purged, so UpVid asked for a re-download."""
    media_id = wired.db.add_media("https://site/v/114")
    path = wired.storage.media_dir / "114.mp4"
    path.write_bytes(b"x" * 2048)
    wired.db.update_media(media_id, local_path=str(path), status="uploaded", size=2048)
    job_id = wired.db.enqueue("upload", media_id, {"host": "upvid"})
    assert job_id is not None
    assert wired.db.uploading_media_ids() == {media_id}

    files, freed = wired.storage.purge_uploaded(limit=50)
    assert (files, freed) == (0, 0)
    assert path.exists(), "the upload still needs this file"

    wired.db.job_done(job_id)
    files, _ = wired.storage.purge_uploaded(limit=50)
    assert files == 1
    assert not path.exists()


def test_eviction_leaves_the_file_an_upload_is_waiting_for_alone(wired):
    busy_id = wired.db.add_media("https://site/v/115")
    busy = wired.storage.media_dir / "115.mp4"
    busy.write_bytes(b"x" * 4096)
    wired.db.update_media(busy_id, local_path=str(busy), status="uploaded", size=4096)
    wired.db.enqueue("upload", busy_id, {"host": "byse"})
    idle_id = wired.db.add_media("https://site/v/116")
    idle = wired.storage.media_dir / "116.mp4"
    idle.write_bytes(b"x" * 4096)
    wired.db.update_media(idle_id, local_path=str(idle), status="uploaded", size=4096)

    wired.storage.evict_to_fit(4096)
    assert busy.exists()
    assert not idle.exists()


def test_a_future_upload_claim_still_protects_the_file(wired):
    media_id = wired.db.add_media("https://site/v/117")
    path = wired.storage.media_dir / "117.mp4"
    path.write_bytes(b"x" * 1024)
    wired.db.update_media(media_id, local_path=str(path), status="uploaded", size=1024)
    job_id = wired.db.enqueue("upload", media_id, {"host": "streamtape"})
    wired.db.job_defer(job_id, "waiting its turn", backoff_seconds=60)

    assert media_id in wired.db.uploading_media_ids(), "it runs within the window"
    wired.db.job_defer(job_id, "hours away", backoff_seconds=3600)
    assert media_id not in wired.db.uploading_media_ids()


def test_a_dead_source_is_not_downloaded_again_and_again(wired):
    """#212: every repair was re-queued because the old failure had been pruned."""
    media_id = wired.db.add_media("https://site/v/212")
    wired.db.set_status(media_id, "uploaded", "")
    wired.db.set_host(media_id, "streamtape", remote_id="s", url="https://streamtape.com/e/s")

    assert wired.pipeline._rebuild_settled(media_id, "byse") is False
    wired.pipeline._repair_gave_up(media_id, {"host": "byse"}, {"status": "uploaded"}, "404")
    assert wired.db.media(media_id)["repairs"] == 1
    assert wired.db.hosts_for(media_id)["byse"]["status"] == "failed"
    assert wired.pipeline._rebuild_settled(media_id, "byse") is False

    wired.pipeline._repair_gave_up(media_id, {"host": "byse"}, {"status": "uploaded"}, "404")
    assert wired.pipeline._rebuild_settled(media_id, "byse") is True, "the budget is spent"


def test_a_real_download_resets_the_repair_budget(wired):
    media_id = wired.db.add_media("https://site/v/213")
    wired.db.note_repair(media_id)
    wired.db.note_repair(media_id)
    assert wired.db.media(media_id)["repairs"] == 2

    wired.db.clear_repairs(media_id)
    assert wired.db.media(media_id)["repairs"] == 0


def test_a_player_that_returns_html_gets_one_more_go(wired):
    """`Expecting value: line 1` is a transient player answer, not a dead row."""
    media_id = wired.db.add_media("https://cosplaytele.com/little-strawberry-2/")
    wired.db.set_status(media_id, "failed", "master: Expecting value: line 1 column 1 (char 0)")

    verdict = {"action": "site_broken", "reason": "Expecting value", "source": "rule"}
    wired.pipeline._apply_verdict(media_id, verdict)
    row = wired.db.media(media_id)
    assert row["status"] == "pending", "the row is offered to the queue again"
    assert row["repairs"] == 1

    wired.pipeline._apply_verdict(media_id, verdict)
    wired.pipeline._apply_verdict(media_id, verdict)
    row = wired.db.media(media_id)
    assert row["repairs"] == 2
    assert row["status"] == "failed", "the budget is spent, so it stays failed"


def test_a_row_parked_in_uploading_with_no_job_is_purged(wired):
    """A mirror that went quiet left the file on disk for ever."""
    media_id = wired.db.add_media("https://site/v/116")
    path = wired.storage.media_dir / "116.mp4"
    path.write_bytes(b"x" * 1024)
    wired.db.update_media(media_id, local_path=str(path), status="uploading", size=1024)
    assert wired.db.uploading_media_ids() == set()

    files, freed = wired.storage.purge_uploaded(limit=50)
    assert (files, freed) == (1, 1024)
    assert not path.exists()


def test_a_failed_note_does_not_erase_a_live_mirror(wired):
    """`local file missing` on a row whose copy is already up must keep the code."""
    media_id = wired.db.add_media("https://site/v/12")
    wired.db.set_host(media_id, "streamtape", remote_id="st9", url="https://st/e/st9", status="uploaded")

    wired.db.note_host(media_id, "streamtape", status="failed", error="local file missing")

    row = wired.db.hosts_for(media_id)["streamtape"]
    assert row["status"] == "failed"
    assert row["remote_id"] == "st9" and row["url"] == "https://st/e/st9"
