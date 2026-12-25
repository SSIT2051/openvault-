"""Third upload slot: a keyed XFileSharing clone, or GoFile until a key exists.

Vidmoly and UpVid both disappeared (TLS refusal, dead CDN), so the slot is no
longer bound to one brand. Paste credentials for any clone (VidHide, LuluStream,
StreamWish, ...) and the slot uses it; with no key it falls back to GoFile's
anonymous upload so three copies still exist before a local file is deleted.
"""

from __future__ import annotations

from typing import Any

from .base import HostClient, UploadResult, with_scheme
from .gofile import GofileClient
from .xfilesharing import XFileSharingClient


class ThirdHostClient(XFileSharingClient):
    host = "hoster3"
    label = "Third host"
    slot = 4
    domain_setting = "hoster3_domain"

    def delegate(self) -> HostClient | None:
        """GoFile covers the slot while ``hoster3_gofile`` is on and no key is set."""
        if self.settings.str("hoster3_key") or not self.settings.bool("hoster3_gofile"):
            return None
        return GofileClient(self.settings)

    def configured(self) -> bool:
        return bool(self.delegate()) or super().configured()

    def probe(self) -> dict[str, Any]:
        fallback = self.delegate()
        if fallback is not None:
            return fallback.probe()
        return super().probe()

    def name(self) -> str:
        if self.delegate():
            return "GoFile"
        return self.settings.str("hoster3_name") or self.label

    def domain(self) -> str:
        if self.delegate():
            return "gofile.io"
        return super().domain()

    def embed_template_for(self, domain: str, code: str) -> str:
        template = self.settings.str("hoster3_embed") or "{domain}/e/{code}"
        return template.format(domain=domain, code=code)

    def upload(self, path, *, title: str = "", progress=None) -> UploadResult:
        fallback = self.delegate()
        if fallback is not None:
            return fallback.upload(path, title=title, progress=progress)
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
