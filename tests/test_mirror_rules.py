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
    for host in ("streamtape", "anonmp4"):
        state.db.set_host(media_id, host, status="uploaded", url="https://x/1")

    ceiling = ByseClient(state.settings).max_upload_bytes()
    assert ceiling == 1024 * 1024

    pipeline.queue_uploads(media_id)
    job = next(
        job for job in state.db.query("SELECT payload FROM jobs WHERE kind='upload' AND status='queued'")
    )
    host = json.loads(job["payload"])["host"]
    assert host == "byse"

    # The upload itself refuses and marks the slot skipped; the other mirrors
    # already hold the film, so the row is purgeable without UpVid's copy.
    state.db.set_host(media_id, "byse", status="skipped", error="too big")
    state.db.set_host(media_id, "upvid", status="failed", error="no room")
    complete, rows = pipeline.media_mirror_state(media_id)
    assert complete is True, rows


def test_jobs_for_hosts_that_are_gone_get_cancelled(state):
    state.settings.set("hoster3_gofile", "0")
    media_id = state.db.add_media(page_url="https://example.com/b", title="Dead host")
    state.db.enqueue("upload", media_id, {"host": "upvid"})
    dream = maintenance_mod.Maintenance(state.db, state.settings, state.storage)
    assert dream.cancel_jobs_for_dead_hosts() >= 1
    rows = state.db.query("SELECT status, error FROM jobs WHERE kind='upload'")
    assert all(row["status"] == "failed" for row in rows)
    assert any("not a target" in (row["error"] or "") for row in rows)
