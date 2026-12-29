"""The disk contract: a byte budget, one headroom, and wide rows that run alone."""

from __future__ import annotations

import pytest

from onionvault import hosts
from onionvault.download import Downloader
from onionvault.storage import Storage

from .helpers import MockHTTP, hoster_settings

GB = 1024 ** 3


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


@pytest.fixture()
def budget(state):
    state.settings.set_many(
        {
            "storage_budget_gb": 19,
            "storage_headroom_gb": 1,
            "max_file_gb": 18,
            "wide_download_share": 0.5,
            "download_reserve_mb": 256,
            "min_free_gb": 0,
        }
    )
    return state


def test_capacity_keeps_a_headroom_and_clamps_the_file_cap(budget):
    assert budget.settings.budget_bytes() == 19 * GB
    assert budget.settings.capacity_bytes() == 18 * GB
    assert budget.settings.max_file_bytes() == 18 * GB

    budget.settings.set("max_file_gb", 40)
    assert budget.settings.max_file_bytes() == 18 * GB, "a file may never reserve past the capacity"


def test_a_wide_download_owns_the_disk(budget):
    storage = Storage(budget.db, budget.settings, budget.home / "media")

    admitted, reason = storage.try_reserve(12 * GB)
    assert admitted, reason
    # Nothing else may start while the 12 GiB row runs, not even a small clip:
    # the whole point is that the film finishes instead of being evicted.
    admitted, reason = storage.try_reserve(200 * 1024 ** 2)
    assert not admitted
    assert "wide" in reason

    storage.release(12 * GB)
    assert storage.try_reserve(200 * 1024 ** 2)[0]


def test_small_rows_run_as_many_as_fit(budget):
    storage = Storage(budget.db, budget.settings, budget.home / "media")
    for _ in range(3):
        assert storage.try_reserve(4 * GB)[0], "three 4 GiB rows fit inside 18 GiB"
    admitted, reason = storage.try_reserve(8 * GB)
    assert not admitted, "4+4+4+8 exceeds the capacity"
    assert "capacity" in reason


def test_an_unmeasured_reservation_is_capped(budget):
    """A site of films must not let one guess eat the budget."""
    storage = Storage(budget.db, budget.settings, budget.home / "media")
    assert storage.reservation_cap() == 3 * GB

    budget.settings.set("reservation_cap_gb", 0.05)
    assert storage.reservation_cap() == storage.reservation_floor(), "the floor wins"


def test_an_unmeasured_row_reserves_its_site_average(budget):
    site_id = budget.db.add_site("https://jav.guru/")
    for index, size in enumerate((1 * GB, 3 * GB)):
        media_id = budget.db.add_media(f"https://jav.guru/{index}")
        budget.db.update_media(media_id, site_id=site_id, size=size)

    row = {"id": 999, "site_id": site_id, "size": 0}
    assert budget.db.size_estimate(row) == 2 * GB


def test_the_biggest_row_is_queued_first_and_only_one_wide_row_waits(budget):
    site_id = budget.db.add_site("https://jav.guru/")
    big = budget.db.add_media("https://jav.guru/big")
    budget.db.update_media(big, site_id=site_id, size=15 * GB)
    second = budget.db.add_media("https://jav.guru/second")
    budget.db.update_media(second, site_id=site_id, size=14 * GB)
    for index in range(6):
        small = budget.db.add_media(f"https://jav.guru/small-{index}")
        budget.db.update_media(small, site_id=site_id, size=20 * 1024 ** 2)

    wide = int(budget.settings.capacity_bytes() * 0.5)
    budget.db.queue_downloads(3, wide_bytes=wide)

    queued = budget.db.query(
        "SELECT m.id, m.size FROM jobs j JOIN media m ON m.id = j.media_id "
        "WHERE j.kind = 'download' AND j.status = 'queued' ORDER BY j.id"
    )
    assert queued[0]["id"] == big, "the 15 GiB row goes to the head of the queue"
    assert sum(1 for row in queued if row["size"] >= wide) == 1


