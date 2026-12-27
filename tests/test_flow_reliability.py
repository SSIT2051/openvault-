"""The upload march: one file at a time, verified, purged, next video.

These tests drive the real pipeline with stand-in hoster clients, so the
bookkeeping (verification, deferral, purge, repair, reaping) is exercised
without any network traffic.
"""

from __future__ import annotations

import threading
import os
import time

import pytest

from onionvault import hosts
from onionvault.hosts.base import HostClient, HostError, UploadResult
from onionvault.pipeline import Pipeline


class StandingHost(HostClient):
    """A hoster that keeps its files in a dict."""

    def __init__(self, settings, host, *, reachable=True, fail_times=0, ceiling=0, delay=0.0):
        super().__init__(settings)
        self.host = host
        self.reachable = reachable
        self.fail_times = fail_times
        self.ceiling = ceiling
        self.delay = delay
        self.files: dict[str, int] = {}
        self.uploads = 0
        self.active = 0
        self.peak = 0
        self._lock = threading.Lock()

    def configured(self) -> bool:
        return True

    def max_upload_bytes(self) -> int:
        return self.ceiling

    def upload(self, path, *, title="", progress=None):
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.fail_times:
                self.fail_times -= 1
                raise HostError(self.host, "upload endpoint refused")
            data = open(path, "rb").read()
            code = f"{self.host}-{len(self.files) + 1}"
            self.files[code] = len(data)
            self.uploads += 1
            return UploadResult(
                host=self.host,
                remote_id=code,
                url=f"https://{self.host}.example/e/{code}",
                embed=f"https://{self.host}.example/e/{code}",
                page=f"https://{self.host}.example/d/{code}",
            )
        finally:
            with self._lock:
                self.active -= 1

    def source_url(self, media, host_row, db=None):
        remote_id = (host_row or {}).get("remote_id") or ""
        return f"https://{self.host}.example/dl/{remote_id}" if remote_id else None

    def verify(self, result, *, timeout: int = 30):
        code = result.remote_id
        if not self.reachable:
            return None
        return code in self.files


def _pipeline(state, clients=None):
    return Pipeline(
        state.db, state.settings, state.storage, state.home / "media",
        host_clients=clients,
    )


def _clients(state, **kwargs):
    return {key: StandingHost(state.settings, key, **kwargs) for key in ("doodstream", "streamtape")}


def _media_with_file(state, media_id, size=2048):
    path = state.home / f"{media_id:06d}__clip.mp4"
    path.write_bytes(b"v" * size)
    state.db.update_media(media_id, local_path=str(path), status="downloaded")
    return path


def test_one_video_uploads_to_every_hoster_before_the_next(state):
    clients = _clients(state, delay=0.01)
    for client in clients.values():
        client.peak = 0
    pipe = _pipeline(state, clients)
    paths = {}
    for _ in range(4):
        media_id = state.db.add_media(page_url=f"https://site.example/v/{_}", title="clip")
        paths[media_id] = _media_with_file(state, media_id)

    jobs = []
    for media_id in paths:
        pipe.queue_uploads(media_id)
    while True:
        job = state.db.claim_job("upload", "sandbox")
        if not job:
            break
        jobs.append(job)

    threads = [
        threading.Thread(target=pipe.run_upload_job, args=(job,))
        for job in jobs
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert max(client.peak for client in clients.values()) == 1, "two uploads overlapped"
    assert all(state.db.media(mid)["status"] == "uploaded" for mid in paths)
    assert not any(path.exists() for path in paths.values()), "files must be purged"


def test_an_inconclusive_verification_is_not_a_failure(state):
    """A network hiccup while checking must not send a good upload back."""
    clients = _clients(state)
    pipe = _pipeline(state, clients)
    media_id = state.db.add_media(page_url="https://site.example/v/1", title="clip")
    path = _media_with_file(state, media_id)

    pipe.queue_uploads(media_id)
    job = state.db.claim_job("upload", "sandbox")
    clients["doodstream"].reachable = False  # the check cannot see the hoster
    pipe.run_upload_job(job)

    rows = state.db.hosts_for(media_id)
    assert rows["doodstream"]["status"] == "uploaded"
    assert path.exists(), "the other hoster has not taken the file yet"
    warnings = state.db.query("SELECT message FROM events WHERE level = 'warn' AND kind = 'upload'")
    assert any("inconclusive" in row["message"] for row in warnings)


def test_verification_says_missing_and_the_row_stays(state):
    class Liar(StandingHost):
        def upload(self, path, *, title="", progress=None):
            result = super().upload(path, title=title, progress=progress)
            self.files.pop(result.remote_id, None)
            return result

    clients = {"doodstream": Liar(state.settings, "doodstream"), "streamtape": StandingHost(state.settings, "streamtape")}
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "k"})
    pipe = _pipeline(state, clients)
    media_id = state.db.add_media(page_url="https://site.example/v/2", title="clip")
    path = _media_with_file(state, media_id)
    pipe.queue_uploads(media_id)

    while True:
        job = state.db.claim_job("upload", "sandbox")
        if not job:
            break
        pipe.run_upload_job(job)

    dood = state.db.hosts_for(media_id)["doodstream"]
    assert dood["status"] == "failed"
    assert "read back" in dood["error"]
    assert path.exists()


