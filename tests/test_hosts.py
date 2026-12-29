from __future__ import annotations

import pytest

from onionvault import hosts
from onionvault.hosts.base import HostError

from .helpers import MP4_BYTES, MockHTTP, hoster_settings


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


@pytest.fixture()
def configured(state, mock):
    state.settings.set_many(hoster_settings(mock))
    return state


def _video(tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(MP4_BYTES)
    return path


def test_doodstream_upload_list_delete(configured, mock, tmp_path):
    client = hosts.clients(configured.settings)["doodstream"]
    assert client.configured()

    result = client.upload(_video(tmp_path), title="clip")
    assert result.remote_id == "dood1"
    assert result.url == "https://dood.example/e/dood1"
    assert "dood1" in [row["remote_id"] for row in client.list_files()]
    assert client.delete("dood1") is True
    assert client.probe()["ok"] is True
    assert mock.state["files"]["doodstream"]["dood1"] > 0


def test_streamtape_upload_and_direct_link(configured, mock, tmp_path):
    client = hosts.clients(configured.settings)["streamtape"]
    result = client.upload(_video(tmp_path))
    assert result.remote_id == "st1"
    assert result.embed == "https://streamtape.example/e/st1"

    direct = client.source_url({"page_url": "https://site/v/1"}, {"remote_id": "st1"})
    assert direct == f"{mock.url}/media/restored.mp4"
    assert client.probe()["ok"] is True


def test_upvid_uploads_in_parts_and_returns_its_cdn_file(configured, mock, tmp_path):
    client = hosts.clients(configured.settings)["upvid"]
    result = client.upload(_video(tmp_path))

    assert result.remote_id == "uv1"
    assert result.page == "https://upvid.example/f/uv1"
    # The page refuses to be framed, so the playable thing is the CDN mp4.
    assert result.embed == f"{mock.url}/media/uv1.mp4"
    assert result.thumb == "https://upvid.example/t/uv1.webp"
    assert mock.state["uv_parts"], "the file was sent as parts"
    assert sum(mock.state["uv_parts"]) == len(MP4_BYTES)
    assert client.probe()["ok"] is True
    assert client.copy_alive("uv1") is True
    assert client.copy_alive("nope") is False


def test_unconfigured_hosts_refuse_to_upload(state, tmp_path):
    client = hosts.clients(state.settings)["doodstream"]
    assert client.configured() is False
    assert client.probe() == {"configured": False, "ok": False, "detail": "no api key"}
    with pytest.raises(HostError):
        client.upload(_video(tmp_path))
    # Every live hoster needs a key, so a fresh state has nowhere to upload.
    assert hosts.configured_hosts(state.settings) == []


def test_rate_limit_pauses_the_host(configured, mock, tmp_path):
    mock.route("GET", "/dood/file/list", lambda req: (429, {"error": "slow down"}, {}))
    client = hosts.clients(configured.settings)["doodstream"]
    with pytest.raises(HostError) as excinfo:
        client.list_files()
    assert excinfo.value.rate_limited is True

    hosts.note_failure(configured.settings, "doodstream", excinfo.value)
    assert hosts.is_paused(configured.settings, "doodstream") is True
    hosts.resume_host(configured.settings, "doodstream")
    assert hosts.is_paused(configured.settings, "doodstream") is False


def test_a_stalled_upload_does_not_close_the_host(configured):
    """A slow copy is a retry, not a dead hoster: it took Streamtape out for a night."""
    stalled = HostError("streamtape", "('Connection aborted.', TimeoutError('The write operation timed out'))")
    hosts.note_failure(configured.settings, "streamtape", stalled)
    assert hosts.is_down(configured.settings, "streamtape") is False


def test_a_refused_connection_closes_the_host(configured):
    dead = HostError("streamtape", "Connection refused")
    dead.__cause__ = ConnectionRefusedError("Connection refused")
    hosts.note_failure(configured.settings, "streamtape", dead)
    assert hosts.is_down(configured.settings, "streamtape") is True


def test_upload_order_starts_with_the_quietest_player(configured):
    assert hosts.upload_order(configured.settings) == ["streamtape", "byse", "upvid"]
    # Doodstream is a fallback: it is never part of the ordinary order.
    assert hosts.fallback_hosts(configured.settings) == ["doodstream"]
    # The ordinary run never lists Doodstream, but a rescue job that names it
    # still gets served.
    # All four slots are filled from the one file: HD1 Streamtape to HD4 Doodstream.
    assert hosts.upload_targets(configured.settings) == [
        "streamtape",
        "byse",
        "upvid",
        "doodstream",
    ]
    assert hosts.upload_targets(configured.settings, only=["doodstream"]) == ["doodstream"]


def test_audit_reports_db_and_remote_state(configured, mock):
    media_id = configured.db.add_media("https://site/v/1")
    configured.db.set_host(media_id, "doodstream", remote_id="dood1", url="https://dood.example/e/dood1")
    configured.db.set_status(media_id, "uploaded")

    audit = hosts.audit(configured.db, configured.settings)
    assert audit["doodstream"]["ok"] is True
    assert audit["doodstream"]["db_rows"] == 1
    assert audit["streamtape"]["missing_rows"] == 1
    assert audit["byse"]["configured"] is True


def test_queue_repairs_queues_missing_mirrors(configured, tmp_path):
    media_id = configured.db.add_media("https://site/v/1")
    configured.db.set_host(media_id, "streamtape", remote_id="st1", url="https://streamtape.example/e/st1")
    configured.db.set_status(media_id, "uploaded")

    queued = hosts.queue_repairs(configured.db, configured.settings)
    assert set(queued) == {"byse", "streamtape", "upvid"}
    # streamtape already mirrors this row, the other mirrors need a re-download
    assert queued["streamtape"] == 0
    assert queued["byse"] == 1
    assert queued["upvid"] == 1
    kinds = configured.db.job_counts()
    # Doodstream is not in the repair loop at all: its download page is a captcha.
    assert "doodstream" not in queued
    # Byse can pull the link Streamtape handed out, so only UpVid needs the
    # bytes back on this disk.
    assert kinds["download"]["queued"] == 1
    assert kinds["upload"]["queued"] == 1

    # a local file turns repairs into upload jobs
    path = tmp_path / "clip.mp4"
    path.write_bytes(MP4_BYTES)
    configured.db.update_media(media_id, local_path=str(path))
    configured.db.execute("DELETE FROM jobs")
    queued = hosts.queue_repairs(configured.db, configured.settings)
    assert queued["byse"] == 1
    assert configured.db.job_counts()["upload"]["queued"] == 2


def test_a_dood_only_row_is_not_queued_for_a_repair(configured):
    """Doodstream's download page is a captcha wall, so that job cannot succeed."""
    media_id = configured.db.add_media("https://site/v/2")
    configured.db.set_host(media_id, "doodstream", remote_id="d1", url="https://dood.example/e/d1")
    configured.db.set_status(media_id, "uploaded")

    queued = hosts.queue_repairs(configured.db, configured.settings)
    assert queued["streamtape"] == 0 and queued["byse"] == 0
    assert configured.db.job_counts()["download"]["queued"] == 0

    assert hosts.note_unfetchable(configured.db, configured.settings) == 3
    row = configured.db.hosts_for(media_id)["byse"]
    assert row["status"] == "skipped"
    assert "Doodstream" in row["error"]
    # written off once, never offered again
    assert hosts.note_unfetchable(configured.db, configured.settings) == 0


def test_a_write_off_is_taken_back_when_a_mirror_appears(configured):
    """The note said "no source outside Doodstream"; a later mirror makes it false."""
    media_id = configured.db.add_media("https://site/v/3")
    configured.db.set_host(media_id, "doodstream", remote_id="d3", url="https://dood.example/e/d3")
    configured.db.set_status(media_id, "uploaded")
    assert hosts.note_unfetchable(configured.db, configured.settings) == 3
    assert configured.db.hosts_for(media_id)["upvid"]["status"] == "skipped"
    assert hosts.release_unfetchable(configured.db) == 0

    # Streamtape now holds a copy, so the bytes can be fetched after all.
    configured.db.set_host(media_id, "streamtape", remote_id="st3", url="https://s.example/3")
    assert hosts.release_unfetchable(configured.db) == 1
    assert "upvid" not in configured.db.hosts_for(media_id)

    # The audit offers the freed hosters, and the write-off is not repeated.
    queued = hosts.queue_repairs(configured.db, configured.settings)
    assert queued["upvid"] == 1
    assert hosts.note_unfetchable(configured.db, configured.settings) == 0


def test_each_repair_pass_is_capped_per_host(configured):
    """A short pass keeps the queue honest; the next one takes the rest."""
    configured.settings.set_many({"host_repair_limit": 1})
    for index in range(3):
        media_id = configured.db.add_media(f"https://site/v/{index}")
        configured.db.set_host(media_id, "streamtape", remote_id=f"st{index}", url=f"https://s.example/{index}")
        configured.db.set_status(media_id, "uploaded")
    queued = hosts.queue_repairs(configured.db, configured.settings)
    assert queued["byse"] == 1
    assert queued["upvid"] == 1


def test_paused_host_is_skipped_by_repairs(configured):
    media_id = configured.db.add_media("https://site/v/1")
    configured.db.set_host(media_id, "doodstream", remote_id="dood1", url="https://dood.example/e/dood1")
    configured.db.set_status(media_id, "uploaded")
    hosts.pause_host(configured.settings, "streamtape", minutes=5)
    queued = hosts.queue_repairs(configured.db, configured.settings)
    assert "streamtape" not in queued


def test_a_purged_row_is_still_repairable(configured):
    media_id = configured.db.add_media("https://site/v/9")
    configured.db.set_host(media_id, "streamtape", remote_id="s1", url="https://s.example/e/s1", status="uploaded")
    configured.db.set_status(media_id, "purged")

    missing = configured.db.missing_host_media("byse", 5)
    assert [int(row["id"]) for row in missing] == [media_id]

    # without a readable source it is offered only to a caller that asks for
    # every gap, which is how the write-off pass finds it
    configured.db.set_status(media_id, "purged")
    configured.db.set_host(media_id, "streamtape", status="failed", remote_id="")
    assert configured.db.missing_host_media("byse", 5) == []
    assert [int(row["id"]) for row in configured.db.missing_host_media("byse", 5, fetchable=False)] == [media_id]


def test_address_bound_links_are_not_offered_to_a_puller(configured, monkeypatch):
    monkeypatch.setattr(
        hosts,
        "mirror_sources",
        lambda *a, **k: [
            "https://streamtape.com/get_video?id=abc&ip=FHE&token=t",
            "https://cdn.example/a.mp4",
        ],
    )
    assert hosts.pull_sources(configured.db, configured.settings, {"id": 1}) == ["https://cdn.example/a.mp4"]


def test_a_failed_mirror_is_not_requeued_by_repairs(configured):
    media_id = configured.db.add_media("https://site/v/11")
    configured.db.set_host(media_id, "doodstream", remote_id="d1", url="https://dood.example/e/d1", status="uploaded")
    configured.db.set_host(media_id, "byse", status="failed", error="no source to rebuild it")
    configured.db.set_status(media_id, "purged")

    assert configured.db.missing_host_media("byse", 5) == []
    assert hosts.queue_repairs(configured.db, configured.settings)["byse"] == 0


def _minutes_until(stamp: str) -> float:
    from datetime import datetime

    from onionvault.hosts import UTC

    return (datetime.fromisoformat(stamp) - datetime.now(UTC)).total_seconds() / 60


def test_one_rate_limit_is_a_short_pause_and_repeats_back_off(configured):
    """A single 429 used to silence a hoster for half an hour."""
    first = _minutes_until(hosts.pause_host(configured.settings, "upvid"))
    second = _minutes_until(hosts.pause_host(configured.settings, "upvid"))
    third = _minutes_until(hosts.pause_host(configured.settings, "upvid"))

    assert 4 <= first <= 6
    assert 9 <= second <= 11
    assert 19 <= third <= 21


def test_a_successful_upload_starts_the_rate_limit_ladder_again(configured):
    hosts.pause_host(configured.settings, "upvid")
    hosts.pause_host(configured.settings, "upvid")
    assert configured.settings.int("upvid_rate_hits") == 2

    hosts.note_success(configured.settings, "upvid")

    assert configured.settings.int("upvid_rate_hits") == 0
    assert 4 <= _minutes_until(hosts.pause_host(configured.settings, "upvid")) <= 6


def test_an_explicit_pause_length_is_honoured(configured):
    stamp = hosts.pause_host(configured.settings, "upvid", minutes=30)
    assert 29 <= _minutes_until(stamp) <= 31


def test_a_pause_that_has_run_out_is_not_reported(configured):
    """A stale stamp kept the dashboard saying "paused until 19:25" all evening."""
    from datetime import UTC, datetime, timedelta

    past = (datetime.now(UTC) - timedelta(minutes=10)).isoformat(timespec="seconds")
    configured.settings.set("upvid_pause_until", past)

    assert hosts.pause_until(configured.settings, "upvid") == ""
    assert hosts.is_paused(configured.settings, "upvid") is False
    assert configured.settings.str("upvid_pause_until") == ""

    ahead = (datetime.now(UTC) + timedelta(minutes=10)).isoformat(timespec="seconds")
    configured.settings.set("upvid_pause_until", ahead)
    assert hosts.pause_until(configured.settings, "upvid") == ahead
    assert hosts.is_paused(configured.settings, "upvid") is True


def test_an_expired_outage_is_not_reported(configured):
    from datetime import UTC, datetime, timedelta

    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat(timespec="seconds")
    configured.settings.set_many({"streamtape_down_until": past, "streamtape_down_hits": "3"})

    assert hosts.down_until(configured.settings, "streamtape") == ""
    assert hosts.is_down(configured.settings, "streamtape") is False
    audit = hosts.audit(configured.db, configured.settings)
    assert audit["streamtape"]["down_until"] == ""
