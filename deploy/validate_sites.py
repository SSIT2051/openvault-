"""Check the crawler and downloader against every site that matters to us.

Runs the same code the workers run -- ``Adapter.resolve`` to find the best
stream, then ``Downloader`` for one item per site -- and prints one line per
site with the height, container and byte size actually written to disk. Point
``--only`` at a list of site keys to narrow it down, or ``--resolve-only`` to
skip the transfers.

    python -m deploy.validate_sites
    python -m deploy.validate_sites --only jav.guru,cosplaytele --resolve-only
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from onionvault import sites as sites_mod  # noqa: E402
from onionvault.api import AppState  # noqa: E402
from onionvault.download import Downloader  # noqa: E402


def pending_items(state: AppState, site_url: str, limit: int) -> list[dict]:
    return state.db.query(
        "SELECT id, page_url, title FROM media WHERE site_id = "
        "(SELECT id FROM sites WHERE url = ?) AND status = 'pending' "
        "ORDER BY id DESC LIMIT ?",
        (site_url, limit),
    )


def probe(state: AppState, site: dict, item: dict) -> dict:
    adapter = sites_mod.get(site.get("adapter") or sites_mod.pick(item["page_url"]))
    adapter = adapter or sites_mod.get(sites_mod.pick(item["page_url"]))
    downloader = Downloader(state.db, state.settings, tempfile.gettempdir())
    started = time.time()
    try:
        found = downloader.resolve(state.db.media(item["id"]))
    except Exception as exc:  # a site can serve a page the adapter cannot read
        return {"id": item["id"], "status": f"resolve failed: {type(exc).__name__}: {exc}"}
    if not found.get("stream_url") and found.get("offsite"):
        return {
            "id": item["id"],
            "status": "external",
            "offsite": found["offsite"],
            "reason": "page links out to " + ", ".join(o["kind"] for o in found["offsite"]),
        }
    return {
        "id": item["id"],
        "status": "resolved" if found.get("stream_url") else "no stream",
        "adapter": getattr(adapter, "key", "?"),
        "seconds": round(time.time() - started, 1),
        "title": (found.get("title") or item.get("title") or "")[:60],
        "duration": int(float(found.get("duration") or 0)),
        "candidates": found.get("candidates") or [],
        "referer": found.get("referer") or "",
        "headers": found.get("headers") or {},
        "offsite": found.get("offsite") or [],
    }


def transfer(state: AppState, site: dict, item: dict, out: Path) -> dict:
    downloader = Downloader(state.db, state.settings, out)
    media = state.db.media(item["id"])
    started = time.time()
    try:
        result = downloader.download(media)
    except Exception as exc:
        return {"id": item["id"], "status": f"download failed: {type(exc).__name__}: {exc}"}
    return {
        "id": item["id"],
        "status": "downloaded",
        "seconds": round(time.time() - started, 1),
        "bytes": result.size,
        "path": str(result.path),
        "height": result.height,
        "width": result.width,
        "duration": round(result.duration or 0, 1),
        "method": result.method,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", default="", help="comma separated site fragments")
    parser.add_argument("--limit", type=int, default=2, help="items to resolve per site")
    parser.add_argument("--resolve-only", action="store_true")
    parser.add_argument("--keep", action="store_true", help="keep downloaded files")
    parser.add_argument("--json", action="store_true", help="print raw results")
    args = parser.parse_args()

    state = AppState()
    wanted = [part.strip() for part in args.only.split(",") if part.strip()]

    sites = state.db.query("SELECT * FROM sites ORDER BY id")
    sites = [s for s in sites if not wanted or any(w in s["url"] for w in wanted)]
    workdir = Path(tempfile.mkdtemp(prefix="ov-validate-"))
    report = []
    failures = 0
    try:
        for site in sites:
            items = pending_items(state, site["url"], args.limit)
            print(f"\n=== {site['url']}  ({len(items)} pending item(s) sampled)", flush=True)
            if not items:
                report.append({"site": site["url"], "status": "no pending media"})
                continue
            for item in items:
                entry = {"site": site["url"], **probe(state, site, item)}
                print(f"  #{entry['id']} {entry['status']}"
                      f" adapter={entry.get('adapter', '?')}"
                      f" dur={entry.get('duration', '?')}s"
                      f" in {entry.get('seconds', '?')}s")
                for candidate in (entry.get("candidates") or [])[:3]:
                    print(f"      stream {candidate[:96]}")
                if entry.get("offsite"):
                    print(f"      offsite {[o['kind'] for o in entry['offsite']]}")
                if not args.resolve_only and entry["status"] == "resolved":
                    moved = transfer(state, site, item, workdir)
                    entry["download"] = moved
                    print(f"      download {moved['status']}"
                          f" {moved.get('height') or '?'}p"
                          f" {moved.get('bytes', 0) / 1e6:.1f} MB"
                          f" method={moved.get('method', '?')}"
                          f" in {moved.get('seconds', '?')}s")
                if entry["status"] not in {"resolved", "external"} or (
                    entry.get("download", {}).get("status") == "downloaded"
                ) is False and entry["status"] == "resolved" and not args.resolve_only:
                    failures += 1
                report.append(entry)
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)
        else:
            print(f"\nfiles kept in {workdir}")

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    print(f"\n{len(report)} checks, {failures} without a playable best stream")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
