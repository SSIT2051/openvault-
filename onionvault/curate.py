"""Take down the clips that do not belong in the library.

Two rules, both from the operator: a Pornhub clip shorter than five minutes is
a trailer rather than the scene, and a clip that is not pornography at all has
no place in an adult archive. The first is a comparison once the length is
known; the second needs a reader, so a cheap model is asked about titles in
batches and only a confident "not porn" is acted on.

A takedown removes the copy from every hoster, forgets the links so the
catalogue drops the row at its next sync, and purges the local file. The
verdict is kept in ``curation``, so a row is judged once and an operator can
see why it went.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
from datetime import UTC, datetime
from typing import Any

import requests

from . import errors, hosts, tools
from .config import Settings
from .db import Db

MIN_PORNHUB_SECONDS = 300
CONFIDENT = 0.9
BATCH = 40

SYSTEM = (
    "You sort titles from an adult video archive. For each item decide what the "
    "clip is:\n"
    "- porn: adult pornography, meaning nudity or sex acts.\n"
    "- not_porn: clearly something else. A trailer, preview or promo with no "
    "nudity, a non-adult clip, a music, dance, fashion or sports video, an "
    "interview, a tutorial, a comedy sketch, a video game video.\n"
    "- unsure: the title does not say.\n"
    "Titles come from adult tube sites, so a short descriptive title such as "
    "'Hot blonde' or 'Morning fun' is porn, and so is anything whose tags name "
    "sex acts or body parts. Answer not_porn only when the title and the tags "
    "together name a non-adult subject, and never on a bare domain name. Give "
    "confidence between 0 and 1 and a reason of at most eight words. Answer "
    "with JSON only."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["porn", "not_porn", "unsure"]},
                    "reason": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["id", "verdict", "confidence"],
            },
        }
    },
    "required": ["items"],
}

PUBLISHED = "('uploaded', 'purged')"


def is_pornhub(row: dict[str, Any]) -> bool:
    haystack = f"{row.get('page_url') or ''} {row.get('source') or ''}".lower()
    return "pornhub." in haystack


def judgeable(row: dict[str, Any]) -> bool:
    """A title is all the model gets, so a row without one is not worth a call."""
    return len(str(row.get("title") or "").strip()) >= 3


def _table(db: Db) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS curation ("
        "media_id INTEGER PRIMARY KEY, verdict TEXT NOT NULL DEFAULT '', "
        "reason TEXT NOT NULL DEFAULT '', by TEXT NOT NULL DEFAULT '', at TEXT NOT NULL, "
        "acted INTEGER NOT NULL DEFAULT 0, confidence REAL NOT NULL DEFAULT 0)"
    )
    if "confidence" not in {row["name"] for row in db.query("PRAGMA table_info(curation)")}:
        db.execute("ALTER TABLE curation ADD COLUMN confidence REAL NOT NULL DEFAULT 0")


def recorded(db: Db, media_id: int) -> dict[str, Any] | None:
    _table(db)
    return db.one("SELECT * FROM curation WHERE media_id = ?", (int(media_id),))


# acted: 0 waiting, 1 taken down, 2 put back by an operator, 3 a maybe, left up
ACTED_PENDING, ACTED_TAKEN, ACTED_RESTORED, ACTED_MAYBE = 0, 1, 2, 3


def mark_acted(db: Db, media_id: int, state: int = ACTED_TAKEN) -> None:
    _table(db)
    db.execute("UPDATE curation SET acted = ? WHERE media_id = ?", (int(state), int(media_id)))


def remember(
    db: Db,
    media_id: int,
    verdict: str,
    reason: str,
    by: str,
    confidence: float = 1.0,
) -> None:
    _table(db)
    db.execute(
        "INSERT INTO curation(media_id, verdict, reason, by, at, confidence) "
        "VALUES(?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(media_id) DO UPDATE SET verdict = excluded.verdict, reason = excluded.reason, "
        "by = excluded.by, at = excluded.at, confidence = excluded.confidence",
        (
            int(media_id),
            verdict,
            reason[:200],
            by,
            datetime.now(UTC).isoformat(timespec="seconds"),
            float(confidence),
        ),
    )


def unjudged(db: Db, *, limit: int) -> list[dict[str, Any]]:
    _table(db)
    return db.query(
        f"SELECT m.* FROM media m LEFT JOIN curation c ON c.media_id = m.id "
        f"WHERE c.media_id IS NULL AND m.status IN {PUBLISHED} AND m.size > 0 "
        "ORDER BY m.id LIMIT ?",
        (int(limit),),
    )


def takedowns(db: Db, *, limit: int = 100) -> list[dict[str, Any]]:
    """Verdicts of "not porn" that are still live.

    ``acted = 2`` is an operator saying "put it back", so those stay up. A row
    that was acted on and is live again (an upload that landed after the
    takedown, a restore from backup) is caught here a second time.
    """
    _table(db)
    return db.query(
        f"SELECT m.*, c.reason AS why, c.by AS why_by FROM media m "
        "JOIN curation c ON c.media_id = m.id "
        f"WHERE c.verdict = 'not_porn' AND c.acted IN ({ACTED_PENDING}, {ACTED_TAKEN}) "
        f"AND m.status IN {PUBLISHED} "
        "ORDER BY m.id LIMIT ?",
        (int(limit),),
    )


def short_pornhub(db: Db, *, limit: int = 100) -> list[dict[str, Any]]:
    rows = db.query(
        f"SELECT * FROM media WHERE status IN {PUBLISHED} AND duration > 0 AND duration < ? "
        "AND (page_url LIKE '%pornhub.%' OR source LIKE '%pornhub.%') ORDER BY id LIMIT ?",
        (MIN_PORNHUB_SECONDS, int(limit)),
    )
    return rows


def untimed_pornhub(db: Db, *, limit: int = 10) -> list[dict[str, Any]]:
    _table(db)
    return db.query(
        f"SELECT m.* FROM media m LEFT JOIN curation c ON c.media_id = m.id "
        f"WHERE m.status IN {PUBLISHED} AND (m.duration IS NULL OR m.duration <= 0) "
        "AND (m.page_url LIKE '%pornhub.%' OR m.source LIKE '%pornhub.%') "
        "AND (c.verdict IS NULL OR c.verdict = '') ORDER BY m.id LIMIT ?",
        (int(limit),),
    )


def probe_duration(
    row: dict[str, Any],
    host_clients: dict[str, Any],
    settings: Settings,
    db: Db,
) -> float:
    """Length of a copy that is still out there, from its own header.

    A purged row has no local file, and its page is behind whatever the source
    site asks for now, so the hoster's copy is the cheapest place to ask.
    """
    exe = tools.which("ffprobe")
    if not exe:
        return 0.0
    local = str(row.get("local_path") or "")
    links = [local] if local else []
    if not links:
        with contextlib.suppress(Exception):
            links = hosts.mirror_sources(db, settings, row, host_clients)
    for link in links:
        if not link:
            continue
        try:
            done = subprocess.run(
                [exe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", link],
                capture_output=True,
                text=True,
                timeout=40,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        try:
            seconds = float((done.stdout or "").strip().splitlines()[0])
        except (IndexError, ValueError):
            continue
        if seconds > 0:
            return seconds
    return 0.0


def ask(
    rows: list[dict[str, Any]],
    settings: Settings,
    db: Db,
) -> dict[int, dict[str, Any]] | None:
    """One model call over a batch of titles.

    Empty when the call failed in a way that may pass next time, ``None`` when
    the model refused the batch itself: a refused batch is split, and a refused
    single title is set aside, so one title cannot stall the pass for ever.
    """
    key = settings.str("gemini_api_key")
    if not key or not rows:
        return {}
    model = settings.str("gemini_model") or "gemini-3.1-flash-lite"
    base = (settings.str("gemini_base_url") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    payload = {
        "items": [
            {
                "id": int(row["id"]),
                "title": errors.scrub(row.get("title"), limit=160),
                "site": errors.scrub(row.get("source") or row.get("page_url"), limit=80),
                "seconds": int(float(row.get("duration") or 0)),
                # The tags are the strongest signal there is: a title that says
                # nothing ("JulesJordan.com") still carries its own categories.
                "tags": errors.scrub(row.get("tags_canon") or row.get("tags"), limit=120),
            }
            for row in rows
        ]
    }
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": 2048,
            "responseMimeType": "application/json",
            "responseSchema": SCHEMA,
        },
    }
    try:
        reply = requests.post(
            f"{base}/models/{model}:generateContent",
            headers={"x-goog-api-key": key, "content-type": "application/json"},
            data=json.dumps(body),
            timeout=max(10, settings.int("ai_timeout_seconds") * 3),
        )
    except Exception as exc:
        db.event("curation", f"verdict call failed: {errors.scrub(exc)}", level="warn")
        return {}
    if reply.status_code >= 400:
        db.event("curation", f"verdict answered {reply.status_code}", level="warn")
        # A refused request is about its content; anything else may pass later.
        return None if reply.status_code == 400 else {}
    try:
        text = reply.json()["candidates"][0]["content"]["parts"][0]["text"]
        items = json.loads(text).get("items") or []
    except KeyError as exc:
        # No candidate at all is a safety block on the prompt.
        db.event("curation", f"verdict answer was refused: {errors.scrub(exc)}", level="warn")
        return None
    except (IndexError, TypeError, ValueError) as exc:
        db.event("curation", f"verdict answer was not usable: {errors.scrub(exc)}", level="warn")
        return {}
    out: dict[int, dict[str, Any]] = {}
    for item in items:
        try:
            media_id = int(item["id"])
        except (KeyError, TypeError, ValueError):
            continue
        verdict = str(item.get("verdict") or "").strip()
        if verdict not in {"porn", "not_porn", "unsure"}:
            continue
        out[media_id] = {
            "verdict": verdict,
            "reason": errors.scrub(item.get("reason"), limit=120),
            "confidence": max(0.0, min(1.0, float(item.get("confidence") or 0))),
        }
    return out


def _ask_batch(
    rows: list[dict[str, Any]],
    settings: Settings,
    db: Db,
    depth: int = 0,
) -> dict[int, dict[str, Any]]:
    """Ask, and halve the batch when the model refuses it as a whole."""
    verdicts = ask(rows, settings, db)
    if verdicts is not None:
        return verdicts
    if len(rows) == 1:
        # One title the model will not read at all: set it aside, so the rest of
        # the queue keeps moving. A transient failure returns earlier.
        remember(db, int(rows[0]["id"]), "unsure", "the model refused this title", "model", 0)
        return {}
    if depth >= 3:
        return {}
    middle = len(rows) // 2
    out = _ask_batch(rows[:middle], settings, db, depth + 1)
    out.update(_ask_batch(rows[middle:], settings, db, depth + 1))
    return out


def reject(
    db: Db,
    storage: Any,
    media_id: int,
    reason: str,
    *,
    host_clients: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remove a row from the library: hoster copies, links, local file."""
    removed: list[str] = []
    clients = host_clients or {}
    for host, row in (db.hosts_for(int(media_id)) or {}).items():
        remote = str(row.get("remote_id") or "")
        client = clients.get(host)
        if remote and client is not None and hasattr(client, "delete"):
            with contextlib.suppress(Exception):
                if client.delete(remote):
                    removed.append(host)
    media = db.media(int(media_id)) or {}
    if media.get("local_path"):
        with contextlib.suppress(Exception):
            storage.purge(media["local_path"])
    db.clear_hosts(int(media_id))
    db.update_media(
        int(media_id),
        status="rejected",
        local_path="",
        filename="",
        error=reason[:200],
    )
    db.job_fail_pending(int(media_id), f"rejected: {reason[:120]}")
    return {"removed": removed}


