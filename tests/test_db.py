from __future__ import annotations

from onionvault.db import Db, utcnow


def test_settings_roundtrip(tmp_path):
    db = Db(tmp_path / "ov.db")
    assert db.setting_raw("missing") is None
    db.set_setting("crawl_workers", 5)
    db.set_setting("site_name", "Vault")
    db.set_settings({"download_workers": 7})
    assert db.setting_raw("crawl_workers") == 5
    assert db.setting_raw("download_workers") == 7
    assert db.setting_raw("site_name") == "Vault"


def test_media_add_is_idempotent_per_page(tmp_path):
    db = Db(tmp_path / "ov.db")
    first = db.add_media("https://example.com/v/1", title="One", source="https://example.com")
    second = db.add_media("https://example.com/v/1", title="One again")
    assert first and second is None
    row = db.media_by_page("https://example.com/v/1")
    assert row["title"] == "One"


def test_media_status_transitions_and_counts(tmp_path):
    db = Db(tmp_path / "ov.db")
    media_id = db.add_media("https://example.com/v/1")
    assert db.media_counts()["pending"] == 1
    db.set_status(media_id, "downloading")
    assert db.media_counts()["downloading"] == 1
    db.set_status(media_id, "failed", "boom")
    assert db.media_counts()["failed"] == 1
    assert db.media(media_id)["error"] == "boom"


def test_update_media_ignores_unknown_columns(tmp_path):
    db = Db(tmp_path / "ov.db")
    media_id = db.add_media("https://example.com/v/1")
    db.update_media(media_id, title="New", nope="value")
    assert db.media(media_id)["title"] == "New"


def test_jobs_claim_lease_and_fail_retry(tmp_path):
    db = Db(tmp_path / "ov.db")
    media_id = db.add_media("https://example.com/v/1")
    job_id = db.enqueue("download", media_id)
    assert job_id

    claimed = db.claim_job("download", "node-a")
    assert claimed["id"] == job_id and claimed["node"] == "node-a"
    assert db.claim_job("download", "node-b") is None

    # expired lease is reset and can be claimed again
    db.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = ?", ("2000-01-01T00:00:00+00:00", job_id))
    assert db.reset_stale_jobs(60) == 1
    assert db.job(job_id)["status"] == "queued"

    # A dead node is not the job's fault: the lease reset did not spend an attempt.
    assert db.job(job_id)["attempts"] == 0

    for expected in (1, 2):
        claimed = db.claim_job("download", "node-a")
        status = db.job_fail(
            int(claimed["id"]), "temporary", retry=True, max_attempts=3, backoff_seconds=0
        )
        assert status == "queued"
        assert db.job(job_id)["attempts"] == expected

    claimed = db.claim_job("download", "node-a")
    assert claimed["attempts"] == 3
    status = db.job_fail(int(claimed["id"]), "temporary", retry=True, max_attempts=3, backoff_seconds=0)
    assert status == "failed", "the third failure is the last retry"
    assert db.job_counts()["download"]["failed"] == 1


def test_job_defer_and_done(tmp_path):
    db = Db(tmp_path / "ov.db")
    media_id = db.add_media("https://example.com/v/1")
    job_id = db.enqueue("upload", media_id, {"host": "doodstream"})
    claimed = db.claim_job("upload", "sandbox")
    db.job_defer(int(claimed["id"]), "deferred for tests")
    row = db.job(job_id)
    assert row["status"] == "queued" and row["lease_id"] == ""
    assert row["run_after"], "a deferral must back off, not re-queue instantly"
    assert db.claim_job("upload", "sandbox") is None

    db.job_defer(int(claimed["id"]), "ready again", backoff_seconds=0)
    claimed = db.claim_job("upload", "sandbox")
    db.job_done(int(claimed["id"]))
    assert db.job(job_id)["status"] == "done"


def test_enqueue_deduplicates_active_jobs(tmp_path):
    db = Db(tmp_path / "ov.db")
    media_id = db.add_media("https://example.com/v/1")
    assert db.enqueue("download", media_id)
    assert db.enqueue("download", media_id) is None


