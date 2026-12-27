"""Recovery paths: encrypted backup, host health gating, third host, mirrors.

These cover what keeps the archive alive when a hoster dies or a copy is lost:
an hourly snapshot that can be restored, hosts taken out of rotation when they
break, a settings-driven replacement host, and re-uploading a video from a
mirror that still serves it.
"""

from __future__ import annotations

import json
import os
import ssl
import sqlite3
import subprocess
import tarfile
import urllib.request
from pathlib import Path

import pytest

from onionvault import api, backup, hosts, offsite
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
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "", "anonmp4_enabled": "0", "byse_key": ""})
    # AnonMP4 needs no key, so it is switched off here to leave one host alone.
    assert hosts.upload_order(state.settings) == []
    assert hosts.fallback_hosts(state.settings) == ["doodstream"]

    hosts.pause_host(state.settings, "doodstream", minutes=5)
    assert hosts.fallback_hosts(state.settings) == []
    hosts.resume_host(state.settings, "doodstream")

    hosts.mark_down(state.settings, "doodstream", "boom")
    assert hosts.fallback_hosts(state.settings) == []
    hosts.clear_down(state.settings, "doodstream")
    assert hosts.fallback_hosts(state.settings) == ["doodstream"]


# ------------------------------------------------------------------ third host


def test_third_host_uploads_with_configured_branding(state, mock):
    endpoints = hoster_settings(mock)
    state.settings.set_many(endpoints)
    state.settings.set_many(
        {
            "hoster3_name": "VidHide",
            "hoster3_key": "vh-key",
            "hoster3_api": mock.url + "/hoster3",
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
    state.db.clear_host(media_id, "byse")

    job_id = state.db.enqueue("download", media_id, {"host": "byse", "reason": "repair"})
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
    assert rows["byse"]["status"] == "uploaded"
    assert rows["byse"]["embed"].startswith("https://byse.example/e/")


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


# ------------------------------------------------------- playback domain gate


@pytest.mark.real_liveness
def test_domain_live_flags_a_reused_domain(monkeypatch):
    from onionvault import hosts as host_mod

    host_mod._DOMAINS.clear()

    class GoodSocket:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class GoodContext:
        def wrap_socket(self, sock, server_hostname=None):
            return sock

    monkeypatch.setattr("socket.create_connection", lambda *a, **k: GoodSocket())
    monkeypatch.setattr("ssl.create_default_context", lambda: GoodContext())
    assert host_mod.domain_live("dood.example") is True

    def bad_handshake(*args, **kwargs):
        raise ssl.SSLCertVerificationError("no alternative certificate subject name matches")

    monkeypatch.setattr("ssl.create_default_context", lambda: GoodContext())
    monkeypatch.setattr(GoodContext, "wrap_socket", bad_handshake)
    host_mod._DOMAINS.clear()
    assert host_mod.domain_live("upvid.example") is False


def test_catalogue_hides_dead_host_links(state, monkeypatch):
    from onionvault import hosts as host_mod

    state.settings.set_many({"byse_key": "k", "streamtape_key": "", "upvid_key": "k", "anonmp4_enabled": "0"})
    state.settings.set_many({"byse_domain": "byse.example", "upvid_domain": "dead.example"})
    monkeypatch.setattr(host_mod, "domain_live", lambda domain, **kw: domain == "byse.example")

    media = {
        "id": 7, "title": "clip", "page_url": "https://site.example/v/7", "size": 10,
        "duration": 5, "tags": "", "filename": "clip", "created_at": "",
    }
    rows = {
        "byse": {"host": "byse", "url": "https://byse.example/d/abc", "embed": "https://byse.example/e/abc", "status": "uploaded"},
        "upvid": {"host": "upvid", "url": "https://upvidcdn.example/m/x.mp4", "status": "uploaded"},
    }
    item = api._public_item(media, rows, set(host_mod.playback_hosts(state.settings)))
    assert item["hd1_embed"], "live host still advertised"
    assert item["hd4_embed"] == "" and item["hd4_open"] == "", "dead host must not be advertised"


# ------------------------------------------------------------- cron keepalive


def test_health_records_cron_keepalive(client, state):
    before = state.settings.str("keepalive_at")
    client.get("/api/health")  # a plain probe must not claim the cron ran
    assert state.settings.str("keepalive_at") == before

    client.get("/api/health", headers={"x-onionvault-live": "1"})
    stamp = state.settings.str("keepalive_at")
    assert stamp and stamp != before
    assert state.db.query("SELECT * FROM events WHERE kind = 'keepalive'")


def test_public_status_exposes_keepalive(state):
    state.settings.set_many({"keepalive_at": "2026-12-25T10:00:00Z"})
    payload = api._status_payload(state, public=True)
    assert payload["keepalive_at"] == "2026-12-25T10:00:00Z"
    assert "playback" in payload["hosts"]


# ------------------------------------------------------- stranded local files


def _pipeline(state):
    from onionvault import pipeline as pipeline_mod
    from onionvault import storage as storage_mod

    from pathlib import Path

    storage = storage_mod.Storage(state.db, state.settings, Path(state.db.path).parent / "media")
    return pipeline_mod.Pipeline(state.db, state.settings, storage, storage.media_dir)


def test_settle_purges_rows_left_behind_by_a_dead_host(state, tmp_path, monkeypatch):
    """A row whose live mirrors are done must not keep its file forever."""
    from onionvault import pipeline as pipeline_mod

    state.settings.set_many({
        "doodstream_key": "k", "streamtape_key": "k", "upvid_key": "k",
        "delete_after_upload": "true",
    })
    monkeypatch.setattr(hosts, "upload_targets", lambda settings, **kw: ["doodstream", "streamtape"])

    site_id = state.db.add_site("https://site.example/", adapter="generic", config={})
    media_id = state.db.add_media("https://site.example/v/1", site_id=site_id, title="clip")
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x" * 1024)
    state.db.update_media(media_id, local_path=str(path), status="downloaded")
    state.db.set_host(media_id, "doodstream", url="https://dood.example/e/1", status="uploaded")
    state.db.set_host(media_id, "streamtape", url="https://st.example/v/1", status="uploaded")
    state.db.set_host(media_id, "upvid", status="failed", error="host gone")

    pipe = _pipeline(state)
    result = pipe.settle_local_files()

    assert result["settled"] == 1
    assert not path.exists(), "file removed once the live mirrors hold the bytes"
    assert state.db.media(media_id)["status"] == "uploaded"
    assert state.db.media(media_id)["local_path"] == ""


def test_settle_requeues_media_whose_file_vanished(state, tmp_path):
    from onionvault import pipeline as pipeline_mod

    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "k"})
    site_id = state.db.add_site("https://site.example/", adapter="generic", config={})
    media_id = state.db.add_media("https://site.example/v/2", site_id=site_id, title="gone")
    state.db.update_media(media_id, local_path=str(tmp_path / "missing.mp4"), status="downloaded")

    result = _pipeline(state).settle_local_files()
    assert result["requeued"] == 1
    assert state.db.media(media_id)["status"] == "pending"


