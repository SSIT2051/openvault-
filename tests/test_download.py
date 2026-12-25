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


def test_cookies_are_handed_to_ytdlp_from_settings(state, mock):
    """Tube sites serve a trailer unless the operator's account is present."""
    state.settings.set("ytdlp_cookies", "# Netscape HTTP Cookie File\n.pornhub.com\tTRUE\t/\tTRUE\t0\tkey\tvalue\n")
    downloader = Downloader(state.db, state.settings, state.home / "media")
    cookie_file = downloader._cookie_file()

    assert cookie_file and cookie_file.exists()
    assert cookie_file.stat().st_mode & 0o777 == 0o600
    assert "key\tvalue" in cookie_file.read_text()
    assert cookie_file.parent == state.home

    state.settings.set("ytdlp_cookies", "")
    assert downloader._cookie_file() is None


def test_ytdlp_metadata_outranks_the_scraped_duration(state, mock):
    """A tube page carries related videos' durations, so the player's word wins."""
    from onionvault.download import DownloadResult
    from pathlib import Path

    downloader = Downloader(state.db, state.settings, state.home / "media")
    result = DownloadResult(
        path=Path("/dev/null"), size=1, duration=34.8, method="yt-dlp", source_duration=34.0
    )
    downloader._check_duration(result, 736.0)  # a related video's length: not evidence

    stale_file = state.home / "media" / "stale.mp4"
    stale_file.write_bytes(b"x")
    stale = DownloadResult(path=stale_file, size=1, duration=9.2, method="yt-dlp", source_duration=34.0)
    with pytest.raises(DownloadError):
        downloader._check_duration(stale, 34.0)
    assert not stale_file.exists()


def test_the_file_keeps_its_own_duration_over_a_scraped_one(state):
    """A tube page's duration can belong to a related video; the file cannot lie."""
    from pathlib import Path

    from onionvault.download import DownloadResult

    downloader = Downloader(state.db, state.settings, state.home / "media")
    result = DownloadResult(path=Path("/dev/null"), size=1, duration=366.5, method="yt-dlp")
    decorated = downloader._decorate(result, {"duration": 727.0}, {"title": "clip"})
    assert decorated.duration == 366.5

    silent = DownloadResult(path=Path("/dev/null"), size=1, duration=0.0, method="direct")
    assert downloader._decorate(silent, {"duration": 727.0}, {}).duration == 727.0


def test_a_scraped_duration_only_rules_out_previews(state):
    from pathlib import Path

    from onionvault.download import DownloadError, DownloadResult

    downloader = Downloader(state.db, state.settings, state.home / "media")
    # 60% of the scraped length: a short listing, not a preview, so it stands.
    short = DownloadResult(path=Path("/dev/null"), size=1, duration=180.0)
    downloader._check_duration(short, 300.0)

    preview_file = state.home / "media" / "preview.mp4"
    preview_file.parent.mkdir(parents=True, exist_ok=True)
    preview_file.write_bytes(b"x")
    preview = DownloadResult(path=preview_file, size=1, duration=9.0)
    with pytest.raises(DownloadError):
        downloader._check_duration(preview, 300.0)
    assert not preview_file.exists()


def test_clean_title_drops_a_stream_file_name():
    from onionvault.download import clean_title

    assert clean_title("master") == ""
    assert clean_title("Index", "https://cdn.example/a/index.m3u8") == ""
    assert clean_title("index.m3u8", "https://cdn.example/a/index.m3u8") == ""
    assert clean_title("[C-3006] Dimly lit sex", "https://cdn.example/master.m3u8") == "[C-3006] Dimly lit sex"
