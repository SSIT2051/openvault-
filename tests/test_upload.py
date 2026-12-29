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
    # A visitor's clip lands on Streamtape (HD1) and, as the fallback, Doodstream
    # (HD4); the other slots stay empty for this row.
    assert item["hd1_embed"].endswith("/1")
    assert item["hd4_embed"].endswith("/4")
    assert item["hd2_embed"] == "" and item["hd3_embed"] == ""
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


def test_a_copy_that_lands_after_its_job_was_reclaimed_is_dropped(wired, mock, monkeypatch):
    """A pull that reports no progress runs past the lease, the pass hands the
    job to another worker, and both uploads land: the slower copy was orphaned
    on the hoster for ever, holding a slot nobody would ever use again."""
    media_id = wired.db.add_media("https://site.example/v/slow", title="Slow")
    path = wired.storage.path_for({"id": media_id, "title": "Slow"})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MP4_BYTES)
    wired.db.update_media(media_id, status="uploading", local_path=str(path), size=len(MP4_BYTES))
    job_id = wired.db.enqueue("upload", media_id, {"host": "streamtape"})

    claimed = wired.db.claim_job("upload", "sandbox")
    assert int(claimed["id"]) == job_id
    original_lease = claimed["lease_id"]

    # The lease runs out and another worker takes the same job.
    with wired.db.conn() as conn:
        conn.execute(
            "UPDATE jobs SET heartbeat_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00Z", job_id),
        )
    wired.db.reset_stale_jobs(60)
    second = wired.db.claim_job("upload", "other")
    assert second is not None and second["lease_id"] != original_lease

    deleted: list[str] = []

    class Client:
        def configured(self):
            return True

        def max_upload_bytes(self):
            return 0

        def upload(self, *args, **kwargs):
            from onionvault.hosts.base import UploadResult

            return UploadResult(host="streamtape", remote_id="abc123", url="https://st.example/e/abc123", embed="")

        def confirm(self, result):
            return True

        def delete(self, remote_id):
            deleted.append(remote_id)
            return True

    monkeypatch.setattr(wired.pipeline, "clients", lambda: {"streamtape": Client()})

    assert wired.pipeline.run_upload_job(claimed) == "stale"
    assert deleted == ["abc123"], "the orphaned copy must be deleted from the hoster"
    row = wired.db.hosts_for(media_id)["streamtape"]
    assert row["status"] == "skipped", "the dropped copy is not a mirror"
    assert row["remote_id"] == ""
    assert wired.db.job(job_id)["status"] == "running", "the job still belongs to the live worker"
