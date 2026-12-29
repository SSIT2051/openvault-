"""Mirror bookkeeping: the disk is only freed once every target has the file."""

from __future__ import annotations

import json

import pytest

from onionvault import maintenance as maintenance_mod
from onionvault.hosts.byse import ByseClient
from onionvault.pipeline import Pipeline

from .helpers import MockHTTP, hoster_settings


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


def _pipeline(state):
    return Pipeline(state.db, state.settings, state.storage, state.home / "pipeline-media")


def test_oversized_file_skips_the_small_host_but_still_purges(state, mock):
    state.settings.set_many(hoster_settings(mock))
    state.settings.set("byse_max_mb", "1")
    media_id = state.db.add_media(page_url="https://example.com/a", title="Big")
    path = state.home / "big.mp4"
    path.write_bytes(b"0" * (2 * 1024 * 1024))
    state.db.update_media(media_id, local_path=str(path), status="downloading")

    pipeline = _pipeline(state)
    for host in ("streamtape", "upvid"):
        state.db.set_host(media_id, host, status="uploaded", url="https://x/1")

    ceiling = ByseClient(state.settings).max_upload_bytes()
    assert ceiling == 1024 * 1024

    pipeline.queue_uploads(media_id)
    job = next(
        job for job in state.db.query("SELECT payload FROM jobs WHERE kind='upload' AND status='queued'")
    )
    host = json.loads(job["payload"])["host"]
    assert host == "byse"

    # The fourth slot still has a job in flight, so the file has one more
    # hoster waiting for it and must stay.
    complete, rows = pipeline.media_mirror_state(media_id)
    assert complete is False, "a queued slot still needs this file"

    # The upload itself refuses and marks the slot skipped; the other three
    # slots hold the film, so the row can be purged without Byse's copy.
    state.db.set_host(media_id, "byse", status="skipped", error="too big")
    state.db.set_host(media_id, "doodstream", status="uploaded", url="https://dood/1")
    complete, rows = pipeline.media_mirror_state(media_id)
    assert complete is True, rows


def test_a_fallback_copy_counts_towards_the_floor(state, mock):
    """Streamtape plus Doodstream is two copies, and the file may go."""
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media(page_url="https://example.com/c", title="Fallback copy")
    path = state.home / "c.mp4"
    path.write_bytes(b"0" * 4096)
    state.db.update_media(media_id, local_path=str(path), status="uploading")
    state.db.set_host(media_id, "streamtape", status="uploaded", url="https://st/x")
    state.db.set_host(media_id, "doodstream", status="uploaded", url="https://dood/x")
    state.db.set_host(media_id, "byse", status="failed", error="put refused")
    state.db.set_host(media_id, "upvid", status="failed", error="no room")
    state.db.set_host(media_id, "upvid", status="failed", error="api down")

    pipeline = _pipeline(state)
    complete, rows = pipeline.media_mirror_state(media_id)
    assert complete is True, rows


def test_a_dead_slot_does_not_hold_the_file_back(state, mock):
    """A hoster that deleted the file is an answer, not a wait."""
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media(page_url="https://example.com/d", title="Dead slot")
    state.db.set_host(media_id, "streamtape", status="uploaded", url="https://st/y")
    state.db.set_host(media_id, "doodstream", status="uploaded", url="https://dood/y")
    state.db.set_host(media_id, "byse", status="skipped", error="too big")
    state.db.set_host(media_id, "upvid", status="dead")
    state.db.set_host(media_id, "upvid", status="failed", error="api down")

    pipeline = _pipeline(state)
    complete, rows = pipeline.media_mirror_state(media_id)
    assert complete is True, rows


def test_a_slot_still_to_be_tried_keeps_the_file(state, mock):
    """UpVid never answered, so its job may still deliver a copy."""
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media(page_url="https://example.com/e", title="Still waiting")
    state.db.set_host(media_id, "streamtape", status="uploaded", url="https://st/z")
    state.db.set_host(media_id, "doodstream", status="uploaded", url="https://dood/z")

    pipeline = _pipeline(state)
    complete, rows = pipeline.media_mirror_state(media_id)
    assert complete is False, rows


def test_a_row_that_lost_its_file_still_settles(state, mock):
    """No path left, but the copies are out there: the row is not half finished."""
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media(page_url="https://example.com/f", title="Path lost")
    state.db.set_host(media_id, "streamtape", status="uploaded", url="https://st/f")
    state.db.set_host(media_id, "doodstream", status="uploaded", url="https://dood/f")
    state.db.set_host(media_id, "byse", status="failed", error="put refused")
    state.db.set_host(media_id, "upvid", status="failed", error="no room")
    state.db.set_host(media_id, "upvid", status="failed", error="api down")
    state.db.set_status(media_id, "downloaded")

    pipeline = _pipeline(state)
    pipeline.settle_local_files()
    assert state.db.media(media_id)["status"] == "uploaded"


def test_jobs_for_hosts_that_are_gone_get_cancelled(state):
    state.settings.set("hoster3_gofile", "0")
    media_id = state.db.add_media(page_url="https://example.com/b", title="Dead host")
    state.db.enqueue("upload", media_id, {"host": "upvid"})
    dream = maintenance_mod.Maintenance(state.db, state.settings, state.storage)
    assert dream.cancel_jobs_for_dead_hosts() >= 1
    rows = state.db.query("SELECT status, error FROM jobs WHERE kind='upload'")
    assert all(row["status"] == "failed" for row in rows)
    assert any("not a target" in (row["error"] or "") for row in rows)
