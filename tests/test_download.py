from __future__ import annotations

import pytest

from onionvault.download import DownloadCancelled, DownloadError, Downloader

from .helpers import MP4_BYTES, MockHTTP, install_site


@pytest.fixture()
def mock():
    server = MockHTTP()
    server.site_root = install_site(server)  # type: ignore[attr-defined]
    yield server
    server.close()


def _media(state, mock, page="/site/v/1", adapter="generic") -> dict:
    site_id = state.db.add_site(mock.url, adapter=adapter, depth=-1, max_pages=5)
    media_id = state.db.add_media(
        f"{mock.url}{page}", site_id=site_id, title="Clip", source="127.0.0.1"
    )
    return state.db.media(media_id)


def test_direct_download_writes_file(state, mock):
    media = _media(state, mock)
    downloader = Downloader(state.db, state.settings, state.home / "media")
    updates: list[dict] = []
    result = downloader.download(media, progress=updates.append)

    assert result.path.exists()
    assert result.size == len(MP4_BYTES)
    assert result.path.read_bytes() == MP4_BYTES
    assert result.method in {"direct", "yt-dlp"}
    assert result.title == "First video"
    assert result.duration == pytest.approx(42)
    assert result.thumb.endswith("/thumb/1.jpg")
    assert any(update.get("status") == "downloading" for update in updates)


def test_resolution_prefers_page_stream(state, mock):
    media = _media(state, mock)
    downloader = Downloader(state.db, state.settings, state.home / "media")
    resolution = downloader.resolve(media)
    assert resolution["stream_url"] == f"{mock.url}/site/media/1.mp4"
    assert resolution["referer"] == media["page_url"]
    assert resolution["duration"] == pytest.approx(42)


def test_max_file_size_is_enforced(state, mock):
    state.settings.set("max_file_gb", 0.000001)  # ~1 KiB
    media = _media(state, mock)
    downloader = Downloader(state.db, state.settings, state.home / "media")
    with pytest.raises(DownloadError) as excinfo:
        downloader.download(media)
    assert "max" in str(excinfo.value).lower() or "large" in str(excinfo.value).lower()


def test_download_honours_cancel(state, mock):
    media = _media(state, mock)
    downloader = Downloader(state.db, state.settings, state.home / "media")
    with pytest.raises(DownloadCancelled):
        downloader.download(media, should_stop=lambda: True)


def test_page_without_stream_fails(state, mock):
    site_id = state.db.add_site(mock.url, adapter="generic", depth=-1, max_pages=5)
    media_id = state.db.add_media(f"{mock.url}/empty", site_id=site_id, title="Empty")

    mock.route("GET", "/empty", lambda req: (200, "<html><body>nothing</body></html>", {"Content-Type": "text/html"}))
    downloader = Downloader(state.db, state.settings, state.home / "media")
    with pytest.raises(DownloadError):
        downloader.download(state.db.media(media_id))


def test_ytdlp_path_downloads_direct_url(state, mock):
    """The yt-dlp fallback is real code, so exercise it against the mock server."""
    media = _media(state, mock)
    downloader = Downloader(state.db, state.settings, state.home / "media")
    base = state.home / "media" / "ytdlp_test"
    result = downloader._ytdlp(
        f"{mock.url}/site/media/1.mp4",
        base,
        media["page_url"],
        lambda payload: None,
        lambda: None,
        state.settings.max_file_bytes(),
    )
    assert result.path.exists() and result.size == len(MP4_BYTES)
