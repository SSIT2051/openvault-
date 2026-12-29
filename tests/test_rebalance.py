"""Rebalancing: a copy is moved between hosters, not downloaded again.

The point of the pass is that the thin hosters fill up from the ones that
already hold the file, so every test here drives real sockets: the Doodstream
remote pull, the Byse pull, the relay through this box, and the refetch that is
the only route left for a row that exists nowhere but Doodstream.
"""

from __future__ import annotations

import pytest

from onionvault import hosts, rebalance
from onionvault.hosts.base import HostClient, UploadResult

from .helpers import MP4_BYTES, MockHTTP, hoster_settings


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


@pytest.fixture()
def wired(state, mock):
    state.settings.set_many(hoster_settings(mock))
    state.settings.set_many(
        {
            "rebalance_enabled": True,
            "rebalance_per_tick": 4,
            "rebalance_min_copies": 3,
            "rebalance_relay_mb": 64.0,
            "rebalance_relay_max_mb": 32.0,
            "rebalance_refetch": True,
            "rebalance_refetch_per_tick": 2,
            # The mock serves a few kilobytes; the floor has its own tests.
            "min_upload_mb": 0,
            "delete_after_upload": False,
        }
    )
    return state


def _row(db, *, status="uploaded", size=4096, page="https://site/v/1", title="clip"):
    media_id = db.add_media(page, title=title, source="site", status=status)
    db.update_media(media_id, size=size, status=status)
    return media_id


def _dood_only(db, media_id):
    db.set_host(
        media_id,
        "doodstream",
        remote_id="dood1",
        url="https://dood.example/e/dood1",
        embed="https://dood.example/e/dood1",
        status="uploaded",
    )


def _streamtape_copy(db, media_id):
    db.set_host(
        media_id,
        "streamtape",
        remote_id="st1",
        url="https://streamtape.example/e/st1",
        embed="https://streamtape.example/e/st1",
        status="uploaded",
    )


def test_dood_remote_upload_pulls_the_link_and_confirms_by_listing(wired, mock):
    client = hosts.clients(wired.settings)["doodstream"]
    result = client.upload_remote(["https://streamtape.example/get_video?id=1"])
    assert result.remote_id.startswith("doodr")
    assert mock.state["remote_pulls"] == ["https://streamtape.example/get_video?id=1"]
    # The embed page is behind Turnstile, so the listing is what says it landed.
    assert client.copy_alive(result.remote_id) is True
    assert client.copy_alive("nope") is False


def test_dood_is_never_a_source(wired):
    client = hosts.clients(wired.settings)["doodstream"]
    assert client.source_url({"id": 1}, {"remote_id": "dood1"}) is None


def test_a_streamtape_copy_fills_byse_and_dood_without_any_bytes(wired, mock):
    media_id = _row(wired.db)
    _streamtape_copy(wired.db, media_id)
    # UpVid is the only target that would need the bytes relayed here.
    hosts.pause_host(wired.settings, "upvid", minutes=30)

    outcome = rebalance.tick(wired.db, wired.settings, wired.storage)

    assert outcome["filled"].get("doodstream") == 1
    assert outcome["filled"].get("byse") == 1
    # Both pulls are server-side: nothing was downloaded to this box.
    assert outcome["bytes"] == 0
    byse = wired.db.hosts_for(media_id)["byse"]
    assert byse["status"] == "uploaded" and byse["remote_id"]


def test_a_row_missing_upvid_is_relayed_and_the_file_is_dropped(wired, mock, tmp_path):
    wired.settings.set("rebalance_min_copies", 4)
    media_id = _row(wired.db, size=len(MP4_BYTES))
    _streamtape_copy(wired.db, media_id)
    # Dood and Byse are closed so the pass has to use the relay path.
    hosts.pause_host(wired.settings, "doodstream", minutes=30)
    hosts.pause_host(wired.settings, "byse", minutes=30)

    outcome = rebalance.tick(wired.db, wired.settings, wired.storage)

    assert outcome["filled"].get("upvid") == 1
    assert outcome["bytes"] > 0
    upvid = wired.db.hosts_for(media_id)["upvid"]
    assert upvid["status"] == "uploaded"
    leftovers = list(tmp_path.rglob("rebalance-*.mp4"))
    assert leftovers == [], "the scratch copy must not survive the upload"


def test_an_ip_bound_link_is_relayed_rather_than_handed_over(wired, mock, monkeypatch):
    """Streamtape signs its links to this box, so no hoster can fetch them."""
    monkeypatch.setattr(rebalance.hosts, "pull_sources", lambda *a, **k: [])
    media_id = _row(wired.db, size=len(MP4_BYTES))
    _streamtape_copy(wired.db, media_id)
    hosts.pause_host(wired.settings, "doodstream", minutes=30)
    hosts.pause_host(wired.settings, "byse", minutes=30)

    outcome = rebalance.tick(wired.db, wired.settings, wired.storage)

    assert outcome["filled"].get("upvid") == 1
    assert outcome["bytes"] > 0


