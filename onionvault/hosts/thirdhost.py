"""Third upload slot: any XFileSharing-compatible hoster, set in the dashboard.

Vidmoly and UpVid both disappeared (TLS refusal, dead CDN), so the slot is no
longer bound to one brand. Name, API base, domain, embed pattern and key come
from settings; paste credentials for any clone (VidHide, LuluStream, StreamWish,
...) and the slot starts working without a code change.
"""

from __future__ import annotations

from typing import Any

from .base import UploadResult, with_scheme
from .xfilesharing import XFileSharingClient


class ThirdHostClient(XFileSharingClient):
    host = "hoster3"
    label = "Third host"
    slot = 4
    domain_setting = "hoster3_domain"

    def name(self) -> str:
        return self.settings.str("hoster3_name") or self.label

    def embed_template_for(self, domain: str, code: str) -> str:
        template = self.settings.str("hoster3_embed") or "{domain}/e/{code}"
        return template.format(domain=domain, code=code)

    def upload(self, path, *, title: str = "", progress=None) -> UploadResult:
        result = super().upload(path, title=title, progress=progress)
        domain = with_scheme(self.settings.str(self.domain_setting))
        link = self.embed_template_for(domain, result.remote_id)
        return UploadResult(
            host=self.host,
            remote_id=result.remote_id,
            url=link,
            embed=link,
            page=link,
        )
