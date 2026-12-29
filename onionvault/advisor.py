"""Ask a language model what a failed download actually is.

The pipeline can tell an error from a success but not a dead page from a hoster
that wants an account from a source site whose player is simply broken, and it
retries all three the same way. A short, cheap model call classifies the fault
so the row can be dropped, parked or retried on purpose instead of by habit.

The advisor is optional and defensive by design: with no key it falls back to
patterns, every verdict is cached by error signature, calls are budgeted per
hour, and a slow or broken API answers "retry" rather than holding a worker.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import UTC, datetime, timedelta

import requests

from . import errors

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

# What the pipeline can do with a verdict.
ACTIONS = ("retry", "dead_link", "needs_account", "site_broken", "offsite")

SYSTEM = (
    "You classify failures of an automated video archiver. It finds videos on "
    "source sites, downloads the best quality with yt-dlp or an HLS reader, and "
    "uploads the file to hosters. For each error decide one action:\n"
    "- retry: the fault is temporary (timeout, dropped connection, rate limit, "
    "server error, token that expires).\n"
    "- dead_link: the page or media is gone (404, 410, removed, unsupported URL, "
    "no video on the page, DMCA). Retrying cannot help.\n"
    "- needs_account: the site demands login, subscription, captcha or age proof.\n"
    "- site_broken: the site answers consistently with malformed data (bad JSON, "
    "empty HLS master, broken player) for every video. Retrying cannot help until "
    "the site changes.\n"
    "- offsite: the file lives on an external hoster that must be fetched directly.\n"
    "Answer with JSON only: action, reason (one short sentence, no URLs), confidence."
)

REPORT_SYSTEM = (
    "You write a short status report for an automated video archiver. You get a "
    "JSON snapshot: queues, hoster health, storage, worker nodes, the most common "
    "errors of the last hour and the repair actions the operator can trigger. "
    "The queue totals are cumulative, so judge what is broken now by "
    "failed_last_hour, not by the all-time failed counts. "
    "Write at most 120 words of plain English, in three labelled parts: "
    "A) what is working, B) what is broken and why, C) what to do next. Name at "
    "most two repair actions from the snapshot, using their exact ids. Never "
    "invent numbers. Answer with JSON only: summary (the report text) and "
    "actions (a list of at most three ids)."
)

_REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "actions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "actions"],
}

_VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "reason": {"type": "string"},
        "confidence": {"type": "number"},
    },
    "required": ["action", "reason", "confidence"],
}

# Patterns for the no-key path, and the last word when the model is unreachable.
_RULES: tuple[tuple[str, str], ...] = (
    (r"\b(404|410)\b|not found|removed|deleted|unsupported url|no video|no such file", "dead_link"),
    (r"\b(401|403)\b|login|log ?in|password|account|subscri|captcha|age verif", "needs_account"),
    (r"expecting value|json ?decode|empty master|no segments|"
     r"invalid hls|unsupported codec|ffprobe failed.*master", "site_broken"),
    (r"offsite|external host|hotlink", "offsite"),
)
_DEAD_URL = re.compile(r"cossora\.stream|bustvg\.cn|cosplaytele\.com", re.IGNORECASE)


def guess(text: str | None) -> dict:
    """A verdict from the error text alone."""
    body = (text or "").lower()
    for pattern, action in _RULES:
        if re.search(pattern, body):
            return {"action": action, "reason": errors.first_line(text), "confidence": 0.35, "source": "rule"}
    return {"action": "retry", "reason": errors.first_line(text) or "unknown fault", "confidence": 0.2, "source": "rule"}


# 503 is the model being over capacity and 429 is our own rate; both pass.
OVERLOADED = (429, 500, 502, 503, 504)


class Advisor:
    """Triage of download faults, cached and budgeted."""

    def __init__(self, db, settings):
        self.db = db
        self.settings = settings
        self._lock = threading.Lock()
        self._calls: list[float] = []

    # ------------------------------------------------------------- config

    def configured(self) -> bool:
        return bool(self.settings.str("gemini_api_key")) and self.settings.bool("ai_triage_enabled")

    def model(self) -> str:
        return self.settings.str("gemini_model") or "gemini-3.1-flash-lite"

    def base_url(self) -> str:
        return (self.settings.str("gemini_base_url") or BASE_URL).rstrip("/")

    def budget(self) -> int:
        return max(0, self.settings.int("ai_max_calls_per_hour"))

    # -------------------------------------------------------------- calls

    def triage(
        self,
        *,
        error: str,
        title: str = "",
        url: str = "",
        site: str = "",
        use_ai: bool = True,
    ) -> dict:
        """Classify one fault. Never raises and never blocks for long."""
        sig = errors.signature(f"{site} {error}")
        cached = self._cached(sig)
        if cached:
            return cached
        verdict = None
        if use_ai and self.configured():
            verdict = self._ask(error, title=title, url=url, site=site, sig=sig)
        if verdict is None:
            verdict = guess(error)
            verdict["signature"] = sig
        self._remember(sig, verdict)
        return verdict

    def _cached(self, sig: str) -> dict | None:
        hours = max(0, self.settings.int("ai_cache_hours"))
        if hours <= 0:
            return None
        row = self.db.one("SELECT * FROM ai_verdicts WHERE signature = ?", (sig,))
        if not row:
            return None
        try:
            age = time.time() - float(row["stamp"])
        except (TypeError, ValueError):
            return None
        if age > hours * 3600:
            return None
        return {
            "action": row["action"],
            "reason": row["reason"],
            "confidence": float(row["confidence"] or 0),
            "source": "cache",
            "signature": sig,
        }

    def _remember(self, sig: str, verdict: dict) -> None:
        try:
            self.db.execute(
                "INSERT INTO ai_verdicts(signature, action, reason, confidence, stamp) "
                "VALUES(?, ?, ?, ?, ?) ON CONFLICT(signature) DO UPDATE SET "
                "action = excluded.action, reason = excluded.reason, "
                "confidence = excluded.confidence, stamp = excluded.stamp",
                (
                    sig,
                    verdict.get("action", "retry"),
                    errors.scrub(verdict.get("reason", ""), limit=200),
                    float(verdict.get("confidence") or 0),
                    str(time.time()),
                ),
            )
        except Exception:
            pass

    def _within_budget(self) -> bool:
        now = time.time()
        with self._lock:
            self._calls = [stamp for stamp in self._calls if now - stamp < 3600]
            if len(self._calls) >= self.budget():
                return False
            self._calls.append(now)
            return True

    def _ask(self, error: str, *, title: str, url: str, site: str, sig: str) -> dict | None:
        if not self._within_budget():
            return None
        prompt = json.dumps(
            {
                "error": errors.scrub(error, limit=600),
                "site": errors.scrub(site, limit=200),
                "page": errors.scrub(url, limit=200),
                "title": errors.scrub(title, limit=120),
            },
            ensure_ascii=False,
        )
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": 200,
                "responseMimeType": "application/json",
                "responseSchema": _VERDICT_SCHEMA,
            },
        }
        timeout = max(3, self.settings.int("ai_timeout_seconds"))
        try:
            reply = requests.post(
                f"{self.base_url()}/models/{self.model()}:generateContent",
                headers={
                    "x-goog-api-key": self.settings.str("gemini_api_key"),
                    "content-type": "application/json",
                },
                data=json.dumps(body),
                timeout=timeout,
            )
        except Exception as exc:
            self.db.event("ai", f"triage call failed: {errors.scrub(exc)}", level="warn")
            return None
        if reply.status_code >= 400:
            self.db.event(
                "ai",
                f"triage answered {reply.status_code}: {errors.scrub(reply.text, limit=160)}",
                level="warn",
            )
            return None
        try:
            payload = reply.json()
            text = payload["candidates"][0]["content"]["parts"][0]["text"]
            verdict = json.loads(text)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            self.db.event("ai", f"triage answer was not usable: {errors.scrub(exc)}", level="warn")
            return None
        action = str(verdict.get("action") or "").strip()
        if action not in ACTIONS:
            return None
        return {
            "action": action,
            "reason": errors.scrub(verdict.get("reason"), limit=200),
            "confidence": max(0.0, min(1.0, float(verdict.get("confidence") or 0))),
            "source": "ai",
            "signature": sig,
        }

    def _post(self, body: dict, *, timeout: int):
        return requests.post(
            f"{self.base_url()}/models/{self.model()}:generateContent",
            headers={
                "x-goog-api-key": self.settings.str("gemini_api_key"),
                "content-type": "application/json",
            },
            data=json.dumps(body),
            timeout=timeout,
        )

    def _cooling(self) -> bool:
        """A model that just refused is not asked again for a while."""
        until = self.settings.str("ai_down_until")
        if not until:
            return False
        try:
            return datetime.fromisoformat(until) > datetime.now(UTC)
        except ValueError:
            return False

    def _note_busy(self, status: int) -> None:
        if status not in OVERLOADED:
            return
        hits = self.settings.int("ai_busy_hits") + 1
        minutes = min(180, 15 * 2 ** (hits - 1))
        self.settings.set_many({
            "ai_busy_hits": str(hits),
            "ai_down_until": (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(timespec="seconds"),
        })

    def _note_ok(self) -> None:
        if self.settings.int("ai_busy_hits") or self.settings.str("ai_down_until"):
            self.settings.set_many({"ai_busy_hits": "0", "ai_down_until": ""})

    def summary(self, snapshot: dict, *, actions: list[str]) -> dict | None:
        """One plain-language report over a snapshot of the pipeline.

        Optional like every other call: no key, no budget or a broken answer
        returns None and the caller shows the numbers alone.
        """
        if not self.configured() or not self._within_budget() or self._cooling():
            return None
        prompt = json.dumps(
            {"snapshot": snapshot, "repair_actions": actions},
            ensure_ascii=False,
            default=str,
        )
        body = {
            "systemInstruction": {"parts": [{"text": REPORT_SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": prompt[:12000]}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 400,
                "responseMimeType": "application/json",
                "responseSchema": _REPORT_SCHEMA,
            },
        }
        try:
            reply = self._post(body, timeout=max(5, self.settings.int("ai_timeout_seconds")))
            if reply.status_code in OVERLOADED:
                # The model is busy, not broken: wait once, then leave it alone
                # for a while instead of failing the same way every hour.
                time.sleep(4)
                reply = self._post(body, timeout=max(5, self.settings.int("ai_timeout_seconds")))
            if reply.status_code >= 400:
                self._note_busy(reply.status_code)
                self.db.event("ai", f"report answered {reply.status_code}", level="info")
                return None
            self._note_ok()
            text = reply.json()["candidates"][0]["content"]["parts"][0]["text"]
            data = json.loads(text)
        except Exception as exc:
            self.db.event("ai", f"report call failed: {errors.scrub(exc)}", level="warn")
            return None
        summary = errors.scrub(data.get("summary") or "", limit=1200)
        if not summary:
            return None
        picked = [str(item) for item in (data.get("actions") or [])][:3]
        return {"summary": summary, "actions": [a for a in picked if a in actions], "source": "ai"}

    # ------------------------------------------------------------- report

    def status(self) -> dict:
        try:
            verdicts = int(self.db.scalar("SELECT COUNT(*) FROM ai_verdicts", default=0))
        except Exception:
            verdicts = 0
        now = time.time()
        with self._lock:
            recent = len([stamp for stamp in self._calls if now - stamp < 3600])
        return {
            "configured": self.configured(),
            "model": self.model(),
            "budget_per_hour": self.budget(),
            "calls_last_hour": recent,
            "verdicts": verdicts,
        }
