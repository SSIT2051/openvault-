from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from onionvault.api import create_app

from .helpers import MP4_BYTES, MockHTTP, hoster_settings, install_site


@pytest.fixture()
def mock():
    server = MockHTTP()
    server.site_root = install_site(server)  # type: ignore[attr-defined]
    yield server
    server.close()


@pytest.fixture()
def anon(state):
    with TestClient(create_app(state)) as client:
        yield client


@pytest.fixture()
def admin(state, anon):
    response = anon.post("/api/login", json={"username": "admin", "password": "secret123"})
    assert response.status_code == 200
    return anon


def _published(state, mock, count=2):
    ids = []
    for index in range(1, count + 1):
        media_id = state.db.add_media(
            f"{mock.url}/site/v/{index}",
            title=f"Video {index}",
            tags="action,hd",
        )
        state.db.update_media(
            media_id,
            size=len(MP4_BYTES),
            duration=30 + index,
            thumb_url=f"{mock.url}/thumb/{index}.jpg",
            created_at=f"2026-01-0{index}T00:00:00+00:00",
        )
        state.db.set_host(
            media_id,
            "doodstream",
            remote_id=f"d{index}",
            url=f"https://doodstream.com/e/d{index}",
            embed=f"https://doodstream.com/e/d{index}",
        )
        state.db.set_host(
            media_id,
            "streamtape",
            remote_id=f"s{index}",
            url=f"https://streamtape.com/v/s{index}/clip.mp4",
            embed=f"https://streamtape.com/e/s{index}",
        )
        state.db.set_host(
            media_id,
            "byse",
            remote_id=f"b{index}",
            url=f"https://byse.example/e/b{index}",
            embed=f"https://byse.example/e/b{index}",
        )
        state.db.set_status(media_id, "uploaded")
        ids.append(media_id)
    return ids


def test_health_is_public(anon):
    body = anon.get("/api/health").json()
    assert body["ok"] is True
    assert body["version"]


def test_private_routes_require_auth(anon):
    assert anon.get("/api/status").status_code == 401
    assert anon.get("/api/settings").status_code == 401
    assert anon.get("/api/media").status_code == 401
    assert anon.get("/api/queue").status_code == 401
    assert anon.post("/api/hosts/audit").status_code == 401


def test_login_page_and_dashboard_redirect(anon):
    page = anon.get("/login")
    assert page.status_code == 200 and "OnionVault" in page.text
    dash = anon.get("/dashboard", follow_redirects=False)
    assert dash.status_code == 303
    assert dash.headers["location"] == "/login"


def test_login_rejects_bad_password(anon):
    response = anon.post("/api/login", json={"username": "admin", "password": "nope"})
    assert response.status_code == 401
    assert "ov_session" not in response.cookies


def test_dashboard_serves_spa_when_logged_in(admin):
    page = admin.get("/dashboard")
    assert page.status_code == 200
    assert "OnionVault" in page.text
    assert "/static/app.js" in page.text


def test_status_reports_state(admin, state):
    body = admin.get("/api/status").json()
    assert body["user"] == "admin"
    assert body["pipeline"]["running"] is False
    assert body["pipeline"]["upload_blocked"] == "no hoster configured"
    assert "storage" in body["pipeline"]
    assert body["media"]["total"] == 0
    assert body["cloud"]["turso"]["ok"] is False


def test_settings_roundtrip_masks_secrets(admin, state):
    state.settings.set("doodstream_key", "super-secret")
    body = admin.get("/api/settings").json()
    assert body["settings"]["doodstream_key"] == "***"
    assert body["settings"]["site_name"] == "OnionVault"
    assert "streamtape_login" in body["secrets"]

    updated = admin.put(
        "/api/settings",
        json={"settings": {"site_name": "Vault", "doodstream_key": "***", "crawl_workers": 1}},
    )
    assert updated.status_code == 200
    assert state.settings.str("site_name") == "Vault"
    assert state.settings.str("doodstream_key") == "super-secret"
    assert state.settings.int("crawl_workers") == 1


