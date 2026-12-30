"""The edge keeper is the only thing that can wake a paused sandbox.

Its copy of this box's key goes stale when the sandbox is replaced, and then it
answers `unauthorized` to every run and nothing wakes the box. These tests pin
the repair path, and that a keeper which is merely down is reported rather than
"fixed" by rewriting its key.
"""

import json

from onionvault import keeper


class FakeResponse:
    def __init__(self, status: int, payload: dict | str):
        self.status_code = status
        self._payload = payload
        self.ok = 200 <= status < 300
        self.text = payload if isinstance(payload, str) else json.dumps(payload)

    def json(self):
        if isinstance(self._payload, str):
            raise ValueError("not json")
        return self._payload


def _keeper_replies(monkeypatch, replies: list[FakeResponse]) -> list[str]:
    """Answers each probe in turn and records the URLs asked for."""
    asked: list[str] = []

    def fake_get(url, **kwargs):
        asked.append(url)
        return replies[min(len(asked) - 1, len(replies) - 1)]

    monkeypatch.setattr(keeper.requests, "get", fake_get)
    return asked


def _secret_writes(monkeypatch, status: int = 200) -> list[dict]:
    written: list[dict] = []

    def fake_put(url, data=None, headers=None, timeout=None):
        written.append({"url": url, "body": json.loads(data)})
        return FakeResponse(status, {"success": status == 200})

    monkeypatch.setattr(keeper.requests, "put", fake_put)
    return written


def _ready(state, monkeypatch) -> None:
    monkeypatch.setenv("OPENHANDS_API_KEY", "box-key")
    state.settings.set_many({"cloudflare_account_id": "acc", "cloudflare_api_token": "cf"})


def test_a_refused_key_is_pushed_back_and_the_keeper_rechecked(state, monkeypatch):
    _ready(state, monkeypatch)
    _keeper_replies(monkeypatch, [FakeResponse(401, {"ok": False, "error": "unauthorized"}), FakeResponse(200, {"ok": True})])
    written = _secret_writes(monkeypatch)

    result = keeper.ensure(state.settings, state.home)

    assert result["ok"] is True
    assert result["rekeyed"] is True
    assert written[0]["body"] == {"name": "OPENHANDS_API_KEY", "text": "box-key", "type": "secret_text"}
    assert "/workers/scripts/onionvault-api/secrets" in written[0]["url"]


def test_a_working_keeper_costs_no_secret_write(state, monkeypatch):
    _ready(state, monkeypatch)
    _keeper_replies(monkeypatch, [FakeResponse(200, {"ok": True})])
    written = _secret_writes(monkeypatch)

    result = keeper.ensure(state.settings, state.home)

    assert result["ok"] is True
    assert not written


def test_a_keeper_that_is_down_is_reported_and_not_rekeyed(state, monkeypatch):
    _ready(state, monkeypatch)
    _keeper_replies(monkeypatch, [FakeResponse(200, {"ok": False, "error": "cloud API HTTP 502"})])
    written = _secret_writes(monkeypatch)

    result = keeper.ensure(state.settings, state.home)

    assert result["ok"] is False
    assert result["body"]["error"] == "cloud API HTTP 502"
    assert not written


def test_a_key_that_cannot_be_written_says_why(state, monkeypatch):
    monkeypatch.setenv("OPENHANDS_API_KEY", "box-key")
    _keeper_replies(monkeypatch, [FakeResponse(401, {"ok": False})])
    _secret_writes(monkeypatch)

    result = keeper.ensure(state.settings, state.home)

    assert result["ok"] is False
    assert result["rekeyed"] is False
    assert "missing" in result["rekey_error"]


def test_the_key_on_disk_is_used_when_the_environment_has_none(state, monkeypatch):
    (state.home / keeper.KEY_FILE).write_text("from-disk")
    asked = _keeper_replies(monkeypatch, [FakeResponse(200, {"ok": True})])

    assert keeper.ensure(state.settings, state.home)["ok"] is True
    assert asked and asked[0].endswith("/__keeper")


def test_the_maintenance_pass_records_the_change_once(state, monkeypatch):
    _ready(state, monkeypatch)
    _keeper_replies(monkeypatch, [FakeResponse(401, {"ok": False}), FakeResponse(200, {"ok": True})])
    _secret_writes(monkeypatch)
    maintenance = state.maintenance

    maintenance.check_keeper()
    maintenance._last_keeper = 0.0
    maintenance.check_keeper()
    maintenance._last_keeper = 0.0
    maintenance.check_keeper()

    messages = [row["message"] for row in state.db.query("SELECT message FROM events WHERE kind='keepalive'")]
    assert messages.count("Re-pushed this box's key to the edge keeper") == 1


def test_a_keeper_that_cannot_be_repaired_is_an_error_event(state, monkeypatch):
    _ready(state, monkeypatch)
    _keeper_replies(monkeypatch, [FakeResponse(200, {"ok": False, "error": "cloud API HTTP 502"})])
    _secret_writes(monkeypatch)

    state.maintenance.check_keeper()

    rows = state.db.query("SELECT message, level FROM events WHERE kind='keepalive'")
    assert rows and rows[-1]["level"] == "error"
    assert "cannot wake this box" in rows[-1]["message"]
