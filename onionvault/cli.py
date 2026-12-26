"""Operator CLI: ask the resolver what it can see on one page.

    python -m onionvault.cli resolve URL [URL ...]
    python -m onionvault.cli resolve URL --download

`resolve` prints the stream, the method that found it, the quality and any
reason the page refused (account needed, challenge, off-site host). With
`--download` it also fetches the bytes into a temp dir and deletes them, which
is what the pipeline does for real; that is the fastest way to answer "does
this site work" without queueing a row.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from . import api
from .download import Downloader, DownloadError, LoginRequired, OffsiteOnly
from .storage import human


def _media(url: str, db) -> dict:
    row = db.query("select * from media where page_url = ? order by id limit 1", (url,))
    if row:
        return row[0]
    return {"id": 0, "page_url": url, "url": url, "title": "", "site_id": None, "duration": 0}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="onionvault.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    res = sub.add_parser("resolve", help="show what the resolver finds on a page")
    res.add_argument("urls", nargs="+")
    res.add_argument("--download", action="store_true", help="also fetch and discard the bytes")
    res.add_argument("--max-mb", type=int, default=20, help="cap on the bytes a probe may fetch")
    res.add_argument("--json", action="store_true", help="print raw JSON")
    args = parser.parse_args(argv)

    state = api.AppState()
    tmp = Path(tempfile.mkdtemp(prefix="ov-resolve-"))
    # A scratch media dir: --download must never land in the live one, where a
    # half-written file would look like a copy the pipeline already owns.
    downloader = Downloader(state.db, state.settings, tmp)
    failures = 0
    for url in args.urls:
        media = _media(url, state.db)
        report: dict = {"url": url, "id": media.get("id")}
        try:
            found = downloader.resolve(media)
            report.update(
                {
                    "method": found.get("method") or found.get("source") or "page",
                    "stream": found.get("stream_url") or "",
                    "candidates": len(found.get("candidates") or []),
                    "title": (found.get("title") or "")[:80],
                    "duration": found.get("duration") or 0,
                    "login_required": bool(found.get("login_required")),
                    "challenge": bool(found.get("challenge")),
                }
            )
        except (DownloadError, LoginRequired, OffsiteOnly) as exc:
            report["error"] = str(exc)[:200]
        if args.download:
            # Print the page verdict first: a slow copy must not hide the fact
            # that the site already resolved.
            if not args.json:
                print(f"     probe: fetching up to {args.max_mb} MB", flush=True)
            try:
                result = downloader.download(media, max_bytes=args.max_mb * 1024 ** 2)
                report["downloaded"] = {"bytes": result.size, "method": result.method,
                                        "path": Path(result.path).name}
                Path(result.path).unlink(missing_ok=True)
            except (DownloadError, LoginRequired, OffsiteOnly) as exc:
                text = str(exc)[:200]
                # A stream that exists but is bigger than the sample cap still
                # proves the site resolves, which is what a probe is asking.
                if "larger than" in text or "max-filesize" in text:
                    report["resolved"] = "stream found, larger than the sample cap"
                else:
                    report["download_error"] = text
        ok = not report.get("error") and not report.get("download_error")
        failures += 0 if ok else 1
        if args.json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            head = f"{'OK  ' if ok else 'FAIL'} {url[:90]}"
            print(head)
            for key in ("method", "stream", "candidates", "duration", "login_required", "resolved",
                        "error", "download_error", "downloaded"):
                if report.get(key):
                    value = report[key]
                    if key == "downloaded":
                        value = f"{human(value['bytes'])} via {value['method']}"
                    print(f"     {key}: {value}")
        sys.stdout.flush()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