def test_sites_crud_and_adapters(admin, state, mock):
    adapters = admin.get("/api/adapters").json()["adapters"]
    assert {"generic", "sitemap", "wordpress", "html-list", "xfile", "ytdlp"} <= {
        item["key"] for item in adapters
    }

    created = admin.post(
        "/api/sites",
        json={"url": f"{mock.url}/site/", "adapter": "generic", "depth": 1, "max_pages": 5},
    )
    assert created.status_code == 200
    site_id = created.json()["id"]
    assert created.json()["adapter"] == "generic"

    listed = admin.get("/api/sites").json()["sites"]
    assert [item["id"] for item in listed] == [site_id]
    assert listed[0]["media_count"] == 0

    patched = admin.patch(f"/api/sites/{site_id}", json={"enabled": False})
    assert patched.status_code == 200
    assert state.db.site(site_id)["enabled"] == 0

    deleted = admin.delete(f"/api/sites/{site_id}")
    assert deleted.status_code == 200
    assert admin.get("/api/sites").json()["sites"] == []


def test_crawl_endpoint_runs_site(admin, state, mock):
    state.settings.set("crawl_delay_seconds", 0)
    site_id = admin.post(
        "/api/sites", json={"url": f"{mock.url}/site/", "adapter": "generic", "max_pages": 5}
    ).json()["id"]

    response = admin.post(f"/api/sites/{site_id}/crawl", params={"wait": True})
    assert response.status_code == 200
    body = response.json()
    assert body["result"]["new_media"] == 2
    assert state.db.media_total() == 2


