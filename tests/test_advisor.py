"""Fault triage: readable errors, counted repeats, and an advisor that decides."""

from __future__ import annotations

import json

import pytest

from onionvault import errors
from onionvault.advisor import Advisor, guess
from onionvault.pipeline import Pipeline

from .helpers import MockHTTP, install_site


@pytest.fixture()
def mock():
    server = MockHTTP()
    server.site_root = install_site(server)  # type: ignore[attr-defined]
    yield server
    server.close()


def _pipeline(state):
    return Pipeline(state.db, state.settings, state.storage, state.home / "media")


def test_error_text_drops_the_token_and_the_run_numbers():
    raw = (
        "master: Expecting value: line 1 column 1 (char 0); hls "
        "https://cossora.stream/api-embed/188360be-21aa-4277/index.m3u8?token=secret.jwt&v=3"
    )
    text = errors.scrub(raw)
    assert "secret.jwt" not in text, "a live token was written to the event log"
    assert "cossora.stream/api-embed/188360be-21aa-4277/index.m3u8?…" in text
    assert len(text) < len(raw)
    assert errors.signature(raw) == errors.signature(raw.replace("188360be", "99999999").replace(
        "line 1 column 1", "line 4 column 9"))


def test_repeated_errors_are_counted_not_repeated(state):
    for _ in range(4):
        state.db.event("download", "#12 failed: master: Expecting value: line 1 column 1", level="error")
    rows = state.db.query("SELECT message, meta FROM events WHERE level = 'error'")
    assert len(rows) == 1, "the same fault filled the feed four times"
    assert json.loads(rows[0]["meta"])["count"] == 4


def test_a_dead_page_is_parked_not_retried(state, mock, monkeypatch):
    from onionvault.download import DownloadError

    state.settings.set("ai_triage_enabled", "0")
    # One attempt makes the first refusal the final one, which is when triage runs.
    state.settings.set("max_download_attempts", "1")
    media_id = state.db.add_media(page_url="https://cosplaytele.com/gone/", title="Gone")
    state.db.set_status(media_id, "pending")
    state.db.enqueue("download", media_id, {})

    def refuse(media, **kwargs):
        raise DownloadError("yt-dlp: ERROR: Unsupported URL: https://cosplaytele.com/gone/")

    pipeline = _pipeline(state)
    monkeypatch.setattr(pipeline.downloader, "download", refuse)
    for _ in range(10):
        job = state.db.claim_job("download", "sandbox", local_only=True)
        if not job:
            break
        pipeline.run_download_job(job)
        if state.db.media(media_id)["status"] in ("invalid", "account"):
            break

    row = state.db.media(media_id)
    assert row["status"] == "invalid", row["status"]
    assert "gone" in (row["error"] or "")


def test_a_bad_json_site_error_is_seen_as_broken():
    verdict = guess("master: Expecting value: line 1 column 1 (char 0)")
    assert verdict["action"] == "site_broken"
    assert guess("HTTP Error 404: Not Found")["action"] == "dead_link"
    assert guess("timed out")["action"] == "retry"


def test_the_advisor_caches_the_model_answer(state):
    mock = MockHTTP()
    try:
        mock.route(
            "POST",
            "/v1beta/models/gemini-test:generateContent",
            lambda request: (
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "action": "needs_account",
                                                "reason": "the site wants a subscription",
                                                "confidence": 0.9,
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                },
                {},
            ),
        )
        state.settings.set_many(
            {
                "gemini_api_key": "test-key",
                "gemini_model": "gemini-test",
                "gemini_base_url": mock.url + "/v1beta",
                "ai_triage_enabled": "true",
            }
        )
        advisor = Advisor(state.db, state.settings)
        first = advisor.triage(error="403 Forbidden: members only", site="site-a")
        second = advisor.triage(error="403 Forbidden: members only", site="site-a")

        assert first["action"] == "needs_account", first
        assert first["source"] == "ai"
        assert second["source"] == "cache"
        calls = [row for row in mock.log if row["method"] == "POST"]
        assert len(calls) == 1, "the same signature was paid for twice"
        assert calls[0]["headers"].get("x-goog-api-key") == "test-key"
    finally:
        mock.close()


def test_the_advisor_stands_down_when_the_api_fails(state):
    state.settings.set_many(
        {
            "gemini_api_key": "test-key",
            "gemini_model": "gemini-test",
            "gemini_base_url": "http://127.0.0.1:9/v1beta",
            "ai_timeout_seconds": "3",
            "ai_cache_hours": "0",
        }
    )
    advisor = Advisor(state.db, state.settings)
    verdict = advisor.triage(error="404 Not Found", site="site-b")
    assert verdict["action"] == "dead_link"
    assert verdict["source"] == "rule"
