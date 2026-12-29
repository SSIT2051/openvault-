

# ------------------------------------------------- the third slot without a key

def test_third_slot_stays_silent_unless_enabled(state):
    from onionvault import hosts as hosts_mod

    state.settings.set_many({"hoster3_key": "", "hoster3_domain": "", "hoster3_gofile": "0"})
    client = hosts_mod.clients(state.settings)["hoster3"]
    assert client.delegate() is None
    assert client.configured() is False
    assert "hoster3" not in hosts_mod.configured_hosts(state.settings)


def test_third_slot_falls_back_to_gofile(state, monkeypatch):
    from onionvault import hosts as hosts_mod

    state.settings.set_many({"hoster3_key": "", "hoster3_domain": "", "hoster3_gofile": "1"})
    client = hosts_mod.clients(state.settings)["hoster3"]
    assert client.configured() is True
    assert client.name() == "GoFile"

    captured = {}

    class FakeResponse:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload
            self.text = ""

        def json(self):
            return self._payload

    def fake_get(url, **kwargs):
        captured["servers"] = url
        return FakeResponse({"data": {"servers": [{"name": "store-test"}]}})

    def fake_post(url, data=None, files=None, timeout=None):
        captured["upload"] = (url, data, sorted((files or {}).keys()))
        handle = (files or {})["file"][1]
        captured["bytes"] = len(handle.read())
        return FakeResponse({"data": {"id": "abc-123", "downloadPage": "https://gofile.io/d/abc123"}})

    monkeypatch.setattr("requests.get", fake_get)
    monkeypatch.setattr("requests.post", fake_post)
    path = state.db.path and __import__("pathlib").Path(state.db.path).parent / "clip.mp4"
    path.write_bytes(b"z" * 4096)

    result = client.upload(path)
    assert result.host == "hoster3"
    assert result.remote_id == "abc-123"
    assert result.page == "https://gofile.io/d/abc123"
    assert captured["upload"][0] == "https://store-test.gofile.io/contents/uploadfile"
    assert captured["bytes"] == 4096


def test_third_slot_reports_the_fallbacks_size_ceiling(state):
    """GoFile drops big writes, so the slot must skip them before trying."""
    from onionvault import hosts as hosts_mod

    state.settings.set_many({"hoster3_key": "", "hoster3_gofile": "1", "hoster3_max_mb": "1500"})
    client = hosts_mod.clients(state.settings)["hoster3"]
    assert client.max_upload_bytes() == 1500 * 1024 * 1024


def test_third_slot_uses_a_configured_xfilesharing_host(state):
    from onionvault import hosts as hosts_mod

    state.settings.set_many({
        "hoster3_key": "key123", "hoster3_domain": "vidhide.example",
        "hoster3_name": "VidHide", "hoster3_api": "vidhide.example/api",
    })
    client = hosts_mod.clients(state.settings)["hoster3"]
    assert client.delegate() is None
    assert client.name() == "VidHide"
    assert "hoster3" in hosts_mod.active_hosts(state.settings)


def test_catalogue_advertises_the_third_mirror(state):
    from onionvault import api as api_mod

    row = {"id": 7, "title": "t", "page_url": "https://x.example/v/1"}
    rows = {
        "byse": {"url": "https://byse.example/f/abc", "embed": "https://byse.example/e/abc"},
        "doodstream": {"url": "https://dood.example/e/1", "status": "uploaded"},
    }
    item = api_mod._public_item(row, rows, live={"doodstream", "byse"})
    # Byse is HD2 and Doodstream is the last slot; Streamtape owns HD1.
    assert item["hd2_embed"] == "/api/public/embed/7/2"
    assert item["hd2_type"] == "iframe"
    assert item["hd4_embed"] == "/api/public/embed/7/4"
    # A slot nobody filled stays empty rather than missing.
    assert item["hd1_open"] == "" and item["hd1_embed"] == "" and item["hd3_open"] == ""
    assert "hd2_open" in item and item["hd2_open"] == "/api/public/embed/7/2"


def test_rows_imported_without_a_site_get_the_site_that_owns_their_url(state):
    site = state.db.add_site("https://known.example/", adapter="html-list", depth=1, max_pages=2)
    loose = state.db.add_media("https://known.example/v/9", site_id=None, title="loose")
    other = state.db.add_media("https://elsewhere.example/v/9", site_id=None, title="other")

    from onionvault.maintenance import Maintenance

    assert Maintenance(state.db, state.settings, state.storage).attribute_sites() == 1
    assert state.db.media(loose)["site_id"] == site
    assert state.db.media(other)["site_id"] is None