def test_host_rows_and_missing_queries(tmp_path):
    db = Db(tmp_path / "ov.db")
    media_one = db.add_media("https://example.com/v/1")
    media_two = db.add_media("https://example.com/v/2")
    db.set_host(media_one, "doodstream", remote_id="abc", url="https://dood.example/e/abc", status="uploaded")
    db.set_status(media_one, "uploaded")

    assert db.hosts_for(media_one)["doodstream"]["remote_id"] == "abc"
    assert db.uploaded_missing_host_count("streamtape") == 1
    # only Doodstream holds a copy, so the row cannot be fetched again and the
    # queue leaves it alone; the write-off pass still sees the gap.
    assert db.missing_host_media("streamtape", 10) == []
    assert [row["id"] for row in db.missing_host_media("streamtape", 10, fetchable=False)] == [
        media_one
    ]

    # media_one is still missing its streamtape mirror, so the count stays 1
    db.set_host(media_two, "streamtape", remote_id="st1", url="https://st.example/e/st1", status="uploaded")
    db.set_status(media_two, "downloaded")
    assert db.uploaded_missing_host_count("streamtape") == 1

    db.set_host(media_one, "streamtape", remote_id="st0", url="https://st.example/e/st0", status="uploaded")
    assert db.uploaded_missing_host_count("streamtape") == 0
    assert db.missing_host_media("streamtape", 10) == []


def test_public_catalogue_filters_and_sorts(tmp_path):
    db = Db(tmp_path / "ov.db")
    first = db.add_media("https://example.com/v/1", title="Alpha", tags="action,hd")
    second = db.add_media("https://example.com/v/2", title="Beta", tags="comedy")
    for media_id in (first, second):
        db.set_host(media_id, "upvid", remote_id=f"u{media_id}", url=f"https://up.example/e/u{media_id}", status="uploaded")
        db.set_status(media_id, "uploaded")
    db.update_media(first, views=10, created_at="2024-01-01T00:00:00+00:00")
    db.update_media(second, views=50, created_at="2024-06-01T00:00:00+00:00")

    hidden = db.add_media("https://example.com/v/3", title="Hidden")
    db.set_status(hidden, "pending")

    rows, total = db.public_media(limit=10)
    assert total == 2 and len(rows) == 2

    rows, total = db.public_media(limit=10, q="beta")
    assert total == 1 and rows[0]["id"] == second

    rows, _ = db.public_media(limit=10, tag="action")
    assert [row["id"] for row in rows] == [first]

    rows, _ = db.public_media(limit=10, sort="best")
    assert [row["id"] for row in rows] == [second, first]

    rows, _ = db.public_media(limit=10, sort="old")
    assert [row["id"] for row in rows] == [first, second]

    assert db.public_item(hidden) is None
    assert db.public_item(first)["title"] == "Alpha"


def test_catalogue_coverage_counts_hosts(tmp_path):
    db = Db(tmp_path / "ov.db")
    only_one = db.add_media("https://example.com/v/1")
    two_hosts = db.add_media("https://example.com/v/2")
    db.set_host(only_one, "byse", remote_id="b1", url="https://byse.example/d/b1", status="uploaded")
    db.set_host(two_hosts, "byse", remote_id="b2", url="https://byse.example/d/b2", status="uploaded")
    db.set_host(two_hosts, "streamtape", remote_id="s2", url="https://st.example/e/s2", status="uploaded")
    db.set_status(only_one, "uploaded")
    db.set_status(two_hosts, "uploaded")

    coverage = db.catalogue_coverage()
    assert coverage["total"] == 2
    # HD1 is Streamtape and HD2 Byse; a slot nobody holds reads zero.
    assert coverage["hd1"] == 1 and coverage["hd2"] == 2
    assert coverage["hd3"] == 0 and coverage["hd4"] == 0
    assert coverage["both"] == 1
    assert db.tag_counts(5) == []


