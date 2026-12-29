from __future__ import annotations

import json
import threading
import time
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
        state.db.set_host(
            media_id,
            "upvid",
            remote_id=f"uv{index}",
            url=f"https://upvid.example/media/uv{index}.mp4",
            embed=f"https://upvid.example/media/uv{index}.mp4",
            thumb=f"https://upvid.example/t/uv{index}.webp",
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


def test_login_locks_out_after_repeated_failures(anon, state):
    """The form is a public door, so guesses may not run at hashing speed."""
    for _ in range(state.settings.int("login_max_failures")):
        assert anon.post("/api/login", json={"username": "admin", "password": "nope"}).status_code == 401

    blocked = anon.post("/api/login", json={"username": "admin", "password": "secret123"})
    assert blocked.status_code == 429, "the right password must not get in while locked out"
    assert int(blocked.headers["Retry-After"]) > 0
    assert "ov_session" not in blocked.cookies
    assert any("locked out" in event["message"] for event in state.db.events(limit=5))

    # The address is locked out too, so spraying usernames from one box does not
    # reset the count, and a good login clears both buckets.
    assert state.auth.locked_for("ip:testclient") > 0
    state.auth.note_success("user:admin", "ip:testclient")
    assert anon.post("/api/login", json={"username": "admin", "password": "secret123"}).status_code == 200


def test_a_successful_login_clears_the_failure_count(anon, state):
    state.auth.note_failure("user:admin")
    assert state.auth.locked_for("user:admin") == 0
    state.auth.note_success("user:admin")
    assert state.auth._failures.get("user:admin") is None


def test_dashboard_serves_spa_when_logged_in(admin):
    page = admin.get("/dashboard")
    assert page.status_code == 200
    assert "OnionVault" in page.text
    assert "/static/app.js" in page.text


def test_status_reports_state(admin, state):
    body = admin.get("/api/status").json()
    assert body["user"] == "admin"
    assert body["pipeline"]["running"] is False
    # Nothing is configured on a fresh state, so uploads wait for a key.
    assert body["pipeline"]["upload_blocked"] == "no hoster configured"
    assert "storage" in body["pipeline"]
    assert body["media"]["total"] == 0
    assert body["cloud"]["turso"]["ok"] is False


def test_repair_presets_are_listed_and_runnable(admin):
    body = admin.get("/api/pipeline/presets").json()
    assert [preset["id"] for preset in body["presets"]][:2] == ["resume", "retry_failed"]
    assert body["report"] == {}

    ran = admin.post("/api/pipeline/presets/resume")
    assert ran.status_code == 200
    assert ran.json()["ok"] is True

    assert admin.post("/api/pipeline/presets/nope").status_code == 400


def test_the_report_endpoint_writes_one_on_demand(admin, state):
    response = admin.post("/api/pipeline/report")
    assert response.status_code == 200
    body = admin.get("/api/pipeline/presets").json()
    assert body["report"]["summary"], "the report is readable right after it is written"
    assert body["report"]["source"] == "numbers"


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
    # Priority order: the cleanest player first, Doodstream only as a fallback.
    assert body["mirrors"] == ["streamtape", "byse", "upvid"]
    assert body["fallback"] == ["doodstream"]
    assert {"doodstream", "streamtape", "byse", "upvid"} <= set(body["configured"])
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


def test_public_catalog_speaks_canonical_tags(anon, state, mock):
    """Cards show one word per idea, and never a view count."""
    ids = _published(state, mock, 2)
    state.db.update_media(ids[0], tags="jav,big-tits")

    body = anon.get("/api/public/catalog", params={"limit": 2}).json()
    items = {item["id"]: item for item in body["items"]}
    assert items[ids[0]]["tags"] == ["Japanese", "Big Tits"]
    assert items[ids[1]]["tags"] == ["Action", "HD"]
    assert "views" not in items[ids[1]]

    # The site filters on the canonical tag, never on the source spelling.
    assert anon.get("/api/public/catalog", params={"tag": "Japanese"}).json()["total"] == 1
    assert anon.get("/api/public/catalog", params={"tag": "jav"}).json()["total"] == 0


def test_related_videos_share_canonical_tags(anon, state, mock):
    ids = _published(state, mock, 3)
    state.db.update_media(ids[2], tags="jav")

    body = anon.get(f"/api/public/catalog/{ids[0]}/related").json()
    assert body["id"] == ids[0]
    got = [row["id"] for row in body["items"]]
    assert ids[0] not in got, "a video is not related to itself"
    assert ids[1] in got
    assert ids[2] not in got, "no shared tag, no relation"

    assert anon.get("/api/public/catalog/999999/related").json()["items"] == []


def test_tags_backfill_fills_old_rows(state):
    media_id = state.db.add_media("https://site/v/legacy", title="STARS-923 4K")
    state.db.execute("UPDATE media SET tags_canon = '' WHERE id = ?", (media_id,))
    assert state.db.ensure_tags() >= 1
    row = state.db.media(media_id)
    assert row["tags_canon"] == '["Japanese", "JAV", "4K"]'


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
    for key in ("hd1_embed", "hd2_embed", "hd3_embed", "hd4_embed", "thumb"):
        assert key in item

    item = anon.get(f"/api/public/catalog/{ids[0]}").json()["item"]
    assert item["title"] == "Video 1"
    # HD1 Streamtape, HD2 Byse, HD3 UpVid, HD4 Doodstream: one page per slot.
    assert item["hd1_open"] == f"/api/public/embed/{ids[0]}/1"
    assert item["hd1_type"] == "iframe"
    assert item["hd4_open"] == f"/api/public/embed/{ids[0]}/4"
    assert item["hd3_type"] == "video", "UpVid plays its CDN mp4 in a video element"

    tagged = anon.get("/api/public/catalog", params={"tag": "action"}).json()
    assert tagged["total"] == 2

    missing = anon.get("/api/public/catalog", params={"q": "zzz"}).json()
    assert missing["total"] == 0

    meta = anon.get("/api/public/catalog/meta").json()
    assert meta["total"] == 2
    assert any(tag["tag"] == "Action" for tag in meta["tags"]), "tags are canonical"

    assert anon.get("/api/public/catalog/999999").status_code == 404
    public_status = anon.get("/api/public/status").json()
    assert public_status["media"]["total"] == 2
    assert public_status["remote"]["hd1"] == 2


def test_public_embed_and_stream(anon, state, mock):
    media_id = _published(state, mock, 1)[0]

    redirect = anon.get(f"/api/public/embed/{media_id}/1", follow_redirects=False)
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "https://streamtape.com/e/s1"

    redirect = anon.get(f"/api/public/embed/{media_id}/2", follow_redirects=False)
    assert redirect.headers["location"] == "https://byse.example/e/b1"

    assert anon.get(f"/api/public/embed/{media_id}/3", follow_redirects=False).headers["location"] == (
        "https://upvid.example/media/uv1.mp4"
    )
    assert anon.get(f"/api/public/embed/{media_id}/4", follow_redirects=False).headers["location"] == (
        "https://doodstream.com/e/d1"
    )
    # Slot 5 was AnonMP4 before the retirement and now follows Doodstream: an
    # old link must keep playing, and AnonMP4 rows can never play again.
    assert anon.get(f"/api/public/embed/{media_id}/5", follow_redirects=False).headers["location"] == (
        "https://doodstream.com/e/d1"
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


def test_a_slow_resolve_leaves_the_api_answering(anon, state, monkeypatch):
    """A resolve blocks on curl; on the event loop it froze every other request."""
    media_id = state.db.add_media("https://site.example/v/slow")
    started = threading.Event()

    def slow_resolve(media):
        started.set()
        time.sleep(2.0)
        return {"stream_url": "https://cdn.example/a.m3u8"}

    monkeypatch.setattr(state.pipeline.downloader, "resolve", slow_resolve)
    answer: dict = {}

    def ask():
        answer["resolve"] = anon.post(
            "/api/worker/resolve",
            json={"media_id": media_id},
            headers={"x-worker-token": state.worker_token},
        )

    worker = threading.Thread(target=ask)
    worker.start()
    assert started.wait(5.0), "the resolve never started"

    began = time.monotonic()
    health = anon.get("/api/health")
    elapsed = time.monotonic() - began
    worker.join(timeout=10)

    assert health.status_code == 200
    assert elapsed < 1.5, f"health waited {elapsed:.2f}s behind a resolve"
    assert answer["resolve"].status_code == 200
    assert answer["resolve"].json()["stream_url"].endswith(".m3u8")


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


def test_a_node_that_ran_out_of_memory_pins_the_job_to_the_sandbox(anon, state):
    site = state.db.add_site("https://big.example/", adapter="html-list", depth=1, max_pages=2)
    state.db.add_media("https://big.example/v/1", site_id=site, title="a 2.7 GB file")
    state.db.queue_downloads(2)
    job = state.db.claim_job("download", "vps-eeee")
    assert job is not None

    answer = anon.post(
        "/api/worker/fail",
        json={"job_id": job["id"], "error": "download failed: yt-dlp: signal: killed"},
        headers={"x-worker-token": state.worker_token},
    )
    assert answer.json()["status"] == "queued"
    row = state.db.job(int(job["id"]))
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






def test_the_viewer_keeps_the_hosters_own_player(state, anon, mock):
    """No proxied stream: the site hands the player over to the hoster."""
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media(f"{mock.url}/site/v/7", title="Plain Clip")
    state.db.update_media(media_id, size=len(MP4_BYTES), duration=42)
    state.db.set_host(
        media_id,
        "streamtape",
        remote_id="stplain",
        url=f"{mock.url}/streamtape/e/stplain",
        embed=f"{mock.url}/streamtape/e/stplain",
    )
    state.db.set_status(media_id, "uploaded")

    assert anon.get(f"/api/public/play/{media_id}/1").status_code == 404
    embed = anon.get(f"/api/public/embed/{media_id}/1", follow_redirects=False)
    assert embed.status_code == 302
    assert embed.headers["location"].endswith("/streamtape/e/stplain")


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


def test_a_card_picture_is_fetched_once_and_kept_for_a_year(state, anon, mock):
    """The first visitor paid for the source fetch; the next one does not."""
    media_id = state.db.add_media(f"{mock.url}/site/v/card", title="Card")
    state.db.update_media(media_id, thumb_url=f"{mock.url}/thumb/card.jpg", duration=90)
    state.db.set_host(media_id, "streamtape", remote_id="st-card")
    state.db.set_status(media_id, "uploaded")
    mock.route("GET", "/thumb/card.jpg", lambda request: (200, MP4_BYTES[:2048], {"Content-Type": "image/jpeg"}))

    first = anon.get(f"/api/public/thumb/{media_id}")
    second = anon.get(f"/api/public/thumb/{media_id}")

    assert first.status_code == 200 and second.status_code == 200
    assert first.content == second.content
    assert "max-age=31536000" in second.headers["cache-control"]
    fetches = [row for row in mock.log if row["path"].endswith("/thumb/card.jpg")]
    assert len(fetches) == 1, "the source image was fetched again"


def test_a_failed_source_picture_is_not_asked_for_again(state, anon, mock):
    media_id = state.db.add_media(f"{mock.url}/site/v/nocard", title="No card")
    state.db.update_media(media_id, thumb_url=f"{mock.url}/thumb/missing.jpg", duration=90)
    state.db.set_host(media_id, "streamtape", remote_id="st-nocard")
    state.db.set_status(media_id, "uploaded")

    for _ in range(3):
        assert anon.get(f"/api/public/thumb/{media_id}").status_code == 502
    attempts = [row for row in mock.log if row["path"].endswith("/thumb/missing.jpg")]
    assert len(attempts) == 1, "a picture that 404s was fetched on every view"


def test_an_idle_node_reports_itself(anon, state):
    """A node with nothing to claim must still look alive on the dashboard."""
    answer = anon.post(
        "/api/worker/alive",
        json={"node": "vps-idle", "version": "onionvault-worker/2"},
        headers={"x-worker-token": state.worker_token},
    )

    assert answer.status_code == 200
    node = next(n for n in state.db.query("SELECT * FROM nodes") if n["name"] == "vps-idle")
    assert node["kind"] == "worker"
    assert "onionvault-worker/2" in node["detail"]


def test_a_node_with_the_wrong_token_is_named_in_the_feed(anon, state):
    answer = anon.post(
        "/api/worker/alive",
        json={"node": "vps-wrong"},
        headers={"x-worker-token": "0" * 64, "x-worker-node": "vps-wrong"},
    )

    assert answer.status_code == 401
    events = state.db.query("SELECT message FROM events WHERE kind = 'worker'")
    assert any("vps-wrong" in row["message"] for row in events), "a rejected node left no trace"


def test_a_heartbeat_without_a_job_still_reports_the_node(anon, state):
    answer = anon.post(
        "/api/worker/heartbeat",
        json={"node": "vps-idle-heartbeat"},
        headers={"x-worker-token": state.worker_token},
    )

    assert answer.status_code == 200
    seen = [row["name"] for row in state.db.query("SELECT name FROM nodes")]
    assert "vps-idle-heartbeat" in seen


def test_a_worker_upload_is_capped_and_never_leaves_a_half_file(anon, state, monkeypatch):
    """A node's own size limit cannot be trusted, and a truncated file at the
    final path read as a finished download and went to every hoster."""
    media_id = state.db.add_media("https://site.example/v/big", title="Big")
    job_id = state.db.enqueue("download", media_id, {"host": "byse"})
    state.settings.set("max_file_gb", 1)
    monkeypatch.setattr(state.settings, "max_file_bytes", lambda: 1024)

    response = anon.post(
        "/api/worker/complete",
        data={"job_id": str(job_id), "lease_id": "", "node": "vps-test"},
        files={"file": ("big.mp4", b"x" * 4096, "video/mp4")},
        headers={"x-worker-token": state.worker_token},
    )

    assert response.status_code == 413, response.text
    assert state.db.job(job_id)["status"] == "queued", "the job is still to be done"
    assert state.db.media(media_id)["local_path"] in (None, ""), "nothing was recorded"
    leftovers = [p.name for p in (state.home / "media").rglob("*") if p.is_file()]
    assert leftovers == [], f"the partial upload was left behind: {leftovers}"


def test_a_worker_upload_lands_only_when_it_is_whole(anon, state, monkeypatch):
    media_id = state.db.add_media("https://site.example/v/ok", title="Whole")
    job_id = state.db.enqueue("download", media_id, {"host": "byse"})
    uploaded: list[str] = []
    monkeypatch.setattr(state.pipeline, "upload_to_hosts", lambda mid, path: uploaded.append(str(path)) or {})

    response = anon.post(
        "/api/worker/complete",
        data={"job_id": str(job_id), "lease_id": "", "node": "vps-test"},
        files={"file": ("ok.mp4", b"x" * 2048, "video/mp4")},
        headers={"x-worker-token": state.worker_token},
    )

    assert response.status_code == 200, response.text
    media = state.db.media(media_id)
    assert media["size"] == 2048
    assert Path(media["local_path"]).exists()
    assert uploaded == [media["local_path"]]
    assert state.db.job(job_id)["status"] == "done"
    assert not list(Path(media["local_path"]).parent.glob("*.temp.part"))


def test_a_repeated_completion_does_not_upload_again(anon, state, monkeypatch):
    """The node retries after a timeout; the bytes must not be sent twice."""
    media_id = state.db.add_media("https://site.example/v/twice", title="Twice")
    job_id = state.db.enqueue("download", media_id, {"host": "byse"})
    calls: list[int] = []
    monkeypatch.setattr(state.pipeline, "upload_to_hosts", lambda mid, path: calls.append(mid) or {})

    def send():
        return anon.post(
            "/api/worker/complete",
            data={"job_id": str(job_id), "lease_id": "", "node": "vps-test"},
            files={"file": ("t.mp4", b"x" * 1024, "video/mp4")},
            headers={"x-worker-token": state.worker_token},
        )

    assert send().status_code == 200
    again = send()
    assert again.status_code == 200
    assert again.json().get("duplicate") is True
    assert calls == [media_id], "the second attempt must not upload anything"


def test_an_empty_worker_upload_is_refused(anon, state):
    media_id = state.db.add_media("https://site.example/v/empty", title="Empty")
    job_id = state.db.enqueue("download", media_id, {"host": "byse"})
    response = anon.post(
        "/api/worker/complete",
        data={"job_id": str(job_id), "lease_id": "", "node": "vps-test"},
        files={"file": ("e.mp4", b"", "video/mp4")},
        headers={"x-worker-token": state.worker_token},
    )
    assert response.status_code == 400, response.text
    assert state.db.job(job_id)["status"] == "queued"


def test_the_catalogue_answers_a_zero_limit(anon, state):
    """The page count was computed from the raw limit, so zero divided by zero."""
    state.db.add_media("https://site.example/v/one", title="One")
    response = anon.get("/api/public/catalog?limit=0")
    assert response.status_code == 200, response.text
    assert response.json()["limit"] == 1
    assert response.json()["pages"] >= 1
    assert anon.get("/api/public/catalog?limit=100000").json()["limit"] == 100
