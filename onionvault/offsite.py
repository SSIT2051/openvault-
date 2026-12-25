"""Off-site transfer hosts.

Cosplaytele and similar themes do not embed a player: the post links out to a
file host (often through a shortener) and the visitor downloads the archive or
video from there. Those links cannot become a stream URL, but knowing about
them turns a silent "0 streams" into a precise, actionable media state, and
GoFile in particular can still be resolved when the account allows it.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote

PATTERNS: dict[str, re.Pattern[str]] = {
    "gofile": re.compile(r"gofile\.io/(?:d|download)/([A-Za-z0-9-]{4,})"),
    "pixeldrain": re.compile(r"pixeldrain\.com/[lu]/([A-Za-z0-9]{6,})"),
    "mega": re.compile(r"mega\.nz/(?:file|folder)/([A-Za-z0-9_-]{6,})"),
    "mediafire": re.compile(r"mediafire\.com/(?:file|file_premium)/([A-Za-z0-9]{6,})"),
    "ouo": re.compile(r"ouo\.io/(?:st|\w{2})/(?:\?s=)?([^\s\"'&]+)"),
}

SHORTENERS = ("ouo.io", "ouo.press", "shrinkme", "shrinkearn", "adf.ly", "linkvertise")


def classify(url: str) -> str:
    for kind, pattern in PATTERNS.items():
        if pattern.search(url or ""):
            return kind
    return ""


def find(text: str, base: str = "") -> list[dict[str, str]]:
    """Off-site file-host links on a page, deduplicated and in page order."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in re.findall(r"""https?://[^\s"'<>\\]+""", text or ""):
        url = match.replace("\\/", "/").replace("&amp;", "&")
        kind = classify(url)
        if not kind:
            continue
        if kind == "ouo":
            # the shortener carries the real target in ?s=
            target = re.search(r"[?&]s=([^&\s]+)", url)
            if target:
                inner = unquote(target.group(1))
                inner_kind = classify(inner)
                if inner_kind and inner not in seen:
                    seen.add(inner)
                    out.append({"kind": inner_kind, "url": inner, "via": url})
                continue
        if url in seen:
            continue
        seen.add(url)
        out.append({"kind": kind, "url": url})
    return out


def gofile(content_id: str, http) -> dict[str, Any]:
    """Resolve a GoFile folder through the public API (guest accounts included)."""
    try:
        account = http.post("https://api.gofile.io/accounts", timeout=30).json()
    except Exception as exc:
        return {"urls": [], "error": f"gofile account: {exc}"[:200]}
    token = ((account or {}).get("data") or {}).get("token") or ""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = http.get(
            f"https://api.gofile.io/contents/{content_id}",
            params={"wt": "4fd6sg89d7s6", "cache": "true"},
            headers=headers,
            timeout=40,
        )
        payload = resp.json()
    except Exception as exc:
        return {"urls": [], "error": f"gofile contents: {exc}"[:200]}
    status = str(payload.get("status") or "")
    if status != "ok":
        hint = "premium account required by GoFile" if "notPremium" in status else status
        return {"urls": [], "error": f"gofile {content_id}: {hint}"[:200]}
    children = ((payload.get("data") or {}).get("children") or {})
    urls = [
        str(child.get("link"))
        for child in children.values()
        if isinstance(child, dict) and str(child.get("link") or "").startswith("http")
    ]
    return {"urls": urls, "error": "" if urls else "gofile: no downloadable children"}
