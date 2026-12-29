"""Taking clips down: trailers and the ones that are not porn at all.

The duration rule is a comparison and the title rule is a model answer, so the
tests drive both through the same pass and check what actually leaves the
library: the hoster copies, the links the catalogue reads, and the local file.
"""

from __future__ import annotations

import pytest

from onionvault import curate

from .helpers import MP4_BYTES, MockHTTP, hoster_settings


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


@pytest.fixture()
def wired(state, mock):
    state.settings.set_many(hoster_settings(mock))
    state.settings.set_many({"curation_dry_run": False, "curation_model": False})
    return state


def _published(state, *, page_url="https://www.pornhub.com/view_video.php?viewkey=1", **extra):
    media_id = state.db.add_media(page_url=page_url, title=extra.pop("title", "A clip"))
    state.db.update_media(
        media_id,
        status="uploaded",
        size=len(MP4_BYTES),
        duration=extra.pop("duration", 900.0),
        **extra,
    )
    return media_id


def test_a_short_pornhub_clip_is_taken_down(wired):
    media_id = _published(wired, duration=120.0)
    wired.db.set_host(media_id, "streamtape", remote_id="st1", url="https://st/e/st1")

    result = curate.sweep(wired.db, wired.settings, wired.storage)

    assert [row["id"] for row in result["short"]] == [media_id]
    assert wired.db.media(media_id)["status"] == "rejected"
    assert wired.db.hosts_for(media_id) == {}
    assert curate.recorded(wired.db, media_id)["acted"] == 1


def test_a_long_pornhub_clip_stays(wired):
    media_id = _published(wired, duration=1500.0)

    result = curate.sweep(wired.db, wired.settings, wired.storage)

    assert result["short"] == []
    assert wired.db.media(media_id)["status"] == "uploaded"


def test_a_short_clip_from_another_site_stays(wired):
    media_id = _published(wired, page_url="https://www.xnxx.com/video-1/x", duration=60.0)

    result = curate.sweep(wired.db, wired.settings, wired.storage)

    assert result["short"] == []
    assert wired.db.media(media_id)["status"] == "uploaded"


def test_the_hoster_copy_is_deleted_with_the_row(wired):
    media_id = _published(wired, duration=90.0)
    wired.db.set_host(media_id, "streamtape", remote_id="st7", url="https://st/e/st7")

    class Client:
        configured = True

        def __init__(self):
            self.deleted: list[str] = []

        def delete(self, remote_id: str) -> bool:
            self.deleted.append(remote_id)
            return True

    client = Client()
    curate.sweep(
        wired.db,
        wired.settings,
        wired.storage,
        host_clients={"streamtape": client},
        limit=5,
    )

    assert client.deleted == ["st7"]


def test_the_local_file_is_purged(wired, tmp_path):
    media_id = _published(wired, duration=90.0)
    path = tmp_path / "ov" / "media" / "clip.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MP4_BYTES)
    wired.db.update_media(media_id, local_path=str(path))

    curate.sweep(wired.db, wired.settings, wired.storage)

    assert not path.exists()
    assert wired.db.media(media_id)["local_path"] == ""


def test_a_confident_verdict_takes_the_row_down(wired, monkeypatch):
    wired.settings.set("curation_model", True)
    media_id = _published(wired, page_url="https://www.xnxx.com/video-2/y", title="Cooking show")
    monkeypatch.setattr(
        curate,
        "ask",
        lambda rows, settings, db: {media_id: {"verdict": "not_porn", "reason": "cooking video", "confidence": 0.95}},
    )

    result = curate.sweep(wired.db, wired.settings, wired.storage)

    assert [row["id"] for row in result["not_porn"]] == [media_id]
    assert wired.db.media(media_id)["status"] == "rejected"


def test_a_maybe_is_not_a_takedown(wired, monkeypatch):
    wired.settings.set("curation_model", True)
    media_id = _published(wired, page_url="https://www.xnxx.com/video-3/z", title="A maybe")
    monkeypatch.setattr(
        curate,
        "ask",
        lambda rows, settings, db: {media_id: {"verdict": "not_porn", "reason": "unclear", "confidence": 0.5}},
    )

    result = curate.sweep(wired.db, wired.settings, wired.storage)

    assert result["not_porn"] == []
    assert wired.db.media(media_id)["status"] == "uploaded"
    # The verdict is kept so the row is not asked about again.
    assert curate.recorded(wired.db, media_id)["verdict"] == "not_porn"


def test_a_dry_run_records_and_keeps_everything(wired):
    media_id = _published(wired, duration=60.0)
    wired.db.set_host(media_id, "streamtape", remote_id="st3", url="https://st/e/st3")

    result = curate.sweep(wired.db, wired.settings, wired.storage, dry_run=True)

    assert result["dry_run"] is True
    assert [row["id"] for row in result["short"]] == [media_id]
    assert result["rejected"] == 0
    assert wired.db.media(media_id)["status"] == "uploaded"
    assert "streamtape" in wired.db.hosts_for(media_id)


def test_a_row_is_only_taken_down_once(wired):
    media_id = _published(wired, duration=60.0)
    curate.sweep(wired.db, wired.settings, wired.storage)
    second = curate.sweep(wired.db, wired.settings, wired.storage)

    assert second["short"] == []
    assert wired.db.media(media_id)["status"] == "rejected"


def test_an_operator_can_undo_a_takedown(wired):
    media_id = _published(wired, duration=60.0)
    curate.sweep(wired.db, wired.settings, wired.storage)
    assert wired.db.media(media_id)["status"] == "rejected"

    assert curate.restore(wired.db, media_id) is True

    assert wired.db.media(media_id)["status"] == "pending"
    # The verdict stays quiet, so the next pass does not take it down again.
    again = curate.sweep(wired.db, wired.settings, wired.storage)
    assert again["short"] == []
    assert wired.db.media(media_id)["status"] == "pending"


def test_a_refused_batch_is_split_and_the_pass_keeps_going(wired, monkeypatch):
    """One unreadable title must not stop the queue behind it."""
    wired.settings.set("curation_model", True)
    bad = _published(wired, page_url="https://www.xnxx.com/video-9/bad", title="Bad one")
    good = _published(wired, page_url="https://www.xnxx.com/video-9/good", title="Good one")
    asked: list[list[int]] = []

    def fake_ask(rows, settings, db):
        asked.append([int(row["id"]) for row in rows])
        if any(int(row["id"]) == bad for row in rows):
            return None  # the model refuses the whole batch
        return {int(row["id"]): {"verdict": "porn", "reason": "explicit", "confidence": 1.0} for row in rows}

    monkeypatch.setattr(curate, "ask", fake_ask)

    curate.sweep(wired.db, wired.settings, wired.storage)

    assert asked[0] == [bad, good], "the whole batch went first"
    assert curate.recorded(wired.db, bad)["verdict"] == "unsure"
    assert curate.recorded(wired.db, good)["verdict"] == "porn"
    assert wired.db.media(good)["status"] == "uploaded"


def test_a_row_that_comes_back_is_taken_down_again(wired):
    """An upload that lands after the takedown puts the row back on the catalogue."""
    media_id = _published(wired, duration=60.0)
    curate.sweep(wired.db, wired.settings, wired.storage)
    assert wired.db.media(media_id)["status"] == "rejected"

    wired.db.set_status(media_id, "uploaded", "")

    again = curate.sweep(wired.db, wired.settings, wired.storage)
    assert [row["id"] for row in again["short"]] == [media_id]
    assert wired.db.media(media_id)["status"] == "rejected"