def test_a_dead_hoster_does_not_hold_the_disk_hostage(state):
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "k"})
    clients = _clients(state)
    pipe = _pipeline(state, clients)
    media_id = state.db.add_media(page_url="https://site.example/v/3", title="clip")
    path = _media_with_file(state, media_id)
    state.db.set_host(media_id, "doodstream", status="uploaded", url="https://d1/e/1")
    state.db.set_host(media_id, "streamtape", status="deferred", error="down")
    hosts.pause_host(state.settings, "streamtape", minutes=5)

    state.settings.set("delete_after_upload", "true")
    pipe.settle_local_files()
    assert not path.exists(), "two good copies are enough while the third is down"
    assert state.db.media(media_id)["status"] == "uploaded"


def test_the_repair_pass_brings_the_missing_mirror_back(state):
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "k", "upvid_key": "k"})
    media_id = state.db.add_media(page_url="https://site.example/v/4", title="clip")
    state.db.update_media(media_id, status="uploaded", local_path="")
    state.db.set_host(media_id, "doodstream", status="uploaded", url="https://d1/e/1")
    # a copy on another hoster is what makes the row fetchable again
    state.db.set_host(media_id, "byse", status="uploaded", remote_id="b1", url="https://b1/e/1")

    queued = hosts.queue_repairs(state.db, state.settings)
    assert queued.get("streamtape", 0) >= 1
    jobs = state.db.job_counts()
    assert sum(jobs.get(kind, {}).get("queued", 0) for kind in ("download", "upload")) >= 1


def test_reservations_stop_a_second_download_that_cannot_fit(state, monkeypatch):
    state.settings.set_many({"storage_budget_gb": "10.0", "download_reserve_gb": "1.5"})
    state.storage.settings.set("storage_budget_gb", "10.0")
    monkeypatch.setattr(type(state.storage), "used_bytes", lambda self: int(7.3 * 1024 ** 3))
    pipe = _pipeline(state, _clients(state))

    running = state.db.add_media(page_url="https://site.example/v/5", title="big")
    state.db.update_media(running, size=int(4.5 * 1024 ** 3))
    state.db.enqueue("download", running)
    job = state.db.claim_job("download", "vps-eeee")

    # A second download asks whether it fits; the remote node already promised
    # 4.5 GiB of the 10 GiB budget and holds no reservation here.
    admitted, reason = state.storage.can_admit(
        int(1 * 1024 ** 3) + int(1.5 * 1024 ** 3),
        pending=pipe._inflight_bytes(job["id"] + 1),
    )
    assert admitted is False and "budget" in reason


def test_a_local_download_is_counted_once(state, monkeypatch):
    """Its reservation is the promise; adding its size hint again doubled it."""
    state.settings.set_many({"storage_budget_gb": "10.0"})
    monkeypatch.setattr(type(state.storage), "used_bytes", lambda self: int(7.3 * 1024 ** 3))
    pipe = _pipeline(state, _clients(state))

    media_id = state.db.add_media(page_url="https://site.example/v/6", title="local")
    state.db.update_media(media_id, size=int(4.5 * 1024 ** 3))
    state.db.enqueue("download", media_id)
    job = state.db.claim_job("download", "sandbox")

    assert pipe._inflight_bytes(int(job["id"])) == 0
    assert state.storage.try_reserve(int(4.5 * 1024 ** 3), pending=pipe._inflight_bytes(int(job["id"])))[0] is False