def test_media_actions_and_queue(admin, state, mock, tmp_path):
    media_id = _published(state, mock, 1)[0]
    path = state.storage.path_for(state.db.media(media_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MP4_BYTES)
    state.db.update_media(media_id, local_path=str(path), size=len(MP4_BYTES), status="downloaded")

    listing = admin.get("/api/media", params={"q": "Video"}).json()
    assert listing["total"] == 1
    assert listing["media"][0]["mirrors"]["doodstream"] is True
    assert listing["counts"]["downloaded"] == 1

    queue = admin.get("/api/queue").json()
    assert "jobs" in queue and "running" in queue and "pending_media" in queue

    mirrored = admin.post(f"/api/media/{media_id}/mirror", json={})
    assert mirrored.status_code == 200

    purged = admin.post(f"/api/media/{media_id}/purge")
    assert purged.status_code == 200
    assert not path.exists()

    cleared = admin.post("/api/queue/clear")
    assert cleared.status_code == 200
    assert state.db.job_counts()["download"]["queued"] == 0


def test_events_endpoint(admin, state):
    state.db.event("test", "hello")
    items = admin.get("/api/events", params={"limit": 5}).json()["events"]
    assert items[0]["message"] == "hello"


def test_hosts_endpoints(admin, state, mock):
    state.settings.set_many(hoster_settings(mock))
    body = admin.get("/api/hosts").json()
    assert body["mirrors"] == ["doodstream", "streamtape", "byse"]
    assert {"doodstream", "streamtape", "byse"} <= set(body["configured"])
    assert body["hosts"]["doodstream"]["label"]
    assert body["paused"]["doodstream"] in {"", None}

    audit = admin.post("/api/hosts/audit").json()["audit"]
    assert audit["doodstream"]["ok"] is True

    resumed = admin.post("/api/hosts/doodstream/resume")
    assert resumed.status_code == 200

    repair = admin.post("/api/hosts/repair", json={"force": True})
    assert repair.status_code == 200


def test_pipeline_actions(admin, state):
    state.settings.set("local_workers_enabled", False)
    for action in ("start", "stop", "restart"):
        response = admin.post(f"/api/pipeline/{action}")
        assert response.status_code in {200, 409}


def test_the_ranked_feed_puts_pictures_first(anon, state, mock):
    """The home page draws its hero from this feed, so a row without a picture
    must not outrank one with a picture and a mirror on two hosters."""
    plain = state.db.add_media("https://site/v/plain")
    state.db.set_host(plain, "doodstream", remote_id="d1", url="https://dood.example/e/d1")
    state.db.set_status(plain, "uploaded")
    pictured = state.db.add_media("https://site/v/pictured")
    state.db.set_host(pictured, "streamtape", remote_id="s1", url="https://s.example/e/s1")
    state.db.set_host(pictured, "byse", remote_id="b1", url="https://b.example/e/b1")
    state.db.update_media(pictured, thumb_url="https://img.example/1.jpg")
    state.db.set_status(pictured, "uploaded")

    body = anon.get("/api/public/catalog", params={"sort": "top", "limit": 2}).json()
    assert body["sort"] == "top"
    assert [item["id"] for item in body["items"]][0] == pictured


def test_cloud_endpoints_require_config(admin, state):
    assert admin.get("/api/cloud/status").json()["turso"]["ok"] is False
    assert admin.post("/api/cloud/sync").status_code == 400
    assert admin.post("/api/cloud/bootstrap", json={"source": "turso"}).status_code == 400


def test_public_catalog_filters_and_item(anon, state, mock):
    ids = _published(state, mock, 2)

    body = anon.get("/api/public/catalog", params={"limit": 1, "page": 1}).json()
    assert body["total"] == 2 and body["pages"] == 2
    assert body["sort"] == "latest"
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["id"] == ids[1]
    for key in ("hd1_embed", "hd2_embed", "hd2_stream", "hd3_embed", "backup_embed", "thumb"):
        assert key in item

    item = anon.get(f"/api/public/catalog/{ids[0]}").json()["item"]
    assert item["title"] == "Video 1"
    assert item["hd1_open"] == f"/api/public/embed/{ids[0]}/1"
    assert item["hd3_stream"] == ""
    assert item["backup_stream"] == ""

    tagged = anon.get("/api/public/catalog", params={"tag": "action"}).json()
    assert tagged["total"] == 2

    missing = anon.get("/api/public/catalog", params={"q": "zzz"}).json()
    assert missing["total"] == 0

    meta = anon.get("/api/public/catalog/meta").json()
    assert meta["total"] == 2
    assert any(tag["tag"] == "action" for tag in meta["tags"])

    assert anon.get("/api/public/catalog/999999").status_code == 404
    public_status = anon.get("/api/public/status").json()
    assert public_status["media"]["total"] == 2
    assert public_status["remote"]["hd1"] == 2


def test_public_embed_and_stream(anon, state, mock):
    media_id = _published(state, mock, 1)[0]

    redirect = anon.get(f"/api/public/embed/{media_id}/1", follow_redirects=False)
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "https://doodstream.com/e/d1"

    redirect = anon.get(f"/api/public/embed/{media_id}/2", follow_redirects=False)
    assert redirect.headers["location"] == "https://streamtape.com/e/s1"

    assert anon.get(f"/api/public/embed/{media_id}/3", follow_redirects=False).headers["location"] == (
        "https://byse.example/e/b1"
    )

    stream = anon.get(f"/api/public/stream/{media_id}", follow_redirects=False)
    assert stream.status_code == 302
    assert stream.headers["location"].startswith("https://streamtape.com/v/")

    state.db.update_media(media_id, url="https://cdn.example/1.m3u8")
    stream = anon.get(f"/api/public/stream/{media_id}", follow_redirects=False)
    assert stream.headers["location"] == "https://cdn.example/1.m3u8"

    assert anon.get("/api/public/upvid/999999", follow_redirects=False).status_code == 404
    assert anon.get("/api/public/thumb/999999").status_code == 404


def test_robots_txt(anon):
    body = anon.get("/robots.txt").text
    assert "User-agent: *" in body


def test_worker_endpoints_require_token(anon, state):
    assert anon.get("/api/health").status_code == 200
    assert anon.post("/api/worker/heartbeat", json={"job_id": 1}).status_code == 401
    payload = anon.post(
        "/api/worker/heartbeat",
        json={"job_id": 1, "lease_id": "x"},
        headers={"x-worker-token": state.worker_token},
    ).json()
    assert payload == {"ok": True}

    defer = anon.post(
        "/api/worker/defer",
        json={"job_id": 1, "reason": "busy"},
        headers={"x-worker-token": state.worker_token},
    )
    assert defer.status_code == 200
    fail = anon.post(
        "/api/worker/fail",
        json={"job_id": 1, "error": "boom"},
        headers={"x-worker-token": state.worker_token},
    )
    assert fail.status_code == 200


def test_login_sets_hardened_cookie(anon):
    response = anon.post("/api/login", json={"username": "admin", "password": "secret123"})
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie or "samesite=lax" in cookie.lower()


def test_retry_failed_requeues_only_the_named_site(admin, state):
    broken = state.db.add_media("https://91porna.com/view/1", title="a")
    other = state.db.add_media("https://jav.guru/1", title="b")
    for media_id in (broken, other):
        state.db.set_status(media_id, "failed", "old bug")

    response = admin.post("/api/maintenance/retry-failed", json={"site": "91porna", "limit": 10})

    assert response.status_code == 200 and response.json()["requeued"] == 1
    assert state.db.media(broken)["status"] == "pending"
    assert state.db.media(other)["status"] == "failed"


def test_a_node_asks_the_plane_for_stream_links(anon, state):
    """The compiled worker speaks yt-dlp only, so jav.guru rows need this."""
    media_id = state.db.add_media("https://jav.guru/1093471/aczd-210/", title="ACZD-210")

    def fake_resolve(media):
        return {
            "stream_url": "https://cdn.example.com/hls2/01/15356/x_240p.m3u8",
            "candidates": [
                "https://cdn.example.com/hls2/01/15356/x_240p.m3u8",
                "https://cdn.example.com/hls2/01/15356/x_,l,n,h,.urlset/master.m3u8",
            ],
            "referer": media["page_url"],
            "duration": 5400.0,
        }

    state.pipeline.downloader.resolve = fake_resolve
    payload = anon.post(
        "/api/worker/resolve",
        json={"media_id": media_id},
        headers={"x-worker-token": state.worker_token},
    ).json()

    assert payload["ok"] is True
    assert payload["referer"] == "https://jav.guru/1093471/aczd-210/"
    assert any("master.m3u8" in url for url in payload["candidates"])

    missing = anon.post(
        "/api/worker/resolve",
        json={"media_id": 999999},
        headers={"x-worker-token": state.worker_token},
    )
    assert missing.status_code == 404


def test_a_retired_node_can_be_forgotten(admin, state):
    """Dead machines would otherwise sit in the worker list forever."""
    state.db.execute(
        "INSERT OR REPLACE INTO nodes (name, kind, last_seen, detail) VALUES (?, ?, ?, ?)",
        ("old-box", "worker", "2020-01-01T00:00:00+00:00", "{}"),
    )
    client = admin
    rows = {row["name"]: row for row in client.get("/api/nodes").json()["nodes"]}
    assert rows["old-box"]["state"] == "offline"

    assert client.delete("/api/nodes/old-box").json()["ok"] is True
    remaining = {row["name"] for row in client.get("/api/nodes").json()["nodes"]}
    assert "old-box" not in remaining


def test_status_names_the_tools_the_pipeline_shells_out_to(admin):
    tools = admin.get("/api/status").json()["tools"]
    assert set(tools) == {"ffmpeg", "ffprobe", "yt-dlp"}


def test_node_impersonation_failure_pins_the_job_to_the_sandbox(anon, state):
    site = state.db.add_site("https://hard.example/", adapter="html-list", depth=1, max_pages=2)
    state.db.add_media("https://hard.example/v/1", site_id=site, title="needs a browser")
    state.db.queue_downloads(2)
    job = state.db.claim_job("download", "vps-eeee")
    assert job is not None

    answer = anon.post(
        "/api/worker/fail",
        json={
            "job_id": job["id"],
            "error": "yt-dlp: exit status 1: no impersonate target is available",
        },
        headers={"x-worker-token": state.worker_token},
    )
    assert answer.json()["status"] == "queued"
    row = state.db.job(int(job["id"]))
    assert row["status"] == "queued"
    assert row["attempts"] == 0
    assert '"local_only"' in row["payload"]
    assert state.db.claim_job("download", "vps-eeee") is None


def test_node_connection_reset_does_not_spend_an_attempt(anon, state):
    site = state.db.add_site("https://soft.example/", adapter="html-list", depth=1, max_pages=2)
    state.db.add_media("https://soft.example/v/1", site_id=site, title="flaky host")
    state.db.queue_downloads(2)
    job = state.db.claim_job("download", "vps-eeee")

    anon.post(
        "/api/worker/fail",
        json={"job_id": job["id"], "error": "Put \"https://upload.x/up/part\": connection reset by peer"},
        headers={"x-worker-token": state.worker_token},
    )
    row = state.db.job(int(job["id"]))
    assert row["status"] == "queued"
    assert row["attempts"] == 0


def test_the_player_streams_the_file_without_loading_the_hoster_page(state, anon, mock):
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media(f"{mock.url}/site/v/7", title="Proxied Clip")
    state.db.update_media(media_id, size=len(MP4_BYTES), duration=42)
    state.db.set_host(
        media_id,
        "streamtape",
        remote_id="stproxied",
        url=f"{mock.url}/streamtape/e/stproxied",
        embed=f"{mock.url}/streamtape/e/stproxied",
    )
    state.db.set_status(media_id, "uploaded")

    answer = anon.get(f"/api/public/play/{media_id}/2")

    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("video/mp4")
    assert answer.content[:8] == MP4_BYTES[:8]
    # the bytes came straight from the file, never from a player page
    assert not [entry for entry in mock.log if "/e/stproxied" in entry["path"]]


def test_a_copy_without_a_direct_link_answers_409(state, anon):
    media_id = state.db.add_media("https://site/v/8", title="Embed Only")
    state.db.set_host(
        media_id, "byse", remote_id="byseembed", url="https://byse.example/d/x", embed="https://byse.example/e/x"
    )
    state.db.set_status(media_id, "uploaded")
    assert anon.get(f"/api/public/play/{media_id}/3").status_code == 409


def test_the_public_status_hides_queue_failures(state, anon):
    media_id = state.db.add_media("https://site/v/9", title="Broken Clip")
    job_id = state.db.enqueue("upload", media_id, {})
    state.db.job_fail(job_id, "hoster said no", retry=False)

    body = anon.get("/api/public/status").json()

    assert "failed" not in str(body)
    assert "storage" not in body["pipeline"]
    assert "used_bytes" not in str(body)
    assert "total" in body["media"]
    assert set(body["queues"]) == {"download", "upload", "crawl"}


def _proxied(state, mock, remote_id: str) -> int:
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media(f"{mock.url}/site/v/{remote_id}", title=f"Clip {remote_id}")
    state.db.update_media(media_id, size=len(MP4_BYTES), duration=42)
    state.db.set_host(media_id, "streamtape", remote_id=remote_id, url=f"{mock.url}/e/{remote_id}")
    state.db.set_status(media_id, "uploaded")
    return media_id


def test_a_seek_past_the_end_stays_a_416(state, anon, mock):
    media_id = _proxied(state, mock, "st416")
    mock.route("GET", "/media/restored.mp4", lambda req: (416, b"", {"Content-Range": "bytes */100"}))

    answer = anon.get(f"/api/public/play/{media_id}/2", headers={"Range": "bytes=999999-"})

    assert answer.status_code == 416


def test_a_link_the_hoster_retired_is_not_reused(state, anon, mock):
    from onionvault import api as api_mod

    media_id = _proxied(state, mock, "stdead")
    mock.route("GET", "/media/restored.mp4", lambda req: (404, b"", {}))

    assert anon.get(f"/api/public/play/{media_id}/2").status_code == 502
    assert ("streamtape", "stdead") not in api_mod._play_links

    before = len([entry for entry in mock.log if entry["path"].endswith("/st/file/dlticket")])
    assert anon.get(f"/api/public/play/{media_id}/2").status_code == 502
    after = len([entry for entry in mock.log if entry["path"].endswith("/st/file/dlticket")])
    assert after > before, "the second attempt resolves the link again"


def test_the_number_of_proxied_streams_is_capped(state, anon, mock):
    from onionvault import api as api_mod

    media_id = _proxied(state, mock, "stbusy")
    held = []
    try:
        for _ in range(api_mod.MAX_PLAY_STREAMS):
            assert api_mod._play_slots.acquire(blocking=False)
            held.append(True)
        assert anon.get(f"/api/public/play/{media_id}/2").status_code == 503
    finally:
        for _ in held:
            api_mod._play_slots.release()
    assert anon.get(f"/api/public/play/{media_id}/2").status_code == 200


def test_a_thumb_is_only_served_for_a_published_row(state, anon):
    from pathlib import Path
    pending = state.db.add_media("https://site/v/thumb-pending", title="Not Yet")
    state.db.update_media(pending, thumb_url="https://cdn.example/t.jpg")

    assert anon.get(f"/api/public/thumb/{pending}").status_code == 404

    state.db.set_host(pending, "streamtape", remote_id="st-thumb")
    state.db.set_status(pending, "uploaded")
    cache = Path(state.home) / "thumbs" / f"{pending}.jpg"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(b"\xff\xd8\xff\xd9")

    answer = anon.get(f"/api/public/thumb/{pending}")

    assert answer.status_code == 200
    assert "immutable" in answer.headers["cache-control"]


def test_the_doctor_report_is_private_and_reads_the_last_check(admin, state):
    assert admin.get("/api/doctor").status_code == 404  # nothing recorded yet

    Path(state.home, "doctor.json").write_text(
        json.dumps({
            "at": "2026-12-27T12:00:00Z",
            "level": "warn",
            "findings": [{"level": "warn", "code": "disk", "message": "2 GB free"}],
            "actions": ["trimmed server.log"],
        })
    )
    Path(state.home, "doctor.log").write_text("2026-12-27T12:00:00Z WARN 2 GB free\n")

    report = admin.get("/api/doctor")
    assert report.status_code == 200
    assert report.json()["level"] == "warn"
    assert report.json()["log"] == ["2026-12-27T12:00:00Z WARN 2 GB free"]


def test_the_doctor_report_is_not_public(anon):
    assert anon.get("/api/doctor").status_code == 401
