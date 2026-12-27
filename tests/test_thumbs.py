from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from onionvault import thumbs, tools


def _tool(name: str) -> str:
    for directory in tools.search_dirs():
        candidate = Path(directory) / name
        if candidate.exists():
            return str(candidate)
    return ""


@pytest.fixture()
def with_ffmpeg(monkeypatch):
    """The suite hides the media tools; these tests need a real one."""
    monkeypatch.setattr(tools, "which", lambda name: _tool(name))
    if not _tool("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    return _tool("ffmpeg")


def _clip(ffmpeg: str, path: Path, source: str) -> Path:
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", source, "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    return path


def test_a_black_frame_is_not_a_poster(with_ffmpeg, tmp_path):
    dark = _clip(with_ffmpeg, tmp_path / "black.mp4", "color=c=black:s=320x180:d=3")
    assert thumbs.usable(dark) is False
    assert thumbs.generate(tmp_path / "ov", 1, dark) is False
    assert not thumbs.poster_path(tmp_path / "ov", 1).exists()


def test_a_flat_picture_is_rejected(with_ffmpeg, tmp_path):
    image = tmp_path / "flat.jpg"
    subprocess.run(
        [with_ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=320x180",
         "-frames:v", "1", str(image)],
        check=True,
    )
    assert thumbs.usable(image) is False


def test_a_real_frame_becomes_the_poster(with_ffmpeg, tmp_path):
    clip = _clip(with_ffmpeg, tmp_path / "clip.mp4", "testsrc=size=320x180:rate=15:duration=3")
    assert thumbs.generate(tmp_path / "ov", 2, clip, duration=3) is True
    poster = thumbs.poster_path(tmp_path / "ov", 2)
    assert poster.exists() and poster.stat().st_size > 2048
    assert thumbs.usable(poster) is True
    # the second call reuses the file instead of paying for ffmpeg again
    assert thumbs.generate(tmp_path / "ov", 2, clip, duration=3) is True