def test_import_media_keeps_cloud_ids(tmp_path):
    db = Db(tmp_path / "ov.db")
    imported = db.import_media(
        [
            {
                "id": 5001,
                "page_url": "https://example.com/v/9",
                "url": "https://cdn.example/9.m3u8",
                "title": "Imported",
                "tags": "a,b",
                "status": "pending",
                "created_at": utcnow(),
                "updated_at": utcnow(),
            }
        ]
    )
    assert imported == 1
    row = db.media(5001)
    assert row["title"] == "Imported" and row["url"].endswith("9.m3u8")
    assert db.import_media([{"id": 5002, "page_url": "https://example.com/v/9"}]) == 0


def test_events_and_pruning(tmp_path):
    db = Db(tmp_path / "ov.db")
    # Distinct wording: a repeat of the same fault is counted, not written twice.
    for word in ("alpha", "beta", "gamma", "delta", "epsilon"):
        db.event("test", f"event {word}")
    events = db.events(limit=3)
    assert len(events) == 3 and events[0]["message"] == "event epsilon"
    db.prune_events(2)
    assert len(db.events(limit=10)) == 2


def test_trim_jobs_keeps_oldest_queue(tmp_path):
    db = Db(tmp_path / "ov.db")
    ids = []
    for index in range(5):
        media_id = db.add_media(f"https://example.com/v/{index}")
        ids.append(db.enqueue("download", media_id))
    removed = db.trim_jobs("download", 2)
    assert removed == 3
    remaining = db.query("SELECT id FROM jobs WHERE kind='download' ORDER BY id")
    assert [row["id"] for row in remaining] == ids[:2]


def test_site_crud(tmp_path):
    db = Db(tmp_path / "ov.db")
    site_id = db.add_site("https://example.com", adapter="generic", depth=2, max_pages=10)
    site = db.site(site_id)
    assert site["url"] == "https://example.com" and site["enabled"] == 1
    db.update_site(site_id, enabled=False, note="paused")
    site = db.site(site_id)
    assert site["enabled"] == 0 and site["note"] == "paused"
    assert db.sites(enabled_only=True) == []
    db.delete_site(site_id)
    assert db.site(site_id) is None


def test_downloaded_without_upload_jobs(tmp_path):
    db = Db(tmp_path / "ov.db")
    media_id = db.add_media("https://example.com/v/1")
    db.set_status(media_id, "downloaded")
    db.update_media(media_id, local_path=str(tmp_path / "x.mp4"))
    rows = db.downloaded_without_upload_jobs(["doodstream"], 10)
    assert [row["id"] for row in rows] == [media_id]
    db.enqueue("upload", media_id, {"host": "doodstream"})
    assert db.downloaded_without_upload_jobs(["doodstream"], 10) == []


def test_mark_uploading_keeps_a_settled_row_settled(tmp_path):
    """The slower of two hosters finishing a row must not demote it."""
    db = Db(tmp_path / "ov.db")
    settled = db.add_media("https://example.com/v/1")
    db.set_status(settled, "uploaded")
    db.mark_uploading(settled)
    assert db.media(settled)["status"] == "uploaded"

    busy = db.add_media("https://example.com/v/2")
    db.set_status(busy, "downloaded")
    db.mark_uploading(busy)
    assert db.media(busy)["status"] == "uploading"


def test_orphaned_downloads_skips_rows_with_a_live_job(tmp_path):
    db = Db(tmp_path / "ov.db")
    stranded = db.add_media("https://example.com/v/1")
    db.set_status(stranded, "downloading")
    live = db.add_media("https://example.com/v/2")
    db.set_status(live, "downloading")
    db.enqueue("download", live, {"reason": "repair"})

    assert [row["id"] for row in db.orphaned_downloads(10)] == [stranded]


