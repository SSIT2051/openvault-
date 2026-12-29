"""Publishing poster frames so a card never waits for the sandbox.

The publisher shells out to wrangler, so the tests replace the subprocess and
check the bookkeeping around it: what counts as due, what a failed deploy
leaves behind, and that the immutable header ships with the pictures.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from onionvault import posters, thumbs


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    return tmp_path / "ov"


def _posters(home, count: int) -> None:
    directory = thumbs.directory(home)
    for media_id in range(1, count + 1):
        (directory / f"gen-{media_id}.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 32)


def test_nothing_is_due_before_a_poster_exists(state, home):
    assert posters.poster_count(home) == 0
    assert posters.due(home, state.settings) is False


def test_new_posters_are_due(state, home):
    _posters(home, 3)
    assert posters.pending(home) == 3
    assert posters.due(home, state.settings) is True


def test_a_recent_publish_is_not_repeated(state, home):
    _posters(home, 2)
    posters.state_path(home).write_text(
        json.dumps({"published": 2, "at": datetime.now(UTC).isoformat(timespec="seconds")})
    )
    assert posters.pending(home) == 0
    assert posters.due(home, state.settings) is False


def test_an_old_publish_with_new_posters_is_due(state, home):
    _posters(home, 4)
    long_ago = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    posters.state_path(home).write_text(json.dumps({"published": 2, "at": long_ago}))
    assert posters.pending(home) == 2
    assert posters.due(home, state.settings) is True


def test_no_token_means_no_deploy(state, home, monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    _posters(home, 2)
    assert posters.due(home, state.settings) is False


def test_publish_records_what_went_out(state, home, monkeypatch):
    _posters(home, 5)
    seen: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = "Uploaded 5 files"
        stderr = ""

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return Done()

    monkeypatch.setattr(posters.subprocess, "run", fake_run)

    result = posters.publish(home, state.settings)

    assert result["ok"] is True
    assert result["published"] == 5
    assert seen and "pages" in seen[0] and posters.PROJECT in seen[0]
    assert posters.state(home)["published"] == 5
    headers = (thumbs.directory(home) / "_headers").read_text()
    assert "immutable" in headers


def test_a_failed_deploy_keeps_the_old_count(state, home, monkeypatch):
    _posters(home, 3)
    posters.state_path(home).write_text(json.dumps({"published": 3, "at": "2026-01-01T00:00:00+00:00"}))
    _posters(home, 5)

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "Authentication error"

    monkeypatch.setattr(posters.subprocess, "run", lambda argv, **kw: Failed())

    result = posters.publish(home, state.settings)

    assert result["ok"] is False
    assert result["published"] == 3
    assert posters.pending(home) == 2
