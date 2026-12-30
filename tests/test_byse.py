from __future__ import annotations

import time
from pathlib import Path

import pytest

from onionvault import hosts, links
from onionvault.hosts.base import HostError

from .helpers import MP4_BYTES, MockHTTP, byse_settings


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


@pytest.fixture()
def configured(state, mock):
    state.settings.set_many(byse_settings(mock))
    return state


def _video(tmp_path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(MP4_BYTES)
    return path


def test_byse_sends_the_file_in_parts(configured, mock, tmp_path):
    client = hosts.clients(configured.settings)["byse"]
    assert client.configured() is True
    assert client.label == "Byse"

    result = client.upload(_video(tmp_path), title="clip")

    assert result.remote_id == "bysemulti"
    assert result.url == "https://byse.example/d/bysemulti"
    assert result.embed == "https://byse.example/e/bysemulti"
    assert result.thumb == "https://img.example/bysemulti.jpg"
    assert len(mock.state["byse_parts"]) >= 1
    assert sum(mock.state["byse_parts"].values()) == len(MP4_BYTES)
    # A PUT is dropped by the real node mid-body; the mock refuses it outright.
    assert all(entry["method"] == "POST" for entry in mock.log if "/byse/part/" in entry["path"])
    assert mock.state["byse_upload"]["title"] == "clip"
    assert mock.state["byse_upload"]["size_bytes"] == len(MP4_BYTES)


def test_byse_remote_upload_is_used_when_the_node_refuses(configured, mock, monkeypatch, tmp_path):
    """The upload node resetting the connection must not lose the file."""
    client = hosts.clients(configured.settings)["byse"]

    def refuse(*args, **kwargs):
        raise ConnectionResetError("connection reset by peer")

    monkeypatch.setattr("requests.post", refuse)
    monkeypatch.setattr("onionvault.hosts.byse.PART_RETRY_PAUSES", (0,))

    result = client.upload(_video(tmp_path), title="clip", remote_source="https://cdn.example/a.mp4")

    assert result.remote_id == "remotemock1"
    assert mock.state["byse_remote_calls"] == ["https://cdn.example/a.mp4"]


def test_byse_tries_each_source_in_order(configured, mock):
    client = hosts.clients(configured.settings)["byse"]

    result = client.upload(
        Path("/nonexistent/clip.mp4"),
        title="clip",
        remote_source=["https://cdn.example/refuse.mp4", "https://cdn.example/good.mp4"],
    )

    assert result.remote_id == "remotemock2"
    assert mock.state["byse_remote_calls"] == [
        "https://cdn.example/refuse.mp4",
        "https://cdn.example/good.mp4",
    ]


def test_byse_reports_every_source_that_failed(configured):
    client = hosts.clients(configured.settings)["byse"]

    with pytest.raises(HostError) as caught:
        client.upload(
            Path("/nonexistent/clip.mp4"),
            remote_source=["https://cdn.example/refuse.mp4", "https://cdn.example/fail.mp4"],
        )

    message = str(caught.value)
    assert "source gone" in message or "not_found" in message
    assert "refuse.mp4" in message and "fail.mp4" in message


def test_byse_backup_clones_the_primary_copy(configured, mock, tmp_path):
    state = configured
    media_id = state.db.add_media("https://site.example/v/1", title="clip")
    state.db.set_status(media_id, "downloaded")
    state.db.set_host(media_id, "byse", remote_id="byseprimary", status="uploaded")

    backup = hosts.clients(state.settings)["byse_backup"]
    assert backup.label == "Byse backup"
    backup.set_media(state.db.media(media_id), state.db)

    result = backup.upload(_video(tmp_path), title="clip")

    assert result.remote_id == "byseclone"
    assert mock.state["byse_clones"] == [{"codes": ["byseprimary"], "title": "clip"}]
    assert "byse_parts" not in mock.state


def test_byse_backup_uploads_itself_without_a_primary_code(configured, mock, tmp_path):
    state = configured
    backup = hosts.clients(state.settings)["byse_backup"]
    backup.set_media({"id": 1}, state.db)

    result = backup.upload(_video(tmp_path), title="clip")

    assert result.remote_id == "bysemulti"
    assert "byse_clones" not in mock.state


def test_pull_link_round_trip(state):
    state.settings.set_many({"auth_secret": "s3cret", "public_base_url": "https://ov.example"})
    url = links.pull_url(state.settings, 42)
    assert url.startswith("https://ov.example/api/public/pull/42?e=")
    expires = int(url.split("e=")[1].split("&")[0])
    signature = url.split("s=")[1]
    assert links.verify(state.settings, 42, expires, signature) is True
    assert links.verify(state.settings, 43, expires, signature) is False
    tampered = ("1" if signature[0] != "1" else "2") + signature[1:]
    assert links.verify(state.settings, 42, expires, tampered) is False


def test_pull_signature_matches_the_go_api(state):
    """worker/ovapi/pull.go signs the same message; either side may mint a link."""
    state.settings.set_many({"auth_secret": "s3cret"})
    assert links.sign(state.settings, 22254, 1800000000) == "f55cb4b2d811fe54561c1a1f0da5ca5b26c47020"


def test_expired_pull_link_is_refused(state):
    state.settings.set_many({"auth_secret": "s3cret", "public_base_url": "https://ov.example"})
    past = int(time.time()) - 10
    signature = links.sign(state.settings, 42, past)
    assert links.verify(state.settings, 42, past, signature) is False


def test_pull_link_needs_a_public_address(state):
    state.settings.set("public_base_url", "")
    assert links.pull_url(state.settings, 42) == ""


def test_local_file_ignores_purged_rows(state, tmp_path):
    assert links.local_file({"local_path": ""}) is None
    assert links.local_file({}) is None
    assert links.local_file(None) is None
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x")
    assert links.local_file({"local_path": str(path)}) == path


def test_pull_route_answers_head(admin, state, tmp_path, monkeypatch):
    """Byse probes with HEAD before it pulls; a 405 reads as "source gone"."""
    state.settings.set_many({"auth_secret": "s3cret", "public_base_url": "http://testserver"})
    media_id = state.db.add_media("https://site.example/v/1", title="clip")
    state.db.set_status(media_id, "uploading")
    path = tmp_path / "clip.mp4"
    path.write_bytes(MP4_BYTES)
    state.db.update_media(media_id, local_path=str(path))

    url = links.pull_url(state.settings, media_id)
    path_part = url.split("?", 1)[1]

    head = admin.head(f"/api/public/pull/{media_id}?{path_part}")
    assert head.status_code == 200
    assert head.headers["content-length"] == str(len(MP4_BYTES))

    get = admin.get(f"/api/public/pull/{media_id}?{path_part}")
    assert get.status_code == 200
    assert len(get.content) == len(MP4_BYTES)

    assert admin.head(f"/api/public/pull/{media_id}?e=1&s=bad").status_code == 404


def test_plain_hosters_do_not_get_the_remote_source_argument(configured, tmp_path):
    """UpVid takes the bytes; Byse takes the bytes and can also pull a link."""
    state = configured
    media_id = state.db.add_media("https://site.example/v/1", title="clip")
    state.db.set_status(media_id, "downloaded")
    outcome = state.pipeline.upload_to_hosts(media_id, _video(tmp_path), only=["upvid", "byse"])

    assert outcome == {"upvid": "ok", "byse": "ok"}
    rows = state.db.hosts_for(media_id)
    assert rows["upvid"]["status"] == "uploaded"
    assert rows["byse"]["status"] == "uploaded"


def test_a_purged_row_uploads_from_its_mirror_link(configured, mock, tmp_path):
    """No local file: Byse pulls the copy the other hoster already holds."""
    mock.route(
        "POST",
        "/byse/v1/files/remote",
        lambda req: (200, {"data": {"code": "remote1", "status": "ready"}}, {}),
    )
    client = hosts.clients(configured.settings)["byse"]
    result = client.upload(tmp_path / "gone.mp4", title="clip", remote_source="https://cdn.example/a.mp4")
    assert "remote" in result.remote_id


def test_byse_finds_the_code_in_the_listing_when_the_state_never_gives_one(
    configured, monkeypatch, tmp_path
):
    """A 522 MB upload landed, but the state answer kept saying "receiving"."""
    client = hosts.clients(configured.settings)["byse"]
    path = _video(tmp_path)
    size = path.stat().st_size
    monkeypatch.setattr("onionvault.hosts.byse.STATE_POLL_SECONDS", 0)
    real_call = client._call

    def fake_call(method, target, **kwargs):
        if str(target).startswith("http"):
            return {"state": "receiving", "bytes": 0}
        if str(target).startswith("/files?"):
            return {"data": [{"code": "byselate", "size_bytes": size, "status": "ready"}]}
        return real_call(method, target, **kwargs)

    monkeypatch.setattr(client, "_call", fake_call)
    code = client._await_parts({"state_url": "https://upload.example/up/state?u=1"}, size, path.name)

    assert code == "byselate"


def test_a_copy_that_is_still_transcoding_is_not_called_gone(configured, monkeypatch):
    """The mirror audit drops and re-fetches whatever copy_alive calls gone.

    A fresh upload sits at "processing" for minutes, so answering False there
    wiped a perfectly good copy and paid for a second download of the film.
    """
    client = hosts.clients(configured.settings)["byse"]
    for status, answer in (
        ("processing", None),
        ("queued", None),
        ("ready", True),
        ("deleted", False),
        ("failed", False),
    ):
        monkeypatch.setattr(client, "_file", lambda code, status=status: {"status": status})
        assert client.copy_alive("bz1") is answer, status