def test_a_repair_never_re_downloads_for_the_fallback_hoster(state, mock):
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media("https://site/v/1")
    state.db.set_host(media_id, "doodstream", remote_id="d1", status="uploaded")
    state.db.set_host(media_id, "byse", remote_id="b1", status="uploaded")
    state.db.set_host(media_id, "streamtape", remote_id="s1", status="uploaded")
    state.db.set_host(media_id, "upvid", remote_id="a1", status="uploaded")
    state.db.set_host(media_id, "upvid", remote_id="u1", status="uploaded")
    state.db.set_host(media_id, "doodstream", remote_id="d1", status="dead")

    queued = hosts.queue_repairs(state.db, state.settings)
    assert queued.get("doodstream", 0) == 0, "HD5 is the cheapest copy to lose"
    assert not state.db.query(
        "SELECT 1 FROM jobs WHERE kind = 'download' AND payload LIKE '%doodstream%'"
    )


def test_a_repair_waits_while_new_content_is_queued(state, mock):
    state.settings.set_many(hoster_settings(mock))
    media_id = state.db.add_media("https://site/v/1")
    for host in ("byse", "streamtape", "upvid"):
        state.db.set_host(media_id, host, remote_id=f"{host}1", status="dead")

    fresh = state.db.add_media("https://site/v/2")
    state.db.enqueue("download", fresh, {})

    queued = hosts.queue_repairs(state.db, state.settings)
    assert sum(queued.values()) == 0, "a re-download must not outrank new content"


def test_ytdlp_page_blocklist_is_remembered(budget):
    downloader = Downloader(budget.db, budget.settings, budget.home)
    media = {"id": 1, "page_url": "https://jav.guru/1093459/x", "site_id": None}
    low = ["https://cdn/x/240p.mp4"]
    assert downloader._prefer_ytdlp(media, low) is True

    Downloader._unsupported_pages.add("jav.guru")
    try:
        assert downloader._prefer_ytdlp(media, low) is False
    finally:
        Downloader._unsupported_pages.discard("jav.guru")


def test_a_leaked_hold_is_reaped_and_downloads_resume(budget):
    """One hold left behind refused every download for ever.

    The ledger used to be a counter plus a remembered widest hold: a thread that
    died between taking the hold and reaching its ``finally`` left both behind,
    and every later download was told "a wide download owns the disk" while the
    disk stood empty. Holds are keyed now, so the maintenance pass can drop the
    ones whose job is gone.
    """
    storage = Storage(budget.db, budget.settings, budget.home / "media")
    admitted, _ = storage.try_reserve(12 * GB, key="download-7")
    assert admitted
    assert storage.reserved_bytes() == 12 * GB

    # The job died; nothing releases the hold.
    dropped = storage.reap({"download-9"})
    assert dropped == 1
    assert storage.reserved_bytes() == 0

    admitted, reason = storage.try_reserve(12 * GB, key="download-9")
    assert admitted, reason


def test_a_hold_is_given_back_by_its_own_key(budget):
    storage = Storage(budget.db, budget.settings, budget.home / "media")
    storage.try_reserve(2 * GB, key="download-1")
    storage.try_reserve(3 * GB, key="download-2")
    storage.release(key="download-1")
    assert storage.reserved_bytes() == 3 * GB, "the other job's hold must survive"
    storage.release(key="download-2")
    assert storage.reserved_bytes() == 0


def test_reaping_keeps_holds_of_live_jobs(budget):
    storage = Storage(budget.db, budget.settings, budget.home / "media")
    storage.try_reserve(2 * GB, key="download-1")
    assert storage.reap({"download-1"}) == 0
    assert storage.reserved_bytes() == 2 * GB


def test_an_aged_hold_is_dropped_even_without_a_job(budget):
    """A relay hold has no job row, so only its age can retire it."""
    storage = Storage(budget.db, budget.settings, budget.home / "media")
    storage.try_reserve(2 * GB, key="relay-5")
    assert storage.reap(set(), max_age_seconds=3600) == 0
    with storage._reserve_lock:
        size, _stamp = storage._holds["relay-5"]
        storage._holds["relay-5"] = (size, 0.0)
    assert storage.reap(set(), max_age_seconds=3600) == 1
    assert storage.reserved_bytes() == 0
