from __future__ import annotations

from onionvault.storage import Storage, human


def test_human_bytes():
    assert human(0) == "0 B"
    assert human(2048) == "2.0 KiB"
    assert human(5 * 1024 ** 3) == "5.0 GiB"


def test_used_bytes_and_overview(state):
    storage = Storage(state.db, state.settings, state.home / "media")
    media_id = state.db.add_media("https://site/v/1")
    path = storage.path_for(state.db.media(media_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 1024)
    state.db.update_media(media_id, local_path=str(path), size=1024, status="downloaded")

    assert storage.used_bytes() == 1024
    overview = storage.overview()
    assert overview["used_bytes"] == 1024
    assert overview["budget_bytes"] == state.settings.budget_bytes()
    assert overview["free_bytes"] > 0

    freed = storage.purge_media(state.db.media(media_id))
    assert freed == 1024
    assert not path.exists()
    assert state.db.media(media_id)["local_path"] == ""


def test_can_admit_respects_budget(state):
    storage = Storage(state.db, state.settings, state.home / "media")
    budget = state.settings.budget_bytes()
    assert storage.can_admit(0)[0] is True
    assert storage.can_admit(budget + 1)[0] is False

    state.settings.set("storage_budget_gb", 0)
    ok, reason = storage.can_admit(0)
    assert ok is False and "capacity" in reason


def test_purge_uploaded_only_touches_mirrored_media(state):
    storage = Storage(state.db, state.settings, state.home / "media")
    uploaded = state.db.add_media("https://site/v/1")
    pending = state.db.add_media("https://site/v/2")
    for media_id, status in ((uploaded, "uploaded"), (pending, "downloaded")):
        path = storage.path_for(state.db.media(media_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"y" * 256)
        state.db.update_media(media_id, local_path=str(path), size=256, status=status)

    files, freed = storage.purge_uploaded()
    assert (files, freed) == (1, 256)
    assert state.db.media(uploaded)["local_path"] == ""
    assert state.db.media(pending)["local_path"]


def test_evict_to_fit_frees_oldest_uploads(state):
    storage = Storage(state.db, state.settings, state.home / "media")
    for index in range(3):
        media_id = state.db.add_media(f"https://site/v/{index}")
        path = storage.path_for(state.db.media(media_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"z" * 100)
        state.db.update_media(media_id, local_path=str(path), size=100, status="uploaded")

    freed = storage.evict_to_fit(200)
    assert freed == 200
    assert storage.used_bytes() == 100


def test_orphans_are_detected(state):
    storage = Storage(state.db, state.settings, state.home / "media")
    media_id = state.db.add_media("https://site/v/1")
    keeper = storage.path_for(state.db.media(media_id))
    keeper.parent.mkdir(parents=True, exist_ok=True)
    keeper.write_bytes(b"k")
    state.db.update_media(media_id, local_path=str(keeper))

    orphan = keeper.parent / "000999__orphan.mp4"
    orphan.write_bytes(b"o")
    import os
    import time

    old = time.time() - 7200
    os.utime(orphan, (old, old))

    found = storage.orphans(older_than_seconds=3600)
    assert orphan in found and keeper not in found


def test_purge_refuses_anything_outside_the_media_directory(state, tmp_path):
    """local_path can arrive from a restored bundle or a hand-edited row, and
    the purge runs on a timer: pointed at ov.db it would take the catalogue."""
    storage = state.storage
    database = tmp_path / "ov" / "ov.db"
    assert database.exists()

    assert storage.purge(database) == 0
    assert database.exists(), "the database must survive a purge"

    inside = storage.media_dir / "000001.mp4"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(b"x" * 32)
    assert storage.purge(inside) == 32
    assert not inside.exists()
