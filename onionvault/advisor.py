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