def test_a_row_with_only_a_doodstream_copy_is_refetched_not_copied(wired):
    media_id = _row(wired.db, status="purged")
    _dood_only(wired.db, media_id)
    wired.db.set_host(media_id, "upvid", status="skipped", error="no source outside Doodstream")

    outcome = rebalance.tick(wired.db, wired.settings, wired.storage)

    assert outcome["refetched"] == 1
    job = wired.db.one("SELECT * FROM jobs WHERE kind = 'download' AND media_id = ? AND status = 'queued'", (media_id,))
    assert job is not None
    payload = __import__("json").loads(job["payload"])
    assert payload["reason"] == "repair", "a refetch must keep the mirrors the row already has"
    assert payload["from"] == "rebalance"
    # The write-off is taken back so the hoster is offered again.
    assert wired.db.hosts_for(media_id).get("upvid") is None


def test_refetch_is_capped_per_pass(wired):
    wired.settings.set("rebalance_refetch_per_tick", 1)
    for index in range(3):
        media_id = _row(wired.db, status="purged", page=f"https://site/v/{index + 10}")
        _dood_only(wired.db, media_id)

    outcome = rebalance.tick(wired.db, wired.settings, wired.storage)
    assert outcome["refetched"] == 1


def test_a_target_that_just_refused_the_row_is_not_asked_again(wired):
    media_id = _row(wired.db)
    _streamtape_copy(wired.db, media_id)
    wired.db.set_host(media_id, "doodstream", remote_id="d1", status="deferred")
    wired.db.set_host_error(media_id, "doodstream", "remote upload refused", status="deferred")

    plan = rebalance.Rebalancer(wired.db, wired.settings, wired.storage).plan()

    assert plan and "doodstream" not in plan[0].targets


def test_a_stale_refusal_is_offered_again(wired):
    media_id = _row(wired.db)
    _streamtape_copy(wired.db, media_id)
    wired.db.set_host(media_id, "doodstream", remote_id="d1", status="deferred")
    wired.db.set_host_error(media_id, "doodstream", "remote upload refused", status="deferred")
    wired.db.execute(
        "UPDATE media_hosts SET updated_at = '2020-01-01T00:00:00+00:00' WHERE media_id = ?",
        (media_id,),
    )

    plan = rebalance.Rebalancer(wired.db, wired.settings, wired.storage).plan()

    assert plan and "doodstream" in plan[0].targets


def test_a_row_at_the_target_count_is_left_alone(wired):
    media_id = _row(wired.db)
    for host, code in (("streamtape", "st1"), ("byse", "by1"), ("upvid", "uv1")):
        wired.db.set_host(media_id, host, remote_id=code, status="uploaded")

    assert rebalance.Rebalancer(wired.db, wired.settings, wired.storage).plan() == []


def test_the_emptiest_hoster_is_filled_first(wired):
    wired.settings.set("rebalance_min_copies", 4)
    media_id = _row(wired.db)
    _streamtape_copy(wired.db, media_id)
    # Make Byse look emptier than Dood by giving Dood plenty of rows.
    for index in range(4):
        other = _row(wired.db, page=f"https://site/v/{index + 20}")
        wired.db.set_host(other, "doodstream", remote_id=f"d{index}", status="uploaded")

    plan = rebalance.Rebalancer(wired.db, wired.settings, wired.storage).plan()
    targets = next(p.targets for p in plan if int(p.media["id"]) == media_id)
    assert targets[0] == "byse", targets
    assert targets[-1] == "doodstream", "the hoster that already holds nearly everything waits"


def test_the_pass_does_nothing_when_switched_off(wired):
    wired.settings.set("rebalance_enabled", False)
    media_id = _row(wired.db)
    _streamtape_copy(wired.db, media_id)

    outcome = rebalance.tick(wired.db, wired.settings, wired.storage)
    assert outcome["reason"] == "disabled"
    assert set(wired.db.hosts_for(media_id)) == {"streamtape"}


# --------------------------------------------------------------- verification


class _Flaky(HostClient):
    host = "flaky"

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    def verify(self, result, *, timeout: int = 30):
        self.calls += 1
        return self.answers.pop(0)

    def copy_alive(self, remote_id: str):
        return True


def test_confirm_asks_again_before_it_gives_up(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    client = _Flaky([None, None, True])
    assert client.confirm(UploadResult(host="flaky", remote_id="x")) is True
    assert client.calls == 3


def test_confirm_falls_back_to_the_account_listing(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    client = _Flaky([None, None, None])
    assert client.confirm(UploadResult(host="flaky", remote_id="x")) is True


def test_unconfirmed_copies_are_confirmed_or_marked_gone_later(wired, tmp_path):
    client = hosts.clients(wired.settings)["doodstream"]
    path = tmp_path / "clip.mp4"
    path.write_bytes(MP4_BYTES)
    landed = client.upload(path, title="clip")

    media_id = _row(wired.db)
    wired.db.set_host(media_id, "doodstream", remote_id=landed.remote_id, status="uploaded", error="unverified")
    wired.db.set_host(media_id, "upvid", remote_id="nothere", status="uploaded", error="unverified")

    outcome = hosts.verify_pending(wired.db, wired.settings)

    assert outcome["confirmed"] == 1
    assert outcome["gone"] == 1
    rows = wired.db.hosts_for(media_id)
    assert rows["doodstream"]["error"] == ""
    assert rows["upvid"]["status"] == "failed"
    assert "gone" in rows["upvid"]["error"]
