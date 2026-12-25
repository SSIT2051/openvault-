from __future__ import annotations

import pytest

from onionvault.cloud import CloudSync

from .helpers import MockHTTP, install_supabase_mgmt, install_turso

CLOUD_ROW = {
    "id": 7001,
    "url": "https://cdn.example/7001.m3u8",
    "page_url": "https://source.example/v/7001",
    "title": "Cloud video",
    "tags": "action,hd",
    "filename": "cloud.mp4",
    "status": "purged",
    "kind": "stream",
    "size": 2048,
    "source": "source.example",
    "remote_code": "dood7001",
    "remote_url": "https://doodstream.com/e/dood7001",
    "streamtape_id": "st7001",
    "streamtape_url": "https://streamtape.com/v/st7001/cloud.mp4",
    "streamtape_remote_id": "st7001",
    "upvid_id": "uv7001",
    "upvid_url": "https://upvid.io/e/uv7001",
    "upvid_page": "https://upvid.io/e/uv7001",
    "upvid_thumb": "https://upvid.io/thumb.jpg",
    "thumb_url": "https://source.example/thumb.jpg",
    "thumb_splash": False,
    "duration": 61,
    "remote_views": 5,
    "bytes_done": 2048,
    "created_at": "2026-12-01T00:00:00+00:00",
    "updated_at": "2026-12-02T00:00:00+00:00",
}


@pytest.fixture()
def mock():
    server = MockHTTP()
    yield server
    server.close()


def _sync(state) -> CloudSync:
    return CloudSync(state.db, state.settings)


def test_requires_a_backend(state):
    cloud = _sync(state)
    assert cloud.configured() is False
    assert cloud.status()["turso"]["ok"] is False
    assert cloud.sync() == {"pushed": 0, "backends": []}


def test_cloud_row_maps_every_host_column(state):
    media_id = state.db.add_media("https://source.example/v/1", title="Local")
    state.db.set_host(media_id, "doodstream", remote_id="d1", url="https://doodstream.com/e/d1")
    state.db.set_host(media_id, "streamtape", remote_id="s1", url="https://streamtape.com/v/s1/x.mp4")
    state.db.set_host(media_id, "upvid", remote_id="u1", url="https://upvid.io/e/u1", page="https://upvid.io/e/u1", thumb="https://upvid.io/t.jpg")

    media = state.db.media(media_id)
    row = _sync(state).cloud_row(media, state.db.hosts_for(media_id))
    assert row["remote_code"] == "d1"
    assert row["remote_url"] == "https://doodstream.com/e/d1"
    assert row["streamtape_id"] == "s1"
    assert row["streamtape_remote_id"] == "s1"
    assert row["upvid_id"] == "u1"
    assert row["upvid_page"] == "https://upvid.io/e/u1"
    assert row["upvid_thumb"] == "https://upvid.io/t.jpg"
    assert row["local_path"] == ""


def test_sync_pushes_to_turso(mock, state):
    endpoint = install_turso(mock, rows=[CLOUD_ROW])
    state.settings.set_many({"turso_url": endpoint, "turso_token": "db-token"})
    media_id = state.db.add_media("https://source.example/v/1", title="Local")
    state.db.set_host(media_id, "doodstream", remote_id="d1", url="https://doodstream.com/e/d1")

    cloud = _sync(state)
    assert cloud.configured() is True
    result = cloud.sync()
    assert result["pushed"] == 1
    assert "turso" in result["backends"]
    assert mock.state["turso"]["upserts"]
    assert state.db.media(media_id)["synced_at"]
    assert cloud.sync()["pushed"] == 0


def test_sync_pushes_to_supabase_management_api(mock, state):
    endpoint = install_supabase_mgmt(mock, rows=[CLOUD_ROW])
    state.settings.set_many(
        {
            "supabase_project": "test-project",
            "supabase_mgmt_token": "pat",
            "supabase_mgmt_url": endpoint,
        }
    )
    media_id = state.db.add_media("https://source.example/v/2", title="Local")
    cloud = _sync(state)
    assert cloud.status()["supabase"]["mode"] == "mgmt"
    result = cloud.sync()
    assert result["pushed"] == 1
    assert result["backends"] == ["supabase:mgmt"]
    assert mock.state["supabase"]["queries"]
    assert "insert into onionvault_media" in mock.state["supabase"]["queries"][-1]
    assert state.db.media(media_id)["synced_at"]


def test_bootstrap_from_turso_restores_rows_and_mirrors(mock, state):
    rows = [CLOUD_ROW, {**CLOUD_ROW, "id": 7002, "page_url": "https://other.example/v/7002", "remote_code": "dood7002", "upvid_id": None, "upvid_url": None}]
    endpoint = install_turso(mock, rows=rows)
    state.settings.set_many({"turso_url": endpoint, "turso_token": "db-token"})

    result = _sync(state).bootstrap(source="turso")
    assert result["fetched"] == 2
    assert result["imported"] == 2
    assert result["mirrors"] == 5  # 3 hosts on row 1, 2 on row 2
    assert result["sites"] == 2

    restored = state.db.media(7001)
    assert restored["title"] == "Cloud video"
    assert restored["status"] == "purged"
    hosts_rows = state.db.hosts_for(7001)
    assert hosts_rows["doodstream"]["remote_id"] == "dood7001"
    assert hosts_rows["upvid"]["thumb"] == "https://upvid.io/thumb.jpg"

    second = _sync(state).bootstrap(source="turso")
    assert second["imported"] == 0


def test_bootstrap_from_supabase_management_api(mock, state):
    endpoint = install_supabase_mgmt(mock, rows=[CLOUD_ROW])
    state.settings.set_many(
        {
            "supabase_project": "test-project",
            "supabase_mgmt_token": "pat",
            "supabase_mgmt_url": endpoint,
        }
    )
    result = _sync(state).bootstrap(source="supabase")
    assert result["imported"] == 1
    assert state.db.media(7001)["page_url"] == "https://source.example/v/7001"
    assert state.db.media(7001)["url"] == "https://cdn.example/7001.m3u8"


def test_bootstrap_requires_backend(state):
    with pytest.raises(Exception) as excinfo:
        _sync(state).bootstrap(source="turso")
    assert "turso" in str(excinfo.value).lower()


def test_boolean_cells_are_written_as_sql_booleans():
    from onionvault.cloud import _sql_value

    # Postgres rejects 1 for a boolean column, so the literal must be true/false.
    assert _sql_value(True) == "true"
    assert _sql_value(False) == "false"
    assert _sql_value(3) == "3"


def test_the_third_host_publishes_into_the_columns_the_worker_reads(state):
    media_id = state.db.add_media("https://cosplaytele.com/v/5", title="Third copy")
    state.db.set_host(
        media_id, "hoster3", status="uploaded",
        remote_id="go123", url="https://gofile.io/d/go123",
    )
    media = state.db.media(media_id)
    row = state.cloud.cloud_row(media, state.db.hosts_for(media_id))

    assert row["vidmoly_id"] == "go123"
    assert row["vidmoly_url"] == "https://gofile.io/d/go123"
    assert row["vidmoly_embed"] == "https://gofile.io/d/go123"
