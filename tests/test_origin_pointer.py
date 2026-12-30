import time

from onionvault import cloud
from onionvault.api import _learn_public_host

LIVE_HOST = "work-1-abcdefghijklmnop.prod-runtime.all-hands.dev"
OLD = "https://work-1-oldname.prod-runtime.all-hands.dev"


class FakeRequest:
    def __init__(self, host: str):
        self.headers = {"host": host}


def _moved(state) -> list[str]:
    return [
        row["message"]
        for row in state.db.query("SELECT message FROM events WHERE kind='keepalive'")
        if "new public address" in row["message"]
    ]


def _wait_for(published: list) -> None:
    for _ in range(200):
        if published:
            return
        time.sleep(0.01)


def test_a_new_runtime_host_becomes_the_public_address(state, monkeypatch):
    published = []
    monkeypatch.setattr(cloud, "publish_origin", lambda settings: published.append(True))
    state.settings.set_many({"public_base_url": OLD})

    _learn_public_host(state, FakeRequest(LIVE_HOST))

    assert state.settings.str("public_base_url") == f"https://{LIVE_HOST}"
    _wait_for(published)
    assert published == [True]
    assert _moved(state)


def test_a_foreign_host_is_ignored(state, monkeypatch):
    published = []
    monkeypatch.setattr(cloud, "publish_origin", lambda settings: published.append(True))
    state.settings.set_many({"public_base_url": OLD})

    _learn_public_host(state, FakeRequest("attacker.example.com"))
    _learn_public_host(state, FakeRequest("prod-runtime.all-hands.dev.evil.test"))

    assert state.settings.str("public_base_url") == OLD
    assert published == []


def test_the_same_host_writes_nothing(state, monkeypatch):
    published = []
    monkeypatch.setattr(cloud, "publish_origin", lambda settings: published.append(True))
    state.settings.set_many({"public_base_url": f"https://{LIVE_HOST}"})

    _learn_public_host(state, FakeRequest(LIVE_HOST))

    assert published == []
    assert _moved(state) == []


def test_a_port_in_the_host_header_is_dropped(state, monkeypatch):
    monkeypatch.setattr(cloud, "publish_origin", lambda settings: None)
    state.settings.set_many({"public_base_url": OLD})

    _learn_public_host(state, FakeRequest(f"{LIVE_HOST}:443"))

    assert state.settings.str("public_base_url") == f"https://{LIVE_HOST}"


def test_a_host_that_will_not_persist_is_published_once(state, monkeypatch):
    """The write costs a KV put, and a request per put exhausts the day's budget."""
    published = []
    monkeypatch.setattr(cloud, "publish_origin", lambda settings: published.append(True))
    monkeypatch.setattr(state.settings, "set_many", lambda values: None)
    state.settings.set_many({"public_base_url": OLD})

    for _ in range(5):
        _learn_public_host(state, FakeRequest(LIVE_HOST))

    _wait_for(published)
    assert published == [True]
    assert len(_moved(state)) == 1


def test_publishing_without_credentials_explains_itself(state):
    state.settings.set_many({"public_base_url": OLD, "cloudflare_api_token": ""})

    result = cloud.publish_origin(state.settings)

    assert result["ok"] is False
    assert "not configured" in result["reason"]


def test_publishing_puts_the_address_in_kv(state, monkeypatch):
    state.settings.set_many(
        {
            "public_base_url": "https://work-1-live.prod-runtime.all-hands.dev",
            "cloudflare_api_token": "token",
            "cloudflare_account_id": "account",
            "cloudflare_kv_namespace": "space",
        }
    )
    seen = {}

    class Response:
        ok = True
        status_code = 200
        text = ""

    def fake_put(url, data=None, headers=None, timeout=None):
        seen.update(url=url, data=data, headers=headers)
        return Response()

    monkeypatch.setattr(cloud.requests, "put", fake_put)

    result = cloud.publish_origin(state.settings)

    assert result == {"ok": True, "origin": "https://work-1-live.prod-runtime.all-hands.dev"}
    assert seen["url"].endswith("/accounts/account/storage/kv/namespaces/space/values/origin")
    assert seen["data"] == "https://work-1-live.prod-runtime.all-hands.dev"
    assert seen["headers"]["Authorization"] == "Bearer token"
