"""Error text a person can read, and a signature that groups repeats.

Hoster faults arrive with a signed URL attached, so the event feed filled with
two-hundred-character links carrying live tokens, and one bad source site wrote
the same line five hundred times. The stored text keeps the first line and the
shape of the address; the signature drops everything that changes between two
runs of the same fault, so a repeated error can be counted instead of repeated.
"""

from __future__ import annotations

import re

# Scheme, host and path stay; a query string is a token, a timestamp and a client
# address in ninety-nine cases out of a hundred, and none of them help a reader.
_URL = re.compile(r"(https?://[^\s?#'\"<>]+)(\?[^\s#'\"<>]*)?")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_DIGITS = re.compile(r"\d+")
_SPACE = re.compile(r"\s+")

LIMIT = 400


def scrub(text: str | None, limit: int = LIMIT) -> str:
    """Short, token-free, single-line error text."""
    if not text:
        return ""
    out = str(text).replace("\r", " ").replace("\n", "; ")
    out = _URL.sub(lambda m: m.group(1) + ("?…" if m.group(2) else ""), out)
    out = _SPACE.sub(" ", out).strip(" ;")
    if limit and len(out) > limit:
        out = out[: limit - 1].rstrip() + "…"
    return out


def signature(text: str | None) -> str:
    """The part of an error that is the same the next time it happens."""
    out = scrub(text, limit=0).lower()
    out = _UUID.sub("#", out)
    out = _HEX.sub("#", out)
    out = _DIGITS.sub("#", out)
    return _SPACE.sub(" ", out).strip()[:120]


def first_line(text: str | None) -> str:
    """The clause before the first separator: enough to name the fault."""
    out = scrub(text, limit=0)
    for mark in ("; ", ": ", " - "):
        head = out.split(mark, 1)[0].strip()
        if 3 <= len(head) <= 120:
            return head
    return out[:120]
