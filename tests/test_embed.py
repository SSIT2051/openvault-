"""Encrypted embed players (cosplaytele's cossora iframe)."""

import base64

from Crypto.Cipher import AES

from onionvault import embed


def _encrypt(url: str, key: str) -> str:
    """Same shape as the player: AES-256-CBC, hex key bytes, zero IV."""
    noise = b"\xeb\x9cl\xff8p\x9d\xebm\x04\x97+\x04%\xfep"
    payload = noise + url.encode()
    pad = 16 - len(payload) % 16
    payload += bytes([pad]) * pad
    cipher = AES.new(key.encode(), AES.MODE_CBC, b"\x00" * 16)
    return base64.b64encode(cipher.encrypt(payload)).decode()

EMBED_ID = "5aa0e819-0e86-4e8f-b154-c94a6bd25c02"
KEY = "f7390e82b6521fd4d8e6d1e1d6f98508"
STREAM = f"https://cossora.stream/api-embed/{EMBED_ID}/index.m3u8?token=abc.def"


def _embed_html(stream: str = STREAM, key: str = KEY, encrypt_key: str | None = None) -> str:
    blob = _encrypt(stream, encrypt_key or key)
    return (
        "<html><head><title>Player</title></head><body>"
        f"<script>videoURL = '{blob}';"
        f"videoURLDescrypt = decryptLink(videoURL, '{key}');"
        "jwplayer('mse').setup({file: videoURLDescrypt, hlshtml: true});</script>"
        "</body></html>"
    )


class FakeResponse:
    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code


class FakeHttp:
    def __init__(self, pages: dict[str, FakeResponse]):
        self.pages = pages
        self.seen: list[tuple[str, dict]] = []

    def get(self, url, headers=None, timeout=None):
        del timeout
        self.seen.append((url, headers or {}))
        return self.pages.get(url, FakeResponse("not found", 404))


def test_finds_the_embedded_player():
    html = f'<p>watch</p><iframe src="https://cossora.stream/embed/{EMBED_ID}" allowfullscreen></iframe>'
    found = embed.embeds(html)
    assert [item["id"] for item in found] == [EMBED_ID]
    assert embed.embeds("no players here") == []


def test_decrypts_the_signed_playlist():
    html = _embed_html()
    blob = html.split("videoURL = '")[1].split("'")[0]
    assert embed._decrypt(blob, KEY) == STREAM


def test_resolves_with_the_page_as_referer():
    page = "https://cosplaytele.com/a-little-story-after-the-rain/"
    http = FakeHttp({f"https://cossora.stream/embed/{EMBED_ID}": FakeResponse(_embed_html())})
    found = embed.resolve(f'<iframe src="https://cossora.stream/embed/{EMBED_ID}">', http, referer=page)
    assert found["urls"] == [STREAM]
    assert found["headers"]["Referer"] == page
    assert http.seen[0][1]["Referer"] == page


def test_embed_needs_the_referer_or_it_errors():
    page = "https://cosplaytele.com/x/"
    embed_url = f"https://cossora.stream/embed/{EMBED_ID}"
    http = FakeHttp({embed_url: FakeResponse('{"error":true,"message":"Unknown Error xD"}', 404)})
    found = embed.resolve(f'<iframe src="{embed_url}">', http, referer=page)
    assert found["urls"] == []
    assert "404" in found["error"]


def test_broken_payload_is_reported_not_raised():
    embed_url = f"https://cossora.stream/embed/{EMBED_ID}"
    http = FakeHttp({embed_url: FakeResponse("<html>no script here</html>")})
    found = embed.cossora(EMBED_ID, http, referer="https://cosplaytele.com/x/")
    assert found["urls"] == []
    assert "encrypted payload" in found["error"]


def test_wrong_key_fails_cleanly():
    embed_url = f"https://cossora.stream/embed/{EMBED_ID}"
    bad = _embed_html(encrypt_key="1" * 32)
    http = FakeHttp({embed_url: FakeResponse(bad)})
    found = embed.cossora(EMBED_ID, http, referer="https://cosplaytele.com/x/")
    assert found["urls"] == []
    assert found["error"]