def restorable(db: Db, *, limit: int = 10) -> list[dict[str, Any]]:
    """The newest takedowns, for an operator who disagrees with the verdict."""
    return db.query(
        "SELECT * FROM media WHERE status = 'rejected' ORDER BY id DESC LIMIT ?",
        (int(limit),),
    )


def restore(db: Db, media_id: int) -> bool:
    """Put a taken-down row back in the queue and keep the verdict quiet."""
    media = db.media(int(media_id)) or {}
    if media.get("status") != "rejected":
        return False
    db.update_media(int(media_id), status="pending", error="")
    _table(db)
    mark_acted(db, int(media_id), ACTED_RESTORED)
    return True


def sweep(
    db: Db,
    settings: Settings,
    storage: Any,
    *,
    host_clients: dict[str, Any] | None = None,
    limit: int | None = None,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """One bounded pass: record verdicts, then act on the ones still pending."""
    clients = host_clients if host_clients is not None else hosts.clients(settings)
    dry = settings.bool("curation_dry_run") if dry_run is None else dry_run
    budget = int(limit if limit is not None else settings.int("curation_batch"))
    out: dict[str, Any] = {
        "dry_run": dry,
        "short": [],
        "not_porn": [],
        "probed": 0,
        "judged": 0,
        "rejected": 0,
    }

    for row in short_pornhub(db, limit=budget):
        media_id = int(row["id"])
        reason = f"pornhub clip of {int(row['duration'])}s is a trailer, under {MIN_PORNHUB_SECONDS}s"
        remember(db, media_id, "not_porn", reason, "duration")

    # A Pornhub row with no length cannot be judged by this rule; measure a few
    # from their hoster copy so the rule eventually reaches all of them.
    for row in untimed_pornhub(db, limit=min(10, budget)):
        seconds = probe_duration(row, clients, settings, db)
        out["probed"] += 1
        if seconds <= 0:
            continue
        db.update_media(int(row["id"]), duration=seconds)
        if seconds < MIN_PORNHUB_SECONDS:
            reason = f"pornhub clip of {int(seconds)}s is a trailer, under {MIN_PORNHUB_SECONDS}s"
            remember(db, int(row["id"]), "not_porn", reason, "duration")

    if settings.bool("curation_model"):
        rows = [row for row in unjudged(db, limit=budget) if judgeable(row)]
        verdicts: dict[int, dict[str, Any]] = {}
        # Forty titles is one comfortable answer; more than that and the model
        # starts dropping the tail of the list.
        for start in range(0, len(rows), BATCH):
            chunk = rows[start : start + BATCH]
            verdicts.update(_ask_batch(chunk, settings, db))
        out["judged"] = len(verdicts)
        for row in rows:
            verdict = verdicts.get(int(row["id"]))
            if not verdict:
                continue
            remember(
                db,
                int(row["id"]),
                verdict["verdict"],
                verdict["reason"],
                "model",
                verdict["confidence"],
            )
            if verdict["verdict"] == "not_porn" and verdict["confidence"] < CONFIDENT:
                # A maybe is not a takedown: keep the verdict, leave the row.
                mark_acted(db, int(row["id"]), ACTED_MAYBE)

    for row in takedowns(db, limit=budget):
        media_id = int(row["id"])
        reason = str(row.get("why") or "not porn")
        entry = {"id": media_id, "title": row.get("title"), "reason": reason}
        if str(row.get("why_by") or "") == "duration":
            out["short"].append(entry)
        else:
            out["not_porn"].append(entry)
        if dry:
            continue
        reject(db, storage, media_id, reason, host_clients=clients)
        mark_acted(db, media_id)
        out["rejected"] += 1
    return out