@pytest.mark.real_liveness
def test_domain_live_fails_open_when_the_probe_cannot_decide(monkeypatch):
    import socket as socket_mod

    from onionvault import hosts as host_mod

    host_mod._DOMAINS.clear()

    def no_dns(*args, **kwargs):
        raise socket_mod.gaierror(-2, "Name or service not known")

    monkeypatch.setattr("socket.create_connection", no_dns)
    assert host_mod.domain_live("unknown.example") is None, "a DNS hiccup is not a dead hoster"

    host_mod._DOMAINS.clear()
    assert host_mod.domain_live("") is None


def test_playback_ok_keeps_hosts_whose_domain_is_unset(state, monkeypatch):
    from onionvault import hosts as host_mod

    state.settings.set_many({"doodstream_key": "k", "doodstream_domain": ""})
    monkeypatch.setattr(host_mod, "_DOMAINS", {})
    assert host_mod.playback_ok(state.settings, "doodstream") is True


@pytest.mark.real_liveness
def test_catalogue_keeps_rows_for_hosts_without_credentials(state, monkeypatch):
    from onionvault import hosts as host_mod

    state.settings.set_many({"doodstream_key": "", "upvid_key": "", "anonmp4_enabled": "0"})
    monkeypatch.setattr(
        host_mod, "_DOMAINS",
        {"dood.watch": (9e9, True), "upvid.io": (9e9, False)},
    )
    live = set(host_mod.live_hosts(state.settings))
    assert "doodstream" in live, "an unconfigured hoster can still have playing rows"
    assert "upvid" not in live, "a domain now owned by someone else stays out"
