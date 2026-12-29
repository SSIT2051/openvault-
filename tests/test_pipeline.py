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
    state.settings.set("delete_after_upload", True)
    return state


def crawl(state, mock) -> None:
    state.db.add_site(mock.site_root, adapter="generic", depth=-1, max_pages=10)  # type: ignore[attr-defined]
    result = state.pipeline.crawl_once()
    assert result is not None and result.new_media == 2


def drain(pipeline: Pipeline, kinds=("download", "upload")) -> int:
    processed = 0
    for _ in range(50):
        progressed = False
        for kind in kinds:
            job = pipeline.db.claim_job(kind, "sandbox", local_only=True)
            if not job:
                continue
            progressed = True
            processed += 1
            if kind == "download":
                pipeline.run_download_job(job)
            else:
                pipeline.run_upload_job(job)
        if not progressed:
            break
    return processed


def test_a_failed_download_drops_its_unfinished_file(wired, monkeypatch):
    """yt-dlp leaves fragments and a part file; nothing else ever removes them."""
    from onionvault.download import DownloadError

    media_id = wired.db.add_media(page_url="https://site.example/v/breaks", title="Breaks")
    media_dir = wired.storage.media_dir
    media_dir.mkdir(parents=True, exist_ok=True)
    part = media_dir / f"{media_id:06d}__breaks.mp4.part-Frag12"
    part.write_bytes(b"0" * 8192)
    half = media_dir / f"{media_id:06d}__breaks.mp4"
    half.write_bytes(b"0" * 4096)

    def refuse(media, **kwargs):
        raise DownloadError("master: Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(wired.pipeline.downloader, "download", refuse)
    wired.db.set_status(media_id, "pending")
    wired.db.enqueue("download", media_id, {})
    job = wired.db.claim_job("download", "sandbox", local_only=True)
    wired.pipeline.run_download_job(job)

    assert not part.exists(), "the fragment pile stayed on disk"
    assert not half.exists(), "the half file stayed on disk"
    assert wired.db.media(media_id)["status"] in ("pending", "failed")


def test_full_pipeline_download_upload_purge(wired, mock):
    crawl(wired, mock)
    reported = wired.maintenance.refill_downloads()
    assert reported == 2

    processed = drain(wired.pipeline)
    assert processed > 0

    counts = wired.db.media_counts()
    assert counts["uploaded"] == 2
    assert counts["pending"] == 0

    for row in wired.db.media_list(limit=10):
        media_id = int(row["id"])
        host_rows = wired.db.hosts_for(media_id)
        assert set(host_rows) == {"streamtape", "byse", "upvid", "doodstream"}
        assert all(entry["status"] == "uploaded" for entry in host_rows.values())
        assert host_rows["byse"]["embed"].startswith("https://byse.example/e/")
        assert host_rows["streamtape"]["url"].startswith("https://streamtape.example/v/")
        assert host_rows["upvid"]["url"].startswith(mock.url)
        # delete_after_upload purges the local copy once every mirror exists
        assert row["local_path"] == ""
        assert not (wired.home / "media" / row["filename"]).exists() if row["filename"] else True

    # One download feeds all four slots, Doodstream included, so nothing has to
    # be fetched a second time to fill the last one.
    assert len(mock.state["files"].get("doodstream") or {}) == 2
    assert wired.db.job_counts()["download"]["done"] == 2
    assert wired.db.job_counts()["upload"]["done"] == 8

    kinds = {event["kind"] for event in wired.db.events(limit=50)}
    assert {"crawl", "download", "upload", "purge"} <= kinds


def test_storage_pressure_defers_download(wired, mock):
    wired.settings.set("storage_budget_gb", 0.000001)
    crawl(wired, mock)
    wired.maintenance.refill_downloads()

    job = wired.db.claim_job("download", "sandbox")
    status = wired.pipeline.run_download_job(job)
    assert status == "deferred"
    row = wired.db.job(int(job["id"]))
    assert row["status"] == "queued"
    media = wired.db.media(int(job["media_id"]))
    assert media["status"] == "pending"
    assert wired.db.media_counts()["downloaded"] == 0


def test_a_site_is_crawled_once_its_interval_has_passed(wired, mock):
    """Two thousand runs a day found seven new rows, and hammered four sites doing it."""
    crawl(wired, mock)
    site = wired.db.sites(enabled_only=True)[0]
    assert wired.db.sites_due(20 * 60) == [], "just crawled, so not due again yet"
    assert [int(row["id"]) for row in wired.db.sites_due(0)] == [int(site["id"])]
    assert wired.pipeline.crawl_once() is None, "nothing due means no request at all"


def test_a_job_pinned_to_the_local_box_is_claimed_by_it(wired, mock):
    """A Cloudflare-protected site only resolves from this box, so nobody else may take it."""
    crawl(wired, mock)
    queue_download = wired.db.media_list(limit=1)
    media_id = int(queue_download[0]["id"])
    wired.db.enqueue("download", media_id, {"local_only": 1})

    assert wired.db.claim_job("download", "vps-eeee") is None, "a remote node must not take it"
    job = wired.db.claim_job("download", "sandbox", local_only=True)
    assert job is not None and int(job["media_id"]) == media_id


def test_an_unmeasured_download_reserves_only_the_cap(wired, mock):
    """Two guesses of whole-disk size used to idle every other worker."""
    wired.settings.set_many({"storage_budget_gb": 19, "storage_headroom_gb": 1, "reservation_cap_gb": 3})
    crawl(wired, mock)
    ids = [int(row["id"]) for row in wired.db.media_list(limit=10)]
    measured, unmeasured = ids[0], ids[1]
    wired.db.update_media(measured, size=(9 * 1024**3))
    wired.db.update_media(unmeasured, size=0)
    assert wired.db.size_estimate(wired.db.media(unmeasured)) == 9 * 1024**3

    wired.db.enqueue("download", unmeasured)
    job = wired.db.claim_job("download", "sandbox")
    asked: list[int] = []
    real = wired.storage.try_reserve
    wired.storage.try_reserve = lambda size, **kwargs: (asked.append(size), real(size, **kwargs))[1]
    wired.pipeline.run_download_job(job)
    assert asked == [3 * 1024**3], "the guess is capped, so the rest of the pool still fits"


def test_paused_host_defers_only_that_mirror(wired, mock):
    crawl(wired, mock)
    wired.maintenance.refill_downloads()

    download = wired.db.claim_job("download", "sandbox")
    wired.pipeline.run_download_job(download)

    hosts.pause_host(wired.settings, "byse", minutes=5)
    drain(wired.pipeline, kinds=("upload",))

    media_id = int(download["media_id"])
    rows = wired.db.hosts_for(media_id)
    assert rows["streamtape"]["status"] == "uploaded"
    assert rows["upvid"]["status"] == "uploaded"
    assert "byse" not in rows or rows["byse"]["status"] != "uploaded"
    # A paused host is skipped, so the media counts as fully mirrored on the
    # hosts that are usable; the repair pass adds the paused one later.
    assert wired.db.media(media_id)["status"] == "uploaded"

    hosts.resume_host(wired.settings, "byse")
    queued = hosts.queue_repairs(wired.db, wired.settings)
    waiting = wired.db.query(
        "SELECT id FROM jobs WHERE kind = 'upload' AND media_id = ? "
        "AND status IN ('queued', 'running') AND json_extract(payload, '$.host') = 'byse'",
        (media_id,),
    )
    # The paused attempt already left a queued byse job, so the repair pass has
    # nothing new to add until that one is claimed.
    assert queued.get("byse", 0) >= 1 or waiting


def test_upload_failure_marks_media_downloaded(wired, mock):
    crawl(wired, mock)
    wired.maintenance.refill_downloads()
    job = wired.db.claim_job("download", "sandbox")
    wired.pipeline.run_download_job(job)
    media_id = int(job["media_id"])

    mock.route("PUT", "/uv/part/*", lambda req: (500, {"error": "boom"}, {}))
    drain(wired.pipeline, kinds=("upload",))

    rows = wired.db.hosts_for(media_id)
    assert rows["upvid"]["status"] == "failed"
    assert rows["upvid"]["error"]
    assert rows["byse"]["status"] == "uploaded"
    # One stubborn mirror does not hold the row hostage: the other slots
    # already hold the film, and the retry keeps its place in the queue.
    assert sum(1 for entry in rows.values() if entry["status"] == "uploaded") == 3
    assert wired.db.media(media_id)["status"] in {"uploading", "uploaded", "purged"}


def test_remote_worker_claims_and_completes_over_http(wired, mock):
    from fastapi.testclient import TestClient

    from onionvault.api import create_app

    crawl(wired, mock)
    wired.maintenance.refill_downloads()

    with TestClient(create_app(wired)) as client:
        unauthorized = client.post("/api/worker/claim", json={"node": "vps-a"})
        assert unauthorized.status_code == 401

        claimed = client.post(
            "/api/worker/claim",
            json={"node": "vps-a"},
            headers={"x-worker-token": wired.worker_token},
        )
        assert claimed.status_code == 200
        payload = claimed.json()
        job = payload["job"]
        assert payload["media"]["page_url"].endswith("/site/v/1")
        # One job fills all four slots, so the node never needs the file again.
        assert set(payload["upload"]) == {"streamtape", "byse", "upvid", "doodstream"}

        completed = client.post(
            "/api/worker/complete",
            data={"job_id": str(job["id"]), "lease_id": job["lease_id"], "node": "vps-a"},
            files={"file": ("clip.mp4", MP4_BYTES, "video/mp4")},
            headers={"x-worker-token": wired.worker_token},
        )
        assert completed.status_code == 200, completed.text
        body = completed.json()
        assert body["uploads"] == {
            "streamtape": "ok",
            "byse": "ok",
            "upvid": "ok",
            "doodstream": "ok",
        }
        media_id = body["media_id"]
        rows = wired.db.hosts_for(media_id)
        assert len(rows) == 4
        assert wired.db.job(int(job["id"]))["status"] == "done"


def test_remote_complete_records_hosts(wired, mock):
    from fastapi.testclient import TestClient

    from onionvault.api import create_app

    crawl(wired, mock)
    wired.maintenance.refill_downloads()

    with TestClient(create_app(wired)) as client:
        job = client.post(
            "/api/worker/claim",
            json={"node": "vps-b"},
            headers={"x-worker-token": wired.worker_token},
        ).json()["job"]
        response = client.post(
            "/api/worker/remote-complete",
            json={
                "job_id": job["id"],
                "lease_id": job["lease_id"],
                "node": "vps-b",
                "size": 4096,
                "duration": 12,
                "hosts": {
                    "doodstream": {"remote_id": "d9", "url": "https://dood.example/e/d9"},
                    "byse": {
                        "remote_id": "b9",
                        "embed": "https://byse.example/e/b9",
                        "url": "https://byse.example/e/b9",
                    },
                },
            },
            headers={"x-worker-token": wired.worker_token},
        )
        assert response.status_code == 200, response.text
        media_id = response.json()["media_id"]
        rows = wired.db.hosts_for(media_id)
        assert rows["doodstream"]["remote_id"] == "d9"
        assert rows["byse"]["embed"] == "https://byse.example/e/b9"
        assert wired.db.media(media_id)["size"] == 4096


def test_a_tiny_file_is_not_treated_as_a_video(wired, mock):
    """An error page saved as .mp4 is a few kilobytes: refuse it, do not upload it."""
    wired.settings.set("min_video_kb", 32)  # the mock serves a 4 KiB stub
    crawl(wired, mock)
    wired.maintenance.refill_downloads()
    job = wired.db.claim_job("download", "sandbox")
    assert wired.pipeline.run_download_job(job) in ("queued", "failed")
    media_id = int(job["media_id"])
    row = wired.db.media(media_id)
    assert row["local_path"] == ""
    assert "refusing" in (row["error"] or "")
    assert not wired.db.hosts_for(media_id)


def test_maintenance_refills_lost_upload_jobs(wired, mock):
    crawl(wired, mock)
    wired.maintenance.refill_downloads()
    job = wired.db.claim_job("download", "sandbox")
    wired.pipeline.run_download_job(job)
    media_id = int(job["media_id"])

    wired.db.execute("DELETE FROM jobs WHERE kind = 'upload'")
    queued = wired.maintenance.refill_uploads()
    assert queued == 4
    assert wired.db.job_counts()["upload"]["queued"] == 4
    assert wired.db.media(media_id)["status"] == "uploading"


def test_missing_local_file_returns_media_to_pending(wired, mock, tmp_path):
    crawl(wired, mock)
    wired.maintenance.refill_downloads()
    job = wired.db.claim_job("download", "sandbox")
    wired.pipeline.run_download_job(job)

    media_id = int(job["media_id"])
    wired.db.update_media(media_id, local_path=str(tmp_path / "gone.mp4"))
    wired.db.execute("DELETE FROM jobs WHERE kind = 'upload'")
    queued = wired.maintenance.refill_uploads()
    assert queued == 0
    row = wired.db.media(media_id)
    assert row["status"] == "pending" and row["local_path"] == ""
    assert wired.db.job_counts()["download"]["queued"] >= 1


def test_a_hoster_that_calls_the_bytes_invalid_is_not_retried(state, monkeypatch):
    from onionvault import hosts

    media_id = state.db.add_media("https://91porna.com/v/77", title="broken")
    path = state.storage.media_dir / "broken.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * 32)
    state.db.update_media(media_id, local_path=str(path), status="downloaded")

    class Refuser:
        def configured(self):
            return True

        def max_upload_bytes(self):
            return 0

        def upload(self, *args, **kwargs):
            raise hosts.base.HostError("doodstream", "upload rejected: not a video file", status=403)

    pipeline = state.pipeline
    monkeypatch.setattr(pipeline, "clients", lambda: {"doodstream": Refuser()})
    job_id = state.db.enqueue("upload", media_id, {"host": "doodstream"})

    assert pipeline.run_upload_job(state.db.job(job_id)) == "skipped"
    assert state.db.hosts_for(media_id)["doodstream"]["status"] == "skipped"
    assert state.db.job(job_id)["status"] == "done"


def test_a_repair_download_keeps_the_mirrors_it_downloaded_from(state, monkeypatch):
    from onionvault.download import DownloadResult

    media_id = state.db.add_media("https://91porna.com/view/repair", title="Repair me")
    state.db.set_host(
        media_id,
        "streamtape",
        status="uploaded",
        url="https://streamtape.com/v/keepme",
        remote_id="keepme",
    )
    path = state.storage.media_dir / "repair.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * 64)
    monkeypatch.setattr(
        state.pipeline.downloader,
        "download",
        lambda *args, **kwargs: DownloadResult(path=path, size=64, method="direct"),
    )
    monkeypatch.setattr("onionvault.pipeline.probe_video", lambda _path: {})

    job_id = state.db.enqueue("download", media_id, {"reason": "repair"})

    assert state.pipeline.run_download_job(state.db.job(job_id)) == "done"
    assert state.db.hosts_for(media_id)["streamtape"]["status"] == "uploaded"


def test_a_file_larger_than_the_budget_fails_instead_of_waiting_forever(state, monkeypatch):
    state.settings.set("storage_budget_gb", 1)
    media_id = state.db.add_media("https://www.xvideos.com/video.abc/big", title="Huge")
    state.db.update_media(media_id, size=5 * 1024**3)
    job_id = state.db.enqueue("download", media_id, {})

    assert state.pipeline.run_download_job(state.db.job(job_id)) == "failed"
    row = state.db.media(media_id)
    assert row["status"] == "failed"
    assert "budget" in row["error"]
    assert state.db.job(job_id)["status"] == "failed"


def test_a_file_over_one_hosts_limit_skips_only_that_host(wired, mock):
    wired.settings.set("byse_max_mb", "1")
    media_id = wired.db.add_media(page_url=f"{mock.url}/site/media/1", title="Big clip")
    path = wired.home / "big.mp4"
    path.write_bytes(b"0" * (2 * 1024 * 1024))
    wired.db.update_media(media_id, local_path=str(path), status="downloaded")
    wired.pipeline.queue_uploads(media_id)

    drain(wired.pipeline)

    rows = wired.db.hosts_for(media_id)
    assert rows["byse"]["status"] == "skipped"
    assert "limit" in rows["byse"]["error"]
    assert rows["streamtape"]["status"] == "uploaded"
    assert rows["upvid"]["status"] == "uploaded"
    assert wired.db.media(media_id)["status"] in ("uploaded", "purged")


def test_a_trailer_is_not_uploaded_as_the_video(wired, mock):
    """A clip shorter than the floor is a preview, and the hosters stay clean."""
    wired.settings.set_many({"min_upload_seconds": 120, "min_upload_mb": 0})
    crawl(wired, mock)
    wired.maintenance.refill_downloads()
    drain(wired.pipeline)

    counts = wired.db.media_counts()
    assert counts.get("uploaded", 0) == 0
    assert counts.get("invalid", 0) == 2
    assert wired.db.job_counts()["upload"]["done"] == 0
    reasons = [row["error"] for row in wired.db.query("SELECT error FROM media WHERE status = 'invalid'")]
    assert all("preview" in (reason or "") for reason in reasons)


def test_the_same_film_on_a_second_site_is_not_uploaded_twice(wired, mock):
    """Two rows, same runtime and bytes: one uploads, the twin is retired."""
    crawl(wired, mock)
    wired.maintenance.refill_downloads()
    drain(wired.pipeline)
    stored = wired.db.one("SELECT id, duration, size FROM media WHERE status = 'uploaded' ORDER BY id")
    assert stored and stored["duration"] and stored["size"]

    twin = wired.db.add_media(f"{mock.url}/site/v/other", title="the same film again")
    found = wired.db.find_content_duplicate(int(twin), float(stored["duration"]), int(stored["size"]))
    assert found and int(found["id"]) == int(stored["id"])
    # A different runtime is a different film, however similar the bytes are.
    assert wired.db.find_content_duplicate(int(twin), float(stored["duration"]) + 60, int(stored["size"])) is None


def test_a_mirror_rebuild_runs_once_then_gives_up(wired, mock, monkeypatch):
    """A purged file is fetched back once, not on every repair pass."""
    monkeypatch.setattr(hosts, "mirror_sources", lambda *a, **k: ["https://cdn.example/a.mp4"])
    monkeypatch.setattr(hosts, "pull_sources", lambda *a, **k: [])

    media_id = wired.db.add_media(page_url=f"{mock.url}/site/media/9", title="Old clip")
    wired.db.set_host(media_id, "doodstream", remote_id="d1", url="https://dood.example/e/d1", status="uploaded")
    wired.db.set_status(media_id, "purged")
    wired.pipeline.queue_uploads(media_id, only=["byse"])

    upload = wired.db.claim_job("upload", "sandbox")
    assert wired.pipeline.run_upload_job(upload) == "deferred"
    rebuilt = wired.db.one(
        "SELECT id FROM jobs WHERE kind = 'download' AND media_id = ? AND payload LIKE '%repair%' "
        "AND status IN ('queued', 'running')",
        (media_id,),
    )
    assert rebuilt

    # The rebuild itself fails, so the waiting upload must stop asking for it.
    wired.db.job_fail(int(rebuilt["id"]), "preview only", retry=False)
    wired.db.execute("UPDATE jobs SET run_after = '' WHERE kind = 'upload' AND status = 'queued'")
    retry = wired.db.claim_job("upload", "sandbox")
    while retry and int(retry["id"]) != int(upload["id"]):
        retry = wired.db.claim_job("upload", "sandbox")
    if retry:
        assert wired.pipeline.run_upload_job(retry) == "failed"
    assert wired.db.hosts_for(media_id)["byse"]["status"] == "failed"


def test_a_repair_download_never_retires_a_live_row(wired, mock):
    """The row already plays, so a preview found by a repair must not retire it."""
    wired.settings.set_many({"min_upload_seconds": 120, "min_upload_mb": 0})
    crawl(wired, mock)
    wired.maintenance.refill_downloads()
    job = wired.db.claim_job("download", "sandbox")
    media_id = int(job["media_id"])
    wired.db.execute(
        "UPDATE jobs SET payload = ? WHERE id = ?",
        (json.dumps({"host": "byse", "reason": "repair"}), job["id"]),
    )
    wired.db.set_host(media_id, "doodstream", remote_id="d1", url="https://dood.example/e/d1", status="uploaded")
    wired.db.set_status(media_id, "purged")

    assert wired.pipeline.run_download_job(wired.db.job(int(job["id"]))) == "invalid"

    assert wired.db.media(media_id)["status"] == "purged"
    assert wired.db.hosts_for(media_id)["byse"]["status"] == "failed"


def test_a_short_pornhub_clip_is_dropped_before_it_is_uploaded(wired, mock, monkeypatch):
    """The rule is cheaper at download time than a takedown after four uploads."""
    from onionvault.download import DownloadResult

    media_id = wired.db.add_media(
        page_url="https://www.pornhub.com/view_video.php?viewkey=short",
        title="Poolside Photoshoot",
        stream_url=f"{mock.url}/files/clip.mp4",
    )
    wired.db.set_status(media_id, "pending")
    target = wired.storage.media_dir / f"{media_id:06d}__clip.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(MP4_BYTES)

    monkeypatch.setattr(
        wired.pipeline.downloader,
        "download",
        lambda media, **kwargs: DownloadResult(path=target, size=len(MP4_BYTES), duration=42.0),
    )
    wired.db.enqueue("download", media_id, {})
    job = wired.db.claim_job("download", "sandbox", local_only=True)
    status = wired.pipeline.run_download_job(job)

    assert status == "invalid"
    row = wired.db.media(media_id)
    assert row["status"] == "invalid"
    assert "trailer" in row["error"]
    assert not target.exists()
    assert wired.db.job_counts()["upload"]["done"] == 0


def test_an_upload_that_lands_after_a_takedown_is_dropped(wired, mock):
    """Curation runs while uploads are in flight; a late copy must not go live."""
    crawl(wired, mock)
    wired.maintenance.refill_downloads()
    job = wired.db.claim_job("download", "sandbox", local_only=True)
    wired.pipeline.run_download_job(job)
    media_id = int(job["media_id"])

    wired.db.set_status(media_id, "rejected", "curation removed it")
    upload = wired.db.claim_job("upload", "sandbox", local_only=True)
    host = json.loads(upload["payload"])["host"]
    status = wired.pipeline.run_upload_job(upload)

    assert status in ("done", "skipped")
    assert wired.db.media(media_id)["status"] == "rejected"
    row = wired.db.hosts_for(media_id).get(host) or {}
    assert row.get("status") != "uploaded", "the late copy was recorded as a live mirror"
    assert not row.get("remote_id")
    dropped = [r for r in mock.log if r["path"].endswith("/file/delete") and r["query"].get("file") == "st1"]
    assert dropped, "the copy stayed on the hoster"


def test_a_remote_worker_copy_landing_after_a_takedown_is_dropped(wired, mock):
    """The VPS uploads straight to the hosters, so its report needs the same guard."""
    from fastapi.testclient import TestClient

    from onionvault.api import create_app

    crawl(wired, mock)
    wired.maintenance.refill_downloads()

    with TestClient(create_app(wired)) as client:
        job = client.post(
            "/api/worker/claim",
            json={"node": "vps-b"},
            headers={"x-worker-token": wired.worker_token},
        ).json()["job"]
        media_id = int(wired.db.job(job["id"])["media_id"])
        wired.db.set_status(media_id, "rejected", "curation removed it")

        response = client.post(
            "/api/worker/remote-complete",
            json={
                "job_id": job["id"],
                "lease_id": job["lease_id"],
                "node": "vps-b",
                "size": 4096,
                "duration": 12,
                "hosts": {"doodstream": {"remote_id": "d9", "url": "https://dood.example/e/d9"}},
            },
            headers={"x-worker-token": wired.worker_token},
        )

        assert response.status_code == 200, response.text
        assert response.json()["rejected"] is True

    assert wired.db.media(media_id)["status"] == "rejected"
    row = wired.db.hosts_for(media_id).get("doodstream") or {}
    assert row.get("status") == "skipped" and not row.get("remote_id")
    assert [r for r in mock.log if r["path"].endswith("/dood/file/delete") and r["query"].get("file_code") == "d9"]
