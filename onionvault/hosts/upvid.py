"""UpVid (HD3 / backup): XFileSharing clone with its own embed URL."""

from __future__ import annotations

from .xfilesharing import XFileSharingClient


class UpVidClient(XFileSharingClient):
    host = "upvid"
    label = "UpVid"
    slot = 3
    embed_template = "{domain}/e/{code}"
    domain_setting = "upvid_domain"
