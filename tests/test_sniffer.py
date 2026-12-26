from __future__ import annotations

import pytest

from onionvault import sniffer
from onionvault.download import Downloader

from .helpers import MP4_BYTES, MockHTTP, install_site


@pytest.fixture()
def mock():
    server = MockHTTP()
    server.site_root = install_site(server)  # type: ignore[attr-defined]
    yield server
    server.close()


def test_rank_prefers_playlists_and_drops_noise():
    urls = [
        "https://cdn.example/film.mp4?token=1",
        "https://cdn.example/master.m3u8?token=1",
        "https://cdn.example/master.m3u8?token=1",
        "https://doubleclick.example/film.mp4",
        "https://cdn.example/still.jpg",
        "https://cdn.example/preview.mp4",
        "https://cdn.example/other.webm",
    ]
    assert sniffer.rank(urls) == [
        "https://cdn.example/master.m3u8?token=1",
        "https://cdn.example/film.mp4?token=1",
        "https://cdn.example/other.webm",
    ]


def test_rank_puts_the_master_playlist_first():
    urls = [
        "https://cdn.example/hls/480p.h264.mp4.m3u8",
        "https://cdn.example/hls/master.m3u8",
        "https://cdn.example/hls/1080p.h264.mp4.m3u8",
    ]
    assert sniffer.rank(urls)[0] == "https://cdn.example/hls/master.m3u8"


def test_media_like_ignores_non_media():
    assert sniffer.media_like("https://h/a/b.m3u8")
    assert not sniffer.media_like("https://h/a/b.jpg")
    assert not sniffer.media_like("https://h/ads/b.mp4")
    assert not sniffer.media_like("")


def test_sniff_without_a_browser_says_so(monkeypatch):
    monkeypatch.setattr(sniffer, "available", lambda: False)
    found = sniffer.sniff("https://example.test/watch")
    assert found == {"urls": [], "challenge": False, "error": "browser unavailable"}


def test_sniff_reports_a_driver_failure(monkeypatch):
    monkeypatch.setattr(sniffer, "available", lambda: True)

    def broken(*_args, **_kwargs):
        raise RuntimeError("browser exited")

    found = sniffer.sniff("https://example.test/watch", driver=broken)
    assert found["urls"] == [] and found["challenge"] is False
    assert "browser exited" in found["error"]


def test_sniff_ranks_what_the_driver_saw(monkeypatch):
    monkeypatch.setattr(sniffer, "available", lambda: True)

    def driver(_url, _wait, _timeout):
        return [
            "https://cdn.example/poster.jpg",
            "https://cdn.example/sd.mp4",
            "https://cdn.example/hd.m3u8",
        ]

    found = sniffer.sniff("https://example.test/watch", driver=driver)
    assert found["urls"] == ["https://cdn.example/hd.m3u8", "https://cdn.example/sd.mp4"]
    assert found["error"] == ""


def _no_stream_media(state, mock, page: str) -> dict:
    site_id = state.db.add_site(mock.url, adapter="generic", depth=-1, max_pages=5)
    media_id = state.db.add_media(
        f"{mock.url}{page}", site_id=site_id, title="Hidden", source="127.0.0.1"
    )
    return state.db.media(media_id)


def test_download_falls_back_to_a_sniffed_stream(state, mock, monkeypatch):
    mock.route(
        "GET",
        "/site/hidden/1",
        lambda req: (200, "<html><head><title>Hidden</title></head><body>no player</body></html>", {"Content-Type": "text/html"}),
    )
    media = _no_stream_media(state, mock, "/site/hidden/1")
    monkeypatch.setattr(sniffer, "available", lambda: True)
    seen: list[str] = []

    def fake_sniff(url, **_kwargs):
        seen.append(url)
        return {"urls": [f"{mock.url}/site/media/2.mp4"], "challenge": False, "error": ""}

    monkeypatch.setattr(sniffer, "sniff", fake_sniff)
    downloader = Downloader(state.db, state.settings, state.home / "media")
    result = downloader.download(media)

    assert seen == [media["page_url"]]
    assert result.path.read_bytes() == MP4_BYTES
    events = [row["message"] for row in state.db.query("SELECT message FROM events WHERE kind = 'download'")]
    assert any("browser sniff found" in message for message in events)


def test_an_empty_sniff_is_cached_per_host(state, mock, monkeypatch):
    for number in (1, 2):
        mock.route(
            "GET",
            f"/site/blocked/{number}",
            lambda req: (200, "<html><head><title>Blocked</title></head><body>nothing</body></html>", {"Content-Type": "text/html"}),
        )
    monkeypatch.setattr(sniffer, "available", lambda: True)
    calls: list[str] = []

    def fake_sniff(url, **_kwargs):
        calls.append(url)
        return {"urls": [], "challenge": True, "error": ""}

    monkeypatch.setattr(sniffer, "sniff", fake_sniff)
    downloader = Downloader(state.db, state.settings, state.home / "media")

    for number in (1, 2):
        media = _no_stream_media(state, mock, f"/site/blocked/{number}")
        with pytest.raises(Exception):
            downloader.download(media)

    assert len(calls) == 1, "the second row on the same host must not start another browser"
