"""Third upload slot: a keyed XFileSharing clone, or GoFile until a key exists.

Vidmoly and UpVid both disappeared (TLS refusal, dead CDN), so the slot is no
longer bound to one brand. Paste credentials for any clone (VidHide, LuluStream,
StreamWish, ...) and the slot uses it; with no key it falls back to GoFile's
anonymous upload so three copies still exist before a local file is deleted.
"""

from __future__ import annotations

from typing import Any

from .base import HostClient, UploadResult, with_scheme
from .buzzheavier import BuzzheavierClient
from .gofile import GofileClient
from .xfilesharing import XFileSharingClient


class ThirdHostClient(XFileSharingClient):
    host = "hoster3"
    label = "Third host"
    slot = 4
    domain_setting = "hoster3_domain"

    def delegate(self) -> HostClient | None:
        """A keyless host covers the slot until ``hoster3_key`` is set.

        ``hoster3_provider`` picks it: ``buzzheavier`` (readable again after the
        host's challenge, so the mirror can be verified) or ``gofile``.
        """
        if self.settings.str("hoster3_key"):
            return None
        provider = self.settings.str("hoster3_provider").strip().lower()
        if provider == "buzzheavier":
            return BuzzheavierClient(self.settings)
        if provider == "gofile" or self.settings.bool("hoster3_gofile"):
            return GofileClient(self.settings)
        return None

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

    def max_upload_bytes(self) -> int:
        fallback = self.delegate()
        if fallback is not None:
            return fallback.max_upload_bytes()
        return super().max_upload_bytes()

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