def test_waiting_for_space_does_not_spend_attempts(tmp_path):
    """A full disk defers a job; it must not exhaust the retries it needs later."""
    db = Db(tmp_path / "jobs.db")
    media_id = db.add_media("https://example.com/v/1")
    db.enqueue("download", media_id)
    for _ in range(4):
        claimed = db.claim_job("download", "sandbox")
        db.job_defer(int(claimed["id"]), "storage budget reached", backoff_seconds=0)

    row = db.one("SELECT status, attempts, run_after FROM jobs WHERE id = ?", (claimed["id"],))
    assert row["status"] == "queued"
    assert row["attempts"] == 0


def test_the_queue_serves_a_live_site_before_the_imported_backlog(tmp_path):
    db = Db(tmp_path / "queue.db")
    site = db.add_site("https://live.example/", adapter="html-list", depth=1, max_pages=5)
    legacy = db.add_media("https://legacy.example/v/1", title="Old import")
    live = db.add_media("https://live.example/v/2", site_id=site, title="Live site")

    assert db.queue_downloads(4) == 2
    first = db.one("SELECT media_id FROM jobs WHERE kind = 'download' ORDER BY id")
    assert int(first["media_id"]) == int(live)
    assert int(legacy) != int(live)


def test_the_queue_takes_one_row_from_each_site_in_turn(tmp_path):
    db = Db(tmp_path / "queue3.db")
    first = db.add_site("https://a.example/", adapter="html-list", depth=1, max_pages=5)
    second = db.add_site("https://b.example/", adapter="html-list", depth=1, max_pages=5)
    for index in range(3):
        db.add_media(f"https://a.example/v/{index}", site_id=first, title=f"a{index}")
    for index in range(6):
        db.add_media(f"https://b.example/v/{index}", site_id=second, title=f"b{index}")

    assert db.queue_downloads(4) == 4
    titles = [
        row["title"]
        for row in db.query(
            "SELECT m.title FROM jobs j JOIN media m ON m.id = j.media_id "
            "WHERE j.kind = 'download' ORDER BY j.id"
        )
    ]
    assert titles == ["a0", "b0", "a1", "b1"]


def test_a_retired_import_is_not_queued_twice(tmp_path):
    db = Db(tmp_path / "queue2.db")
    db.add_site("https://live.example/", adapter="html-list", depth=1, max_pages=5)
    legacy = db.add_media("https://legacy.example/v/1", title="Old import")
    job = db.one(
        "INSERT INTO jobs(kind, media_id, payload, status, created_at, updated_at) "
        "VALUES ('download', ?, '{}', 'failed', '', '') RETURNING id",
        (int(legacy),),
    )
    assert job

    assert db.queue_downloads(4) == 0


def test_a_remote_node_is_not_handed_a_pinned_job(tmp_path):
    db = Db(tmp_path / "pinned.db")
    site = db.add_site("https://hard.example/", adapter="html-list", depth=1, max_pages=5)
    db.execute("UPDATE sites SET config = ? WHERE id = ?", ('{"local_only": true}', site))
    pinned = db.add_media("https://hard.example/v/1", site_id=site, title="Needs a browser")
    db.queue_downloads(4)

    assert db.claim_job("download", "vps-node") is None
    job = db.claim_job("download", "sandbox", local_only=True)
    assert int(job["media_id"]) == int(pinned)


def test_expire_long_jobs_frees_a_slot_that_never_finishes(state):
    """A download that hangs heart-beats forever and holds its slot."""
    site = state.db.add_site("https://hang.example/", adapter="html-list", depth=1, max_pages=2)
    state.db.add_media("https://hang.example/v/1", site_id=site, title="stuck")
    state.db.queue_downloads(2)
    job = state.db.claim_job("download", "sandbox")
    assert state.db.expire_long_jobs(120) == 0

    state.db.execute(
        "UPDATE jobs SET started_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (job["id"],)
    )
    assert state.db.expire_long_jobs(120) == 1
    assert state.db.job(int(job["id"]))["status"] == "failed"
    assert state.db.media(int(job["media_id"]))["status"] == "failed"
    assert "gave up after 120 minutes" in state.db.job(int(job["id"]))["error"]