def test_stale_partials_and_listing_rows_are_reaped(state):
    from onionvault.maintenance import Maintenance

    media_dir = state.storage.media_dir
    media_dir.mkdir(parents=True, exist_ok=True)
    old = media_dir / "000042__gone.mp4.part"
    old.write_bytes(b"x" * 512)
    stale = time.time() - 8 * 3600
    import os

    os.utime(old, (stale, stale))
    fresh = media_dir / "000043__live.mp4.part"
    fresh.write_bytes(b"x" * 512)

    junk = state.db.add_media(page_url="https://site.example/", title="home")
    keep = state.db.add_media(page_url="https://site.example/v/9", title="real")

    dream = Maintenance(state.db, state.settings, state.storage)
    report = dream.reap_ghosts()
    assert report["bytes"] >= 512
    assert not old.exists() and fresh.exists()

    assert dream.drop_invalid_rows() == 1
    assert state.db.media(junk)["status"] == "invalid"
    assert state.db.media(keep)["status"] != "invalid"


def test_crawler_refuses_to_treat_a_listing_as_media(state):
    from onionvault.crawler import Crawler
    from onionvault.sites import FoundMedia

    crawler = Crawler(state.db, state.settings)
    site = {"id": state.db.add_site("https://site.example/", adapter="generic", config={}), "url": "https://site.example/"}
    assert crawler._store(site, FoundMedia(page_url="https://site.example/")) is False
    assert crawler._store(site, FoundMedia(page_url="https://site.example/page/3/")) is False
    assert crawler._store(site, FoundMedia(page_url="https://site.example/v/11")) is True


def test_a_burst_of_rows_completes_without_leaks(state):
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "k"})
    clients = _clients(state)
    pipe = _pipeline(state, clients)
    media = []
    for index in range(40):
        media_id = state.db.add_media(page_url=f"https://site.example/burst/{index}", title="clip")
        _media_with_file(state, media_id, size=1024 + index)
        media.append(media_id)
        pipe.queue_uploads(media_id)

    for _ in range(400):
        job = state.db.claim_job("upload", "sandbox")
        if not job:
            break
        pipe.run_upload_job(job)

    assert all(state.db.media(mid)["status"] == "uploaded" for mid in media)
    assert not list((state.home).glob("*__clip.mp4")), "every file must be cleaned up"
    assert sum(client.uploads for client in clients.values()) == len(media) * len(clients)


def test_an_oversized_file_skips_only_the_small_hoster(state):
    clients = _clients(state)
    clients["doodstream"].ceiling = 1024 * 1024
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "k"})
    pipe = _pipeline(state, clients)
    media_id = state.db.add_media(page_url="https://site.example/v/big", title="huge")
    path = _media_with_file(state, media_id, size=2 * 1024 * 1024)
    pipe.queue_uploads(media_id)

    while True:
        job = state.db.claim_job("upload", "sandbox")
        if not job:
            break
        pipe.run_upload_job(job)

    rows = state.db.hosts_for(media_id)
    assert rows["doodstream"]["status"] == "skipped"
    assert rows["streamtape"]["status"] == "uploaded"
    assert state.db.media(media_id)["status"] == "uploaded"
    assert not path.exists()


def test_a_flaky_hoster_eventually_takes_the_file(state):
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "k"})
    clients = _clients(state)
    clients["doodstream"].fail_times = 2  # two refusals, then it works
    pipe = _pipeline(state, clients)
    media_id = state.db.add_media(page_url="https://site.example/flaky", title="clip")
    _media_with_file(state, media_id)
    pipe.queue_uploads(media_id)

    for _ in range(30):
        state.db.execute("UPDATE jobs SET run_after = ''")
        job = state.db.claim_job("upload", "sandbox")
        if not job:
            break
        pipe.run_upload_job(job)

    rows = state.db.hosts_for(media_id)
    assert rows["doodstream"]["status"] == "uploaded"
    assert rows["streamtape"]["status"] == "uploaded"
    assert state.db.media(media_id)["status"] == "uploaded"


def test_parallel_downloads_keep_the_disk_under_the_budget(state, monkeypatch):
    """Many rows in flight must never push the volume past the storage budget."""
    from onionvault import storage as storage_mod

    budget = 3 * 1024 ** 3
    monkeypatch.setattr(type(state.storage), "used_bytes", lambda self: 0)
    state.settings.set("storage_budget_gb", "3.0")
    state.storage.settings.set("storage_budget_gb", "3.0")

    admitted = []
    for size_gib in (1.2, 1.2, 1.2, 1.2):
        pending = sum(admitted)
        ok, _reason = state.storage.can_admit(int(size_gib * 1024 ** 3), pending=pending)
        if ok:
            admitted.append(int(size_gib * 1024 ** 3))
    assert len(admitted) == 2, "the third 1.2 GiB file cannot fit in 3 GiB"
    assert sum(admitted) <= budget


