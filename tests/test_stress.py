"""Concurrency and load probes: the pipeline runs several workers at once.

These are not benchmarks. Each test asserts an invariant that only breaks when
two threads touch the same row, the same budget or the same queue, which is
exactly what the running system does all day.
"""

from __future__ import annotations

import threading

import pytest

from onionvault.download import Downloader
from onionvault.maintenance import Maintenance

from onionvault.config import GB

from .helpers import MP4_BYTES, MockHTTP, install_site


@pytest.fixture()
def mock():
    server = MockHTTP()
    server.site_root = install_site(server)  # type: ignore[attr-defined]
    yield server
    server.close()


def _pending_rows(state, mock, count: int) -> list[dict]:
    site_id = state.db.add_site(mock.url, adapter="generic", depth=-1, max_pages=5)
    # The mock serves two pages; the query string keeps every row a distinct URL
    # (add_media deduplicates by URL) while still resolving to a real video page.
    ids = [
        state.db.add_media(
            f"{mock.url}/site/v/{1 + (i % 2)}?n={i}",
            site_id=site_id,
            title=f"Clip {i}",
            source="127.0.0.1",
        )
        for i in range(count)
    ]
    return [state.db.media(media_id) for media_id in ids]


def _run(target, workers: int) -> None:
    threads = [threading.Thread(target=target) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not any(thread.is_alive() for thread in threads)


def test_a_job_is_claimed_exactly_once(state, mock):
    _pending_rows(state, mock, 40)
    state.settings.set_many({"max_download_queue": 30})
    maintenance = Maintenance(state.db, state.settings, state.storage)
    maintenance.refill_downloads()
    queued = state.db.job_counts()["download"]["queued"]
    assert queued == 30

    claimed: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        while True:
            job = state.db.claim_job("download", node=f"worker-{threading.get_ident()}")
            if not job:
                return
            with lock:
                claimed.append(int(job["id"]))

    _run(worker, 8)

    assert len(claimed) == len(set(claimed)), "two workers were handed the same job"
    assert len(claimed) == queued
    assert state.db.job_counts()["download"]["running"] == queued


def test_concurrent_refill_does_not_overshoot_the_queue(state, mock):
    _pending_rows(state, mock, 60)
    state.settings.set_many({"max_download_queue": 4})
    maintenance = Maintenance(state.db, state.settings, state.storage)
    # Eight threads: the maintenance tick of every local worker plus a manual run.
    _run(lambda: maintenance.refill_downloads(), 8)

    assert state.db.job_counts()["download"]["queued"] <= 4


def test_parallel_downloads_keep_within_the_storage_budget(state, mock):
    """Four workers, a budget for two and a half files: two files, never four."""
    rows = _pending_rows(state, mock, 4)
    budget = len(MP4_BYTES) * 2 + len(MP4_BYTES) // 2
    state.settings.set_many(
        {
            "min_free_gb": 0,
            "download_reserve_gb": 0,
            "download_reserve_mb": len(MP4_BYTES) / (1024 * 1024),
            "max_file_gb": len(MP4_BYTES) / GB,
            "storage_budget_gb": budget / GB,
        }
    )
    pipeline = state.pipeline
    outcomes: list[str] = []
    lock = threading.Lock()

    def work(row: dict) -> None:
        job_id = state.db.enqueue("download", int(row["id"]))
        if job_id is None:
            with lock:
                outcomes.append("no-job")
            return
        job = state.db.claim_job("download", node=f"w-{threading.get_ident()}")
        result = pipeline.run_download_job(job) if job else "lost"
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=work, args=(row,)) for row in rows]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    held = sum(path.stat().st_size for path in (state.home / "media").rglob("*.mp4"))
    assert held <= budget, f"budget {budget} exceeded: {held} bytes on disk"
    assert "deferred" in outcomes, f"no worker backed off: {outcomes}"


def test_catalog_survives_parallel_readers(state, mock, client):
    site_id = state.db.add_site(mock.url, adapter="generic", depth=-1, max_pages=5)
    for number in range(60):
        media_id = state.db.add_media(
            f"{mock.url}/site/v/{1 + number % 2}?n={number}",
            site_id=site_id,
            title=f"Row {number}",
            source="127.0.0.1",
        )
        state.db.update_media(media_id, status="uploaded", hd2_url=f"{mock.url}/site/media/1.mp4")

    statuses: list[int] = []
    lock = threading.Lock()

    def read() -> None:
        for _ in range(5):
            for path in ("/api/public/catalog?limit=24", "/api/public/catalog/meta", "/api/health"):
                response = client.get(path)
                with lock:
                    statuses.append(response.status_code)

    _run(read, 8)

    assert statuses and set(statuses) == {200}

def _run_one(state, row: dict) -> str:
    job_id = state.db.enqueue("download", int(row["id"]))
    assert job_id
    job = state.db.claim_job("download", node="w")
    assert job
    return state.pipeline.run_download_job(job)


def test_a_large_row_is_admitted_when_the_disk_is_empty(state, mock, monkeypatch):
    """A file that fits the budget alone must not wait for headroom."""
    # The promise is 1.5 GiB while the mock serves a stub, so ffprobe has to be
    # the witness here: without it the truncation guard would reject the file.
    monkeypatch.setattr(
        "onionvault.pipeline.probe_video", lambda path: {"ok": True, "duration": 10.0, "height": 720}
    )
    row = _pending_rows(state, mock, 1)[0]
    budget = 2 * GB
    state.settings.set_many(
        {
            "min_free_gb": 0,
            "download_reserve_gb": 1.5,
            "max_file_gb": 10,
            "storage_budget_gb": budget / GB,
        }
    )
    state.db.update_media(int(row["id"]), size=int(1.5 * GB))

    assert _run_one(state, row) == "done"


def test_a_row_over_the_size_limit_fails_instead_of_waiting_forever(state, mock):
    row = _pending_rows(state, mock, 1)[0]
    state.settings.set_many({"min_free_gb": 0, "max_file_gb": 1, "storage_budget_gb": 11})
    state.db.update_media(int(row["id"]), size=2 * GB)

    assert _run_one(state, row) == "failed"
    media = state.db.media(int(row["id"]))
    assert media["status"] == "failed"
    counts = state.db.job_counts()["download"]
    assert counts["failed"] == 1 and counts["queued"] == 0
