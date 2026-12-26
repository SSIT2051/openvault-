"""Find ffmpeg, ffprobe and yt-dlp even when the image's PATH is bare.

A fresh sandbox ships no ffmpeg, so every download "succeeded" as a zero byte
file and every upload failed. The binaries now live beside the state under
``OV_HOME/bin`` (and in the project's own ``.runtime/bin``), which is where
this module looks before giving up.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

TOOLS = ("ffmpeg", "ffprobe", "yt-dlp")


def home() -> Path:
    root = Path(__file__).resolve().parent.parent
    return Path(os.environ.get("OV_HOME") or (root / ".runtime" / "ov"))


def search_dirs() -> list[str]:
    root = Path(__file__).resolve().parent.parent
    candidates = [
        home() / "bin",
        root / ".runtime" / "bin",
        root / ".venv" / "bin",
        Path.home() / ".local" / "bin",
    ]
    return [str(path) for path in candidates if path.is_dir()]


def prepare() -> None:
    """Put the tool directories on PATH; call once at start-up."""
    parts = os.environ.get("PATH", "").split(os.pathsep)
    extra = [path for path in search_dirs() if path not in parts]
    if extra:
        os.environ["PATH"] = os.pathsep.join(extra + [part for part in parts if part])


def which(name: str) -> str:
    prepare()
    return shutil.which(name) or ""


def missing() -> list[str]:
    return [name for name in TOOLS if not which(name)]
