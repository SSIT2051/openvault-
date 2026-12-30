"""Byse: the third hoster, with a real REST API instead of a scraped upload form.

``api.byse.sx/v2`` takes a bearer key, sizes the upload itself and answers with
JSON, so there is no HTML to parse. Two ways in:

* ``POST /uploads`` hands back a part size and a ``part_url`` with ``{n}`` in it.
  The parts go straight to the host's own upload node.
* ``POST /remote-uploads`` makes Byse fetch the file itself from a link.

The second path matters: from a sandbox whose address the upload node refuses
(connection reset on every part ``PUT``), the file still arrives because Byse
does the pulling. Both paths end with a file code, which is what the catalogue
serves: ``watch_url`` for a tab and ``embed_url`` for the player frame.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import requests

from .base import HostClient, HostError, UploadResult

# Byse asks for a part to be sent again when it gets no answer, so the pauses
# grow: a busy node usually takes the second try.
PART_RETRY_PAUSES = (0, 1, 3, 6)
# Each upload asks the account twice a round, so the wait stays off the 600 rpm.
STATE_POLL_SECONDS = 10

API = "https://api.byse.sx/v2"


class ByseClient(HostClient):
    host = "byse"
    label = "Byse"
    slot = 3
    key_setting = "byse_key"
    folder_setting = "byse_folder"
    role_note = "third hoster"

    def api(self) -> str:
        return self.settings.str("byse_api") or API

    def key(self) -> str:
        return self.settings.str(self.key_setting) or self.settings.str("byse_key")

    def folder(self) -> int:
        try:
            return int(self.settings.str(self.folder_setting) or 0)
        except ValueError:
            return 0

    def configured(self) -> bool:
        return bool(self.key())

    def domain(self) -> str:
        # The player domain is picked per file, so the configured one is only a
        # hint for the certificate check; byse.sx always answers.
        return self.settings.str("byse_domain") or "byse.sx"

    def max_upload_bytes(self) -> int:
        configured = self.settings.int("byse_max_mb")
        if configured:
            return configured * 1024 * 1024
        limits = self.account(quiet=True).get("limits") or {}
        return int(limits.get("file_bytes") or 0)

    # ------------------------------------------------------------- transport

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.key()}",
            "Accept": "application/json",
            "User-Agent": self.settings.str("user_agent") or "onionvault/1.0",
        }

    def _call(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        timeout: int | None = None,
        absolute: bool = False,
    ) -> dict[str, Any]:
        url = path if absolute else f"{self.api().rstrip('/')}{path}"
        try:
            resp = self.http.request(
                method,
                url,
                json=json_body,
                headers=self._headers(),
                timeout=timeout or max(self.timeout, 60),
            )
        except (requests.RequestException, OSError) as exc:
            raise HostError(self.host, f"{method} {path}: {exc}"[:200]) from exc
        if resp.status_code >= 400:
            rate_limited = resp.status_code == 429
            raise HostError(
                self.host,
                f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:180]}",
                status=resp.status_code,
                rate_limited=rate_limited,
            )
        if not resp.content:
            return {}
        try:
            return resp.json() or {}
        except ValueError:
            return {}

    def account(self, *, quiet: bool = False) -> dict[str, Any]:
        if not self.configured():
            return {}
        try:
            return (self._call("GET", "/account").get("data") or {})
        except HostError:
            if quiet:
                return {}
            raise

    def probe(self) -> dict[str, Any]:
        if not self.configured():
            return {"configured": False, "ok": False, "detail": "no API key"}
        try:
            data = self.account()
        except HostError as exc:
            return {"configured": True, "ok": False, "detail": str(exc)[:160]}
        storage = data.get("storage") or {}
        return {
            "configured": True,
            "ok": True,
            "detail": f"{data.get('files', 0)} files, "
            f"{int(storage.get('used_bytes') or 0) // (1 << 20)} MiB used",
        }

    # ---------------------------------------------------------------- upload

    def upload(
        self,
        path: str | Path,
        *,
        title: str = "",
        progress: Callable[[int, int], None] | None = None,
        remote_source: str | Sequence[str] = "",
        timeout: int | None = None,
    ) -> UploadResult:
        """Send the file by parts, or let Byse pull it from ``remote_source``.

        ``remote_source`` is a link or a list of links to try in order: hoster
        download links are frequently bound to the caller's address, so the
        page the video came from is worth a second attempt.

        ``timeout`` bounds the remote-upload wait: Byse fetches in the
        background, so a big file returns a code long before it is ready.
        """
        if not self.configured():
            raise HostError(self.host, "no API key")
        path = Path(path)
        problems: list[str] = []
        # A purged row reaches this client with an empty path: only a real file
        # may be sent by parts, everything else goes through remote_source.
        local = path.is_file()
        existing = self.existing(
            title=title, size=path.stat().st_size if local else 0, name=path.name if local else ""
        )
        if existing:
            return existing
        if local:
            # An upload node resets the connection mid-part now and then, and the
            # next attempt is handed a different node, so a fresh try is the fix.
            tries = max(1, self.settings.int("byse_upload_retries") + 1)
            for attempt in range(tries):
                try:
                    return self._multipart(path, title=title, progress=progress)
                except HostError as exc:
                    problems.append(str(exc)[:160])
                    if exc.status == 429 or exc.rate_limited:
                        raise
                    if attempt + 1 < tries and _retryable(str(exc)):
                        time.sleep(2 * (attempt + 1))
                        continue
                    break
        sources = [remote_source] if isinstance(remote_source, str) else list(remote_source or [])
        deadline = time.monotonic() + (timeout or self.settings.int("byse_wait_seconds") or 900)
        for source in [link for link in sources if link]:
            try:
                return self._remote(source, title=title, deadline=deadline, progress=progress)
            except HostError as exc:
                problems.append(f"{str(exc)[:120]} ({source[:50]})")
        raise HostError(self.host, "; ".join(problems) or "nothing to upload")

    def existing(self, *, title: str, size: int, name: str = "") -> UploadResult | None:
        """The code this file already has on the account, if any.

        A retry used to make a second copy of the same video, so a title that
        the account already holds at the same byte size is this file. The file
        name is asked too: it is what the upload sends, and a title can be
        empty or cut short.
        """
        # A size of zero means the file is already gone, and a title alone is
        # too weak a match: only the same bytes under the same name count.
        if size <= 0:
            return None
        for needle in (title, name):
            needle = (needle or "").strip()
            if len(needle) < 2 or needle.startswith("http"):
                continue
            try:
                answer = self._call("GET", f"/files?limit=100&search={requests.utils.quote(needle[:80])}")
            except HostError:
                continue
            for row in answer.get("data") or []:
                if int(row.get("size_bytes") or 0) != int(size):
                    continue
                code = str(row.get("code") or "")
                if not code or str(row.get("status") or "") in ("failed", "deleted"):
                    continue
                return self._result(code, row, title=title)
        return None

    def _multipart(
        self,
        path: Path,
        *,
        title: str,
        progress: Callable[[int, int], None] | None,
    ) -> UploadResult:
        size = path.stat().st_size
        started = self._call(
            "POST",
            "/uploads",
            json_body={
                "file_name": os.path.basename(path),
                "size_bytes": size,
                "title": title[:200] or os.path.basename(path),
                "folder_id": self.folder(),
            },
        ).get("data") or {}
        upload_id = str(started.get("id") or "")
        part_url = str(started.get("part_url") or "")
        part_size = int(started.get("part_size") or 0)
        parts = int(started.get("parts") or 0)
        if not (upload_id and part_url and part_size and parts):
            raise HostError(self.host, "upload start answered without part details")

        sent = 0
        with open(path, "rb") as handle:
            for number in range(parts):
                chunk = handle.read(part_size)
                if not chunk:
                    break
                self._send_part(part_url.replace("{n}", str(number)), chunk, number)
                sent += len(chunk)
                if progress:
                    progress(sent, size)

        code = self._await_parts(started, size, os.path.basename(path))
        data = self._file(code)
        return self._result(code, data, title=title)

    def _send_part(self, target: str, chunk: bytes, number: int) -> None:
        """Send one part, and try again when the node gives no answer.

        The part goes with POST: the node used to answer a PUT, then started
        dropping the connection part-way through the body, which reads as a
        network fault and cost every upload. Byse's own example program uses
        `curl --data-binary`, which is a POST too.
        """
        last: str = "no answer"
        for pause in PART_RETRY_PAUSES:
            if pause:
                time.sleep(pause)
            try:
                resp = requests.post(
                    target,
                    data=chunk,
                    timeout=max(self.timeout, 300),
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(len(chunk)),
                    },
                )
            except (requests.RequestException, OSError) as exc:
                last = str(exc)[:180]
                continue
            if resp.status_code < 400:
                return
            last = f"HTTP {resp.status_code} {resp.text[:120]}"
            if resp.status_code not in (429,) and resp.status_code < 500:
                raise HostError(self.host, f"part {number}: {last}", status=resp.status_code)
        raise HostError(self.host, f"part {number}: {last}"[:180])

    def _await_parts(self, started: dict[str, Any], size: int, name: str) -> str:
        """Wait for the code, which comes only once every part is assembled.

        The account listing is what says the file is there: the state answer can
        keep saying "receiving" long after the video is on the account, so a
        big upload used to be reported as failed minutes after it had landed.
        """
        state_url = str(started.get("state_url") or "")
        deadline = time.monotonic() + max(self.settings.int("byse_wait_seconds"), 1200)
        while time.monotonic() < deadline:
            found = self._find_uploaded(name, size)
            if found:
                return found
            if state_url:
                try:
                    state = self._call("GET", state_url, absolute=True, timeout=60)
                except HostError:
                    state = {}
                if str(state.get("state") or "") == "failed":
                    raise HostError(self.host, f"upload state: {state.get('error') or 'failed'}")
                code = str(state.get("code") or state.get("file_code") or "")
                if code:
                    return code
            time.sleep(STATE_POLL_SECONDS)
        raise HostError(self.host, "upload finished without a file code")

    def _find_uploaded(self, name: str, size: int) -> str:
        """The code of a file that landed after the state answer went quiet."""
        if not name or size <= 0:
            return ""
        try:
            answer = self._call("GET", f"/files?limit=100&search={requests.utils.quote(name[:80])}")
        except HostError:
            return ""
        for row in answer.get("data") or []:
            if int(row.get("size_bytes") or 0) != size:
                continue
            code = str(row.get("code") or "")
            if code and str(row.get("status") or "") not in ("failed", "deleted"):
                return code
        return ""

    def _remote(
        self,
        url: str,
        *,
        title: str,
        deadline: float,
        progress: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        answer = self._call(
            "POST",
            "/remote-uploads",
            json_body={
                "links": [{"url": url, "title": title[:200]}],
                "folder_id": self.folder(),
            },
        ).get("data") or []
        first = answer[0] if answer else {}
        code = str(first.get("code") or "")
        if not code:
            raise HostError(self.host, f"remote upload refused: {str(first.get('error') or '')[:120]}")
        while time.monotonic() < deadline:
            state = (self._call("GET", f"/remote-uploads/{code}").get("data") or {})
            status = str(state.get("state") or "")
            if progress:
                progress(int(state.get("done_bytes") or 0), int(state.get("size_bytes") or 0))
            if status == "done":
                return self._result(code, self._file(code), title=title)
            if status == "failed":
                raise HostError(
                    self.host,
                    f"remote upload failed: {state.get('reason') or ''} {state.get('message') or ''}"[:180],
                )
            time.sleep(max(3, self.settings.int("byse_poll_seconds") or 5))
        raise HostError(self.host, "remote upload did not finish in time")

    def _file(self, code: str) -> dict[str, Any]:
        return (self._call("GET", f"/files/{code}").get("data") or {})

    def _result(self, code: str, data: dict[str, Any], *, title: str = "") -> UploadResult:
        watch = str(data.get("watch_url") or "")
        embed = str(data.get("embed_url") or "")
        images = data.get("images") or {}
        return UploadResult(
            host=self.host,
            remote_id=code,
            url=watch or embed,
            embed=embed,
            page=watch,
            thumb=str(images.get("poster") or ""),
            extra={
                "title": str(data.get("title") or title),
                "status": str(data.get("status") or ""),
                "length": data.get("length_seconds"),
                "size": data.get("size_bytes"),
                "filename": data.get("file_name"),
            },
        )

    # ------------------------------------------------------------- interface

    def verify(self, result: UploadResult, *, timeout: int = 30) -> bool | None:
        if not result.remote_id:
            return False
        try:
            data = self._file(result.remote_id)
        except HostError as exc:
            if exc.status in (404, 410):
                return False
            return None
        if not data:
            return False
        status = str(data.get("status") or "")
        if status == "ready":
            return True
        if status in ("failed", "deleted"):
            return False
        return None

    def copy_alive(self, remote_id: str) -> bool | None:
        if not remote_id or not self.configured():
            return None
        try:
            data = self._file(remote_id)
        except HostError as exc:
            return False if "not_found" in str(exc) or "404" in str(exc) else None
        if not data:
            return False
        # Only "ready" plays, and a transcode can take a quarter of an hour. The
        # callers of this answer drop a mirror and fetch the file again when it
        # says False, which for a file that is merely still processing threw
        # away good copies and paid for a second download. A status that means
        # "here, not finished" is a "cannot tell", never a "gone".
        status = str(data.get("status") or "")
        if status == "ready":
            return True
        if status in ("failed", "deleted", "banned", "removed"):
            return False
        return None

    def stream_url(self, remote_id: str, *, viewer_ip: str = "127.0.0.1") -> str:
        """A signed playback link. Short-lived, so it never enters the catalogue."""
        if not remote_id:
            return ""
        data = self._call(
            "POST", f"/files/{remote_id}/stream", json_body={"viewer_ip": viewer_ip}
        ).get("data") or {}
        return str(data.get("url") or "")

    def source_url(
        self,
        media: dict[str, Any],
        host_row: dict[str, Any],
        db=None,
    ) -> str | None:
        """Byse hands out expiring links, so it cannot seed a fresh copy."""
        return None

    def clone(self, code: str, *, folder_id: int | None = None, title: str = "") -> UploadResult:
        """A second code for a file Byse already holds: the backup copy."""
        body: dict[str, Any] = {"codes": [code]}
        if folder_id is not None:
            body["folder_id"] = folder_id
        if title:
            body["title"] = title[:200]
        answer = self._call("POST", "/files/clone", json_body=body).get("data") or []
        first = answer[0] if answer else {}
        new_code = str(first.get("code") or "")
        if not new_code:
            raise HostError(self.host, f"clone refused: {str(first.get('error') or '')[:140]}")
        return self._result(new_code, self._file(new_code), title=title)


def _retryable(message: str) -> bool:
    lowered = message.lower()
    return any(token in lowered for token in ("reset", "connection aborted", "timed out", "broken pipe"))


class ByseBackupClient(ByseClient):
    """The 4th slot: a second Byse copy in its own folder.

    It exists so a takedown of one code leaves the video playable. The copy is
    cloned from the primary Byse file when that code is known, so the bytes
    travel once; otherwise it uploads the file itself.
    """

    host = "byse_backup"
    label = "Byse backup"
    slot = 5
    key_setting = "byse_backup_key"
    folder_setting = "byse_backup_folder"
    role_note = "backup hoster"

    def __init__(self, *args, primary=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.primary = primary

    def upload(
        self,
        path: str | Path,
        *,
        title: str = "",
        progress: Callable[[int, int], None] | None = None,
        remote_source: str | Sequence[str] = "",
        timeout: int | None = None,
    ) -> UploadResult:
        code = self._primary_code()
        if code:
            try:
                return self.clone(code, folder_id=self.folder() or None, title=title)
            except HostError:
                pass
        return super().upload(
            path, title=title, progress=progress, remote_source=remote_source, timeout=timeout
        )

    def set_media(self, media: dict[str, Any] | None, db=None) -> None:
        self._media = media or {}
        self._db = db

    def _primary_code(self) -> str:
        """The primary Byse code, once that upload has been recorded."""
        media = getattr(self, "_media", None) or {}
        db = getattr(self, "_db", None)
        if not media or db is None:
            return ""
        try:
            rows = db.hosts_for(int(media["id"])) or {}
        except Exception:
            return ""
        row = rows.get("byse") or {}
        return str(row.get("remote_id") or "") if row.get("status") == "uploaded" else ""