def test_a_long_burst_stays_bounded_and_clean(state):
    state.settings.set_many({"doodstream_key": "k", "streamtape_key": "k"})
    clients = _clients(state)
    pipe = _pipeline(state, clients)
    media = []
    for index in range(120):
        media_id = state.db.add_media(page_url=f"https://site.example/long/{index}", title="clip")
        _media_with_file(state, media_id, size=512)
        media.append(media_id)
        pipe.queue_uploads(media_id)

    def run():
        while True:
            job = state.db.claim_job("upload", "sandbox")
            if not job:
                return
            pipe.run_upload_job(job)

    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(state.db.media(mid)["status"] == "uploaded" for mid in media)
    assert max(client.peak for client in clients.values()) == 1
    assert not list(state.home.glob("*__clip.mp4"))


def test_a_hoster_outage_window_grows_but_stays_bounded(state):
    from onionvault import hosts as host_mod

    state.settings.set("host_down_minutes", "15")
    first = host_mod.mark_down(state.settings, "doodstream", "boom")
    second = host_mod.mark_down(state.settings, "doodstream", "boom")
    for _ in range(4):
        last = host_mod.mark_down(state.settings, "doodstream", "boom")

    def minutes(stamp: str) -> float:
        from datetime import datetime, timezone

        return (datetime.fromisoformat(stamp) - datetime.now(timezone.utc)).total_seconds() / 60

    assert minutes(first) <= 6, "the first hit must not lock the hoster for long"
    assert minutes(second) > 6
    assert minutes(last) <= 16, "the window is capped"
    assert host_mod.is_down(state.settings, "doodstream")
    host_mod.clear_down(state.settings, "doodstream")
    assert not host_mod.is_down(state.settings, "doodstream")


def test_orphan_cleanup_leaves_a_fresh_part_file_alone(state):
    media_dir = state.storage.media_dir
    media_dir.mkdir(parents=True, exist_ok=True)
    live = media_dir / "000123__in-progress.mp4.part"
    live.write_bytes(b"x" * 32)
    stale = media_dir / "000124__abandoned.mp4.part"
    stale.write_bytes(b"x" * 32)
    old = time.time() - 7 * 3600
    os.utime(stale, (old, old))

    found = {p.name for p in state.storage.orphans()}
    assert live.name not in found, "a part file being written must survive cleanup"
    assert stale.name in found


def test_a_redownloaded_file_is_uploaded_again_before_any_purge(state):
    clients = _clients(state)
    pipe = _pipeline(state, clients)
    media_id = state.db.add_media(page_url="https://site.example/v/42", title="clip")
    old = _media_with_file(state, media_id)
    state.db.set_host(media_id, "doodstream", status="uploaded", url="https://old.example/1")
    state.db.set_host(media_id, "streamtape", status="uploaded", url="https://old.example/2")

    pipe.db.clear_hosts(media_id)
    state.db.update_media(media_id, status="uploading", local_path=str(old))

    assert state.db.hosts_for(media_id) == {}
    assert old.exists(), "a fresh download must stay on disk"

    pipe.queue_uploads(media_id)
    for _ in range(6):
        job = state.db.claim_job("upload", "sandbox")
        if not job:
            break
        pipe.run_upload_job(job)
    assert not old.exists(), "the file is purged once real copies exist"
    assert clients["doodstream"].uploads == 1, "the new file was uploaded, not assumed"


def test_part_fragments_of_idle_rows_are_reaped_after_a_short_grace(state):
    import os
    import time

    media_dir = state.storage.media_dir
    media_dir.mkdir(parents=True, exist_ok=True)
    orphan = media_dir / "009999__gone.mp4.part-Frag3.part"
    orphan.write_bytes(b"x" * 512)
    stale = time.time() - 3600
    os.utime(orphan, (stale, stale))

    freed = state.maintenance.reap_ghosts()["bytes"]

    assert freed >= 512
    assert not orphan.exists()


