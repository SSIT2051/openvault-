"""Recovery paths: encrypted backup, host health gating, third host, mirrors.

These cover what keeps the archive alive when a hoster dies or a copy is lost:
an hourly snapshot that can be restored, hosts taken out of rotation when they
break, a settings-driven replacement host, and re-uploading a video from a
mirror that still serves it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tarfile
import urllib.request
from pathlib import Path

import pytest

from onionvault import backup, hosts, offsite
from onionvault.download import DownloadError, DownloadResult, Downloader
from onionvault.hosts.base import HostError

from .helpers import MP4_BYTES, MockHTTP, hoster_settings


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


# --------------------------------------------------------------------- backup


def test_backup_bundle_is_encrypted_and_restorable(state):
    state.settings.set_many({"backup_push": False, "backup_passphrase": "test-pass"})
    site_id = state.db.add_site("https://example.com/", adapter="generic", config={})
    media_id = state.db.add_media("https://example.com/v/1", site_id=site_id, title="clip one")
    state.db.update_media(media_id, status="uploaded")

    result = backup.build(state.db, state.settings)
    assert result["bytes"] > 0
    assert result["media_count"] == 1
    bundle = Path(result["path"])
    assert bundle.read_bytes()[:2] != b"\x1f\x8b", "bundle must not be plain gzip"

    plain = bundle.with_name(bundle.name.replace(".enc", ""))
    subprocess.run(
        [
            "openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2",
            "-in", str(bundle), "-out", str(plain), "-pass", "env:OV_BACKUP_KEY",
        ],
        check=True,
        capture_output=True,
        env={**os.environ, "OV_BACKUP_KEY": backup.passphrase(state.settings)},
    )
    out = bundle.parent / "restored"
    with tarfile.open(plain) as tar:
        names = set(tar.getnames())
        tar.extractall(out, filter="data")
    assert {"ov.db", "settings.json", "manifest.json"} <= names

    conn = sqlite3.connect(out / "ov.db")
    assert conn.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 1
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["media_count"] == 1
    # secrets travel encrypted: the settings snapshot holds the hoster keys
    assert "streamtape_key" in json.loads((out / "settings.json").read_text())


def test_backup_is_due_only_after_interval(state):
    state.settings.set_many({"backup_enabled": True, "backup_interval_minutes": 60, "backup_last_at": ""})
    assert backup.due(state.settings)
    backup.run(state.db, state.settings, force=True)
    assert not backup.due(state.settings)
    state.settings.set("backup_last_at", "2020-01-01T00:00:00Z")
    assert backup.due(state.settings)


def test_backup_disabled_skips(state):
    state.settings.set("backup_enabled", False)
    result = backup.run(state.db, state.settings)
    assert result.get("ran") is False


# ------------------------------------------------------------- host rotation


def test_audit_takes_a_dead_host_out_of_rotation(state, mock, monkeypatch):
    state.settings.set_many(hoster_settings(mock))

    from onionvault.hosts import HOST_CLASSES

    def boom(self):
        raise HostError("upvid", "connection refused")

    monkeypatch.setattr(HOST_CLASSES["upvid"], "probe", boom)

    report = hosts.audit(state.db, state.settings)
    assert report["upvid"]["ok"] is False
    assert hosts.is_down(state.settings, "upvid")
    assert "upvid" not in hosts.active_hosts(state.settings)
    assert "upvid" not in hosts.upload_targets(state.settings)

    hosts.clear_down(state.settings, "upvid")
    assert "upvid" in hosts.configured_hosts(state.settings)


def test_audit_clears_down_state_when_the_host_returns(state, mock):
    state.settings.set_many(hoster_settings(mock))
    hosts.mark_down(state.settings, "streamtape", "temporary")
    assert hosts.is_down(state.settings, "streamtape")

    hosts.audit(state.db, state.settings)
    assert not hosts.is_down(state.settings, "streamtape")


def test_pause_and_down_both_block_uploads(state):
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": ""})
    assert hosts.upload_order(state.settings) == ["doodstream"]

    hosts.pause_host(state.settings, "doodstream", minutes=5)
    assert hosts.upload_order(state.settings) == []
    hosts.resume_host(state.settings, "doodstream")

    hosts.mark_down(state.settings, "doodstream", "boom")
    assert hosts.upload_order(state.settings) == []
    hosts.clear_down(state.settings, "doodstream")
    assert hosts.upload_order(state.settings) == ["doodstream"]


# ------------------------------------------------------------------ third host


def test_third_host_uploads_with_configured_branding(state, mock):
    endpoints = hoster_settings(mock)
    state.settings.set_many(endpoints)
    state.settings.set_many(
        {
            "hoster3_name": "VidHide",
            "hoster3_key": "vh-key",
            "hoster3_api": mock.url + "/uv",
            "hoster3_domain": "vidhide.example",
            "hoster3_embed": "{domain}/v/{code}",
        }
    )
    client = hosts.clients(state.settings)["hoster3"]
    assert client.configured()
    assert client.name() == "VidHide"
    assert "hoster3" in hosts.configured_hosts(state.settings)

    path = state.home / "clip.mp4"
    path.write_bytes(MP4_BYTES)
    result = client.upload(path)
    assert result.remote_id
    assert result.url == f"https://vidhide.example/v/{result.remote_id}"


def test_third_host_is_silent_without_a_key(state):
    assert not hosts.clients(state.settings)["hoster3"].configured()
    assert "hoster3" not in hosts.configured_hosts(state.settings)


# --------------------------------------------------------------- mirror restore


def test_repair_downloads_from_a_live_mirror(state, mock):
    state.settings.set_many(hoster_settings(mock))
    state.settings.set("delete_after_upload", False)

    site_id = state.db.add_site("https://mirror.example/", adapter="generic", config={})
    media_id = state.db.add_media("https://mirror.example/dead-page", site_id=site_id, title="lost copy")
    state.db.update_media(media_id, status="uploaded", size=len(MP4_BYTES))
    state.db.set_host(media_id, "streamtape", remote_id="keep1", url="https://streamtape.example/v/keep1")
    state.db.clear_host(media_id, "doodstream")

    job_id = state.db.enqueue("download", media_id, {"host": "doodstream", "reason": "repair"})
    job = state.db.claim_job("download", "sandbox")
    assert job["id"] == job_id

    assert state.pipeline.run_download_job(job) == "done"
    media = state.db.media(media_id)
    assert Path(media["local_path"]).read_bytes() == MP4_BYTES, "bytes must come from the mirror"

    for _ in range(4):
        upload = state.db.claim_job("upload", "sandbox")
        if not upload:
            break
        state.pipeline.run_upload_job(upload)
    rows = state.db.hosts_for(media_id)
    assert rows["doodstream"]["status"] == "uploaded"
    assert rows["doodstream"]["remote_id"].startswith("dood")


def test_mirror_sources_prefers_streamtape(state, mock):
    state.settings.set_many(hoster_settings(mock))
    site_id = state.db.add_site("https://mirror.example/", adapter="generic", config={})
    media_id = state.db.add_media("https://mirror.example/page", site_id=site_id)
    state.db.set_host(media_id, "streamtape", remote_id="abc123", url="https://streamtape.example/v/abc123")
    state.db.set_host(media_id, "upvid", remote_id="zz9", url="https://upvid.example/m/zz9.mp4")

    urls = hosts.mirror_sources(state.db, state.settings, state.db.media(media_id))
    assert urls[0].endswith("/media/restored.mp4"), "Streamtape hands out the direct file"


# --------------------------------------------------------------------- offsite


def test_offsite_extracts_target_behind_shortener():
    html = (
        '<a href="https://ouo.io/st/abc?https%3A%2F%2Fgofile.io%2Fd%2FFIJcBw0l">dl</a>'
        '<iframe src="https://gofile.io/d/FIJcBw0l"></iframe>'
        '<a href="https://pixeldrain.com/u/abcdef12">x</a>'
    )
    found = offsite.find(html, "https://cosplaytele.com/x-1/")
    kinds = [(link["kind"], link["url"]) for link in found]
    assert ("gofile", "https://gofile.io/d/FIJcBw0l") in kinds
    assert ("pixeldrain", "https://pixeldrain.com/u/abcdef12") in kinds
    assert [k for k in kinds if k[0] == "gofile"] == [("gofile", "https://gofile.io/d/FIJcBw0l")]


def test_gofile_reports_premium_wall(mock):
    mock.route("POST", "/accounts", lambda req: (200, {"status": "ok", "data": {"token": "t"}}, {}))
    mock.route("GET", "/contents/FIJcBw0l", lambda req: (200, {"status": "error-notPremium"}, {}))

    result = offsite.gofile("FIJcBw0l", _Session(mock))
    assert result["urls"] == []
    assert "premium" in result["error"].lower()


def test_gofile_returns_playable_links(mock):
    link = mock.url + "/f/FIJcBw0l/v.mp4"
    mock.route("POST", "/accounts", lambda req: (200, {"status": "ok", "data": {"token": "t"}}, {}))
    mock.route(
        "GET",
        "/contents/FIJcBw0l",
        lambda req: (200, {"status": "ok", "data": {"children": {"f1": {"link": link, "size": 10}}}}, {}),
    )
    assert offsite.gofile("FIJcBw0l", _Session(mock))["urls"] == [link]


class _Session:
    """requests-like shim that points GoFile API calls at the mock server."""

    def __init__(self, mock: MockHTTP) -> None:
        self.mock = mock

    def _url(self, url: str) -> str:
        if url.endswith("/accounts"):
            return self.mock.url + "/accounts"
        return self.mock.url + "/contents/" + url.rstrip("/").rsplit("/", 1)[-1]

    def post(self, url, **kwargs):
        del kwargs
        return _Response(self._url(url), "POST")

    def get(self, url, **kwargs):
        del kwargs
        return _Response(self._url(url), "GET")


class _Response:
    def __init__(self, url: str, method: str) -> None:
        body = b"{}" if method == "POST" else None
        request = urllib.request.Request(url, method=method, data=body)
        with urllib.request.urlopen(request, timeout=10) as response:
            self._payload = json.loads(response.read())

    def json(self):
        return self._payload


# ------------------------------------------------------------- quality guard


def test_preview_downloads_are_rejected():
    media = {"size": 106_453_523, "page_url": "https://www.pornhub.com/view_video.php?viewkey=abc"}
    preview = DownloadResult(path=Path("/tmp/x.webm"), size=289_081, duration=9.2, width=320, height=180)
    with pytest.raises(DownloadError):
        Downloader._reject_preview(preview, {"duration": 560.1}, media)

    full = DownloadResult(path=Path("/tmp/x.mp4"), size=106_400_000, duration=560.1, width=1920, height=1080)
    Downloader._reject_preview(full, {"duration": 560.1}, media)


def test_tube_hosts_prefer_ytdlp(state):
    downloader = Downloader(state.db, state.settings, state.home / "media")
    tube = {"page_url": "https://www.pornhub.com/view_video.php?viewkey=abc", "site_id": None}
    assert downloader._prefer_ytdlp(tube, [])
    other = {"page_url": "https://jav.guru/12345/clip/", "site_id": None}
    assert not downloader._prefer_ytdlp(other, ["https://cdn.example/1080p.mp4"])


# ------------------------------------------------------------------ node view


def test_nodes_report_local_activity(admin, state):
    site_id = state.db.add_site("https://example.com/", adapter="generic", config={})
    media_id = state.db.add_media("https://example.com/v/2", site_id=site_id)
    state.db.enqueue("download", media_id, {})
    assert state.db.claim_job("download", "vps-ssit")

    payload = admin.get("/api/nodes").json()
    node = next(row for row in payload["nodes"] if row["name"] == "vps-ssit")
    assert node["running"] == 1
    assert node["last_seen"], "a node without heartbeats still shows its last job time"
    assert node["online"] is True