def test_a_slow_site_cannot_take_every_download_slot(state):
    """jav.guru pages that never resolve used to hold all the slots."""
    slow = state.db.add_site(
        "https://slow.example/", adapter="html-list", config={"max_active": 1}, depth=1, max_pages=2
    )
    fast = state.db.add_site("https://fast.example/", adapter="html-list", depth=1, max_pages=2)
    for number in range(1, 4):
        state.db.add_media(f"https://slow.example/v/{number}", site_id=slow, title=f"s{number}")
        state.db.add_media(f"https://fast.example/v/{number}", site_id=fast, title=f"f{number}")
    state.db.queue_downloads(10)

    first = state.db.claim_job("download", "sandbox")
    assert first is not None
    claimed = [first]
    while (job := state.db.claim_job("download", "sandbox")) is not None:
        claimed.append(job)
        if len(claimed) > 8:
            break
    slow_running = sum(
        1
        for job in claimed
        if (state.db.media(int(job["media_id"]))["site_id"]) == slow
    )
    assert slow_running == 1
    assert len(claimed) >= 4


def test_a_visitor_twin_must_already_be_published(state):
    pending = state.db.add_media("https://site/v/pending", title="Pending Twin")
    state.db.update_media(pending, size=10_000_000, duration=300)
    state.db.set_status(pending, "downloaded")

    assert state.db.find_content_duplicate(0, 300, 10_000_000)["id"] == pending
    assert state.db.find_content_duplicate(0, 300, 10_000_000, published_only=True) is None

    state.db.set_host(pending, "streamtape", remote_id="st-pending")
    state.db.set_status(pending, "uploaded")
    assert state.db.find_content_duplicate(0, 300, 10_000_000, published_only=True)["id"] == pending


def test_a_capped_site_takes_only_the_queue_slots_it_can_use(state):
    """A capped site used to fill every slot with rows no worker could claim."""
    capped = state.db.add_site("https://capped.example/", config={"max_active": 1})
    free = state.db.add_site("https://free.example/")
    for index in range(5):
        state.db.add_media(f"https://capped.example/v/{index}", site_id=capped)
        state.db.add_media(f"https://free.example/v/{index}", site_id=free)

    assert state.db.queue_downloads(10) == 6
    queued = lambda site: state.db.scalar(  # noqa: E731
        "SELECT COUNT(*) FROM jobs j JOIN media m ON m.id = j.media_id "
        "WHERE m.site_id = ? AND j.status = 'queued'",
        (site,),
    )
    assert queued(capped) == 1
    assert queued(free) == 5, "the uncapped site keeps its slots"

    state.db.execute(
        "UPDATE jobs SET status = 'done' WHERE media_id IN "
        "(SELECT id FROM media WHERE site_id = ?)",
        (capped,),
    )
    assert state.db.queue_downloads(10) == 1, "the freed slot is refilled"
    assert queued(capped) == 1


def test_concurrent_enqueue_adds_one_job(tmp_path):
    """Two threads that ask at the same moment used to both see an empty queue.

    The check and the insert are one statement now, so a row cannot get two
    downloads (and two full uploads of the same film).
    """
    import threading

    db = Db(tmp_path / "ov.db")
    media_id = db.add_media("https://example.com/v/race")
    ready = threading.Barrier(8)
    added: list[int | None] = []
    lock = threading.Lock()

    def ask():
        ready.wait()
        job_id = db.enqueue("upload", media_id, {"host": "byse"})
        with lock:
            added.append(job_id)

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(added) == 8
    assert [job_id for job_id in added if job_id] and len([j for j in added if j]) == 1
    assert db.scalar("SELECT COUNT(*) FROM jobs WHERE media_id = ?", (media_id,)) == 1


def test_enqueue_after_a_done_job_queues_again(tmp_path):
    db = Db(tmp_path / "ov.db")
    media_id = db.add_media("https://example.com/v/again")
    first = db.enqueue("upload", media_id, {"host": "byse"})
    db.job_done(first)
    second = db.enqueue("upload", media_id, {"host": "byse"})
    assert second and second != first
