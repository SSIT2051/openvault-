"""Quality ranking: the downloader must ask for the best rendition it can see."""

from __future__ import annotations

from onionvault import page
from onionvault.download import Downloader


def test_height_is_read_from_the_url():
    assert page.stream_height("https://kw.phncdn.com/x/180P_225K_51217565.webm") == 180
    assert page.stream_height("https://cdn/x/mp4_hd.mp4?secure=1") == 720
    assert page.stream_height("https://cdn/x/mp4_sd.mp4") == 480
    assert page.stream_height("https://cdn/x/clip_1080p.mp4") == 1080
    assert page.stream_height("https://cdn/x/plain.mp4") == 0


def test_master_playlist_beats_a_fixed_rendition():
    urls = [
        "https://cdn/x/mp4_sd.mp4?secure=1",
        "https://cdn/x/720P_1M.webm",
        "https://dRRh.premilkyway.com/hls2/01/15359/x_,l,n,h,.urlset/master.m3u8?t=1",
    ]
    assert page.rank_streams(urls)[0].endswith("master.m3u8?t=1")


def test_higher_rendition_wins_between_files():
    urls = [
        "https://kw.phncdn.com/x/180P_225K_1.webm",
        "https://kw.phncdn.com/x/720P_1M_1.mp4",
        "https://kw.phncdn.com/x/480P_500K_1.mp4",
    ]
    ranked = page.rank_streams(urls)
    assert "720P_1M" in ranked[0]
    assert "180P" in ranked[-1]


def test_low_fixed_rendition_hands_over_to_ytdlp(state):
    downloader = Downloader(state.db, state.settings, state.home)
    media = {"id": 1, "page_url": "https://kw.phncdn.com/videos/x", "site_id": None}
    assert downloader._prefer_ytdlp(media, ["https://kw.phncdn.com/x/180P_225K_1.webm"]) is True
    assert downloader._prefer_ytdlp(media, ["https://kw.phncdn.com/x/1080P_4M_1.mp4"]) is False


def test_detail_pages_are_not_downloaded_as_media():
    from onionvault.sites import _drop_page_candidates

    page = "https://91porna.com/comic/index/detail?video_key=410327"
    streams = [
        "https://91porna.com/comic/index/embed?id=410327",
        "https://yd-jhph-hls.bustvg.cn/videos5/abc/abc.mp4",
    ]
    assert _drop_page_candidates(page, streams) == [
        "https://yd-jhph-hls.bustvg.cn/videos5/abc/abc.mp4"
    ]
    only_page = ["https://91porna.com/comic/index/embed?id=410327"]
    assert _drop_page_candidates(page, only_page) == only_page


def test_a_related_video_is_rejected_by_its_duration(state):
    from onionvault.download import DownloadResult

    downloader = Downloader(state.db, state.settings, state.home)
    clip = state.home / "wrong.mp4"
    clip.write_bytes(b"x" * 1024)
    wrong = DownloadResult(path=clip, size=1024, duration=120.0)
    from onionvault.download import DownloadError

    with __import__("pytest").raises(DownloadError):
        downloader._check_duration(wrong, 1800.0)
    assert not clip.exists(), "the rejected file must not stay on disk"


def test_a_web_page_answered_instead_of_a_video(state, tmp_path):
    from onionvault.download import _looks_like_a_page

    page = tmp_path / "clip.mp4"
    page.write_text("<!DOCTYPE html><html><body>gone</body></html>")
    assert _looks_like_a_page(page) is True
    real = tmp_path / "real.mp4"
    real.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    assert _looks_like_a_page(real) is False


def test_a_blob_filename_never_overwrites_the_crawled_title():
    from onionvault.pipeline import _best_title

    blob = "a" * 256
    assert _best_title(blob, "你的小辣椒震撼直播 - 91短视频") == "你的小辣椒震撼直播 - 91短视频"
    assert _best_title("Real Video Title", "crawled") == "Real Video Title"
    assert _best_title("", "crawled") == "crawled"


def test_a_non_video_download_is_refused_before_the_hosters(tmp_path):
    import shutil

    import pytest

    from onionvault.download import probe_video

    if shutil.which("ffprobe") is None:
        pytest.skip("ffprobe not installed")
    page = tmp_path / "error-page.mp4"
    page.write_text("<html><body>404 not found</body></html>")
    verdict = probe_video(page)
    assert verdict["ok"] is False
