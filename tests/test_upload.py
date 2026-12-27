from __future__ import annotations

import pytest

from .helpers import MP4_BYTES, MockHTTP, hoster_settings


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


@pytest.fixture()
def wired(state, mock):
    state.settings.set_many(hoster_settings(mock))
    state.settings.set("upload_max_per_hour", 5)
    return state


def post(client, name="clip.mp4", body: bytes = MP4_BYTES, **form):
    files = {"file": (name, body, "video/mp4")}
    data = {"title": form.get("title", ""), "tags": form.get("tags", "")}
    return client.post("/api/public/upload", files=files, data=data)


def test_a_visitor_upload_is_published_on_the_two_public_mirrors(wired, client):
    response = post(client, title="Holiday clip", tags="amateur, hd")
    assert response.status_code == 200, response.text
    body = response.json()
    item = body["item"]
    # A visitor's clip lands on Streamtape (HD2) and, as the fallback, Doodstream
    # (HD5); the crawler-only mirrors stay empty for this row.
    assert item["hd2_embed"].endswith("/2")
    assert item["hd5_embed"].endswith("/5")
    assert item["hd1_embed"] == "" and item["hd3_embed"] == "" and item["hd4_embed"] == ""
    assert sorted(body["uploads"]) == ["doodstream", "streamtape"]
    assert body["uploads"]["doodstream"] == "ok"
    assert body["uploads"]["streamtape"] == "ok"

    row = wired.db.media(int(item["id"]))
    assert row["title"] == "Holiday clip"
    assert row["uploader"] == "public"
    assert row["status"] == "uploaded"
    assert row["local_path"] == ""
    assert row["tags"] == "amateur,hd"


def test_a_visitor_upload_never_reaches_byse(wired, client, monkeypatch):
    from onionvault import hosts as hosts_mod

    seen: list[str] = []
    real = hosts_mod.clients

    def spy(settings):
        built = real(settings)
        for name, client_obj in built.items():
            original = client_obj.upload

            def track(path, _name=name, _original=original, **kwargs):
                seen.append(_name)
                return _original(path, **kwargs)

            client_obj.upload = track  # type: ignore[method-assign]
        return built

    monkeypatch.setattr(hosts_mod, "clients", spy)
    response = post(client)
    assert response.status_code == 200, response.text
    media_id = int(response.json()["item"]["id"])
    # The clean mirror goes first and Doodstream, the fallback, second.
    assert seen == ["streamtape", "doodstream"]
    assert wired.db.hosts_for(media_id)["byse"]["status"] == "skipped"


def test_a_visitor_upload_is_deleted_from_local_disk(wired, client):
    response = post(client)
    assert response.status_code == 200, response.text
    leftovers = list((wired.home / "uploads").glob("*")) if (wired.home / "uploads").exists() else []
    assert leftovers == []


def test_a_visitor_upload_that_is_not_video_is_refused(wired, client):
    response = post(client, name="notes.txt", body=b"not a video")
    assert response.status_code == 415
    assert "video" in response.json()["detail"]


def test_an_empty_upload_is_refused(wired, client):
    response = post(client, body=b"")
    assert response.status_code in (400, 415, 422)


def test_the_hourly_limit_stops_a_flood(wired, client):
    wired.settings.set("upload_max_per_hour", 1)
    assert post(client).status_code == 200
    limited = post(client)
    assert limited.status_code == 429
    assert "limit" in limited.json()["detail"]


def test_the_public_answer_carries_cors_so_the_site_can_read_it(wired, client):
    response = post(client, name="bad.txt", body=b"nope")
    assert response.headers.get("access-control-allow-origin") == "*"


def test_a_visitor_upload_is_claimed_before_it_is_mirrored(wired, client, monkeypatch):
    """The maintenance pass must not queue the same file while it uploads."""
    from onionvault import hosts as hosts_mod

    seen: list[str] = []
    real = hosts_mod.clients

    def spy(settings):
        built = real(settings)
        for client_obj in built.values():
            original = client_obj.upload

            def track(path, _original=original, **kwargs):
                rows = wired.db.query(
                    "SELECT status FROM media WHERE source = 'user upload' ORDER BY id DESC LIMIT 1"
                )
                seen.append(rows[0]["status"] if rows else "missing")
                return _original(path, **kwargs)

            client_obj.upload = track  # type: ignore[method-assign]
        return built

    monkeypatch.setattr(hosts_mod, "clients", spy)
    response = post(client)
    assert response.status_code == 200, response.text
    assert seen == ["uploading", "uploading"]
