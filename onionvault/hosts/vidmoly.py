"""Vidmoly (HD4) and UpVid (HD3): XFileSharing clones with their own embed URLs."""

from __future__ import annotations

from .xfilesharing import XFileSharingClient


class VidmolyClient(XFileSharingClient):
    host = "vidmoly"
    label = "Vidmoly"
    slot = 3
    embed_template = "{domain}/embed-{code}.html"
    domain_setting = "vidmoly_domain"


class UpVidClient(XFileSharingClient):
    host = "upvid"
    label = "UpVid"
    slot = 4
    embed_template = "{domain}/e/{code}"
    domain_setting = "upvid_domain"