def test_browse_pages_are_not_stored_as_videos():
    from onionvault.maintenance import _listing_url

    junk = [
        "https://jav.guru/random/",
        "https://jav.guru/best/2024/",
        "https://www.xvideos.com/best/2018-05",
        "https://91porna.com/comic/index/search?keyword=%E8%AF%9D%E9%A2%98",
        "https://91porna.com/comic/index/index?page=3",
        "https://cosplaytele.com/tag/cosplay/",
        "https://www.pornhub.com/pornstars",
    ]
    videos = [
        "https://jav.guru/539121/hmix-027-strictly-selected/",
        "https://www.pornhub.com/view_video.php?viewkey=ph5f5a1b2c3d4e5",
        "https://91porna.com/comic/index/detail?video_key=324183",
        "https://www.xvideos.com/video.kulmhek2691/maxxx_loadz",
        "https://cosplaytele.com/masturbation-jk/",
    ]

    assert [url for url in junk if not _listing_url(url)] == []
    assert [url for url in videos if _listing_url(url)] == []


def test_a_purged_file_sends_the_late_hoster_back_for_the_bytes(state):
    """The purge happens once enough mirrors exist, so a slow hoster gets a repair."""
    clients = _clients(state)
    pipe = _pipeline(state, clients)
    media_id = state.db.add_media(page_url="https://site.example/v/9", title="clip")
    path = _media_with_file(state, media_id)
    state.db.set_host(media_id, "doodstream", status="uploaded", remote_id="doodstream-1",
                      url="https://doodstream.example/e/doodstream-1")
    path.unlink()

    state.db.enqueue("upload", media_id, {"host": "streamtape"})
    job = state.db.claim_job("upload", "sandbox")
    assert pipe.run_upload_job(job) == "deferred"

    assert state.db.hosts_for(media_id)["streamtape"]["status"] == "deferred"
    repair = state.db.query(
        "SELECT payload FROM jobs WHERE kind = 'download' AND media_id = ? AND status = 'queued'",
        (media_id,),
    )
    assert repair and '"reason": "repair"' in repair[0]["payload"]
    assert '"streamtape"' in repair[0]["payload"]


def test_a_file_no_hoster_can_repeat_is_a_plain_failure(state):
    clients = _clients(state)
    pipe = _pipeline(state, clients)
    media_id = state.db.add_media(page_url="https://site.example/v/10", title="clip")
    path = _media_with_file(state, media_id)
    path.unlink()

    state.db.enqueue("upload", media_id, {"host": "streamtape"})
    job = state.db.claim_job("upload", "sandbox")
    assert pipe.run_upload_job(job) == "failed"

    row = state.db.hosts_for(media_id)["streamtape"]
    assert row["status"] == "failed" and "local file missing" in row["error"]


def test_resume_also_clears_the_outage_window(state):
    """Pressing resume must make the hoster usable again, not just unpause it."""
    from onionvault import hosts as host_mod

    host_mod.mark_down(state.settings, "hoster3", "write timed out")
    host_mod.pause_host(state.settings, "hoster3")
    assert host_mod.is_down(state.settings, "hoster3") and host_mod.is_paused(state.settings, "hoster3")

    host_mod.resume_host(state.settings, "hoster3")

    assert not host_mod.is_down(state.settings, "hoster3")
    assert not host_mod.is_paused(state.settings, "hoster3")
    assert host_mod.is_down(state.settings, "hoster3") is False


def test_a_finished_file_is_recovered_after_a_kill(state, monkeypatch):
    """A restart mid-download leaves the bytes; deleting them wastes an hour."""
    from onionvault.maintenance import Maintenance

    media_id = state.db.add_media(page_url="https://site.example/v/77", title="Recovered video")
    state.db.set_status(media_id, "failed", "yt-dlp: exit status 1")
    path = state.storage.media_dir / f"{media_id:06d}__Recovered video.mp4"
    path.write_bytes(b"x" * (2 * 1024 * 1024))
    monkeypatch.setattr(
        "onionvault.download.probe_video",
        lambda target: {"ok": True, "format": "mp4", "duration": 600.0},
    )

    dream = Maintenance(state.db, state.settings, state.storage)
    assert dream.adopt_stray_files() == 1
    row = state.db.media(media_id)
    assert row["status"] == "downloaded" and row["local_path"] == str(path)
    assert int(row["size"]) == 2 * 1024 * 1024 and float(row["duration"]) == 600.0

    # A twelve second fragment is not a download.
    other = state.db.add_media(page_url="https://site.example/v/78", title="Fragment")
    (state.storage.media_dir / f"{other:06d}__Fragment.mp4").write_bytes(b"x" * (2 * 1024 * 1024))
    monkeypatch.setattr(
        "onionvault.download.probe_video",
        lambda target: {"ok": True, "format": "mpegts", "duration": 12.0},
    )
    assert dream.adopt_stray_files() == 0
    assert state.db.media(other)["status"] != "downloaded"
