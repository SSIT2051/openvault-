"""Web Bot Auth: the crawler signs its requests and publishes the key."""

from __future__ import annotations

import base64
import json
import time

import pytest
from onionvault import botauth, http


def test_key_is_created_once_with_owner_only_permissions(tmp_path):
    first = botauth.load_key(tmp_path)
    second = botauth.load_key(tmp_path)

    assert botauth.public_bytes(first) == botauth.public_bytes(second)
    mode = (tmp_path / botauth.KEY_FILE).stat().st_mode & 0o777
    assert mode == 0o600


def test_signature_verifies_for_the_authority_it_covers(tmp_path):
    signer = botauth.Signer(botauth.load_key(tmp_path), "https://ov.example")
    headers = signer.headers("GET", "https://tubex.example/watch/1")

    assert headers["Signature-Agent"] == '"https://ov.example"'
    assert headers["Signature-Input"].startswith(
        'sig1=("@authority" "signature-agent");created='
    )
    assert signer.verify(headers, "GET", "https://tubex.example/watch/1") is True
    # The path is not covered, so a second page on the same host still verifies.
    assert signer.verify(headers, "GET", "https://tubex.example/watch/2") is True
    # A different host is a different signature.
    assert signer.verify(headers, "GET", "https://other.example/watch/1") is False


def test_a_tampered_signature_or_stale_stamp_is_refused(tmp_path):
    signer = botauth.Signer(botauth.load_key(tmp_path), "https://ov.example")
    headers = signer.headers("GET", "https://tubex.example/", now=1_700_000_000)

    assert signer.verify(headers, "GET", "https://tubex.example/", now=1_700_000_010) is True
    assert signer.verify(headers, "GET", "https://tubex.example/", now=1_800_000_000) is False

    raw = base64.urlsafe_b64decode(headers["Signature"].split(":", 1)[1].rstrip(":") + "==")
    flipped = bytes([raw[0] ^ 0xFF]) + raw[1:]
    forged = dict(headers, Signature="sig1=:" + base64.urlsafe_b64encode(flipped).decode().rstrip("=") + ":")
    assert signer.verify(forged, "GET", "https://tubex.example/", now=1_700_000_010) is False


def test_unsigned_schemes_are_left_alone(tmp_path):
    signer = botauth.Signer(botauth.load_key(tmp_path), "https://ov.example")

    assert signer.headers("GET", "http://plain.example/") == {}


def test_directory_is_a_jwks_with_the_signing_key(tmp_path):
    signer = botauth.Signer(botauth.load_key(tmp_path), "https://ov.example")
    keys = signer.directory()["keys"]

    assert len(keys) == 1
    assert keys[0]["kty"] == "OKP" and keys[0]["crv"] == "Ed25519"
    assert keys[0]["kid"] == signer.kid
    assert len(base64.urlsafe_b64decode(keys[0]["x"] + "==")) == 32


def test_signer_needs_an_https_public_base(state):
    state.settings.set_many({"bot_auth_enabled": True, "public_base_url": ""})
    assert botauth.Signer.from_settings(state.settings) is None

    state.settings.set_many({"public_base_url": "http://plain.example", "bot_key_dir": str(state.home)})
    assert botauth.Signer.from_settings(state.settings) is None

    state.settings.set_many({"public_base_url": "https://ov.example"})
    signer = botauth.Signer.from_settings(state.settings)
    assert signer is not None and signer.agent == "https://ov.example"


def test_the_session_signs_every_request_and_the_directory_answers(client, admin):
    state = admin.app.state.ov
    state.settings.set_many(
        {"public_base_url": "https://ov.example", "bot_auth_enabled": True, "bot_key_dir": str(state.home)}
    )

    sess = http.session(state.settings)
    assert isinstance(sess, botauth.SignedSession)
    headers = sess._signer.headers("GET", "https://tubex.example/a")
    assert sess._signer.verify(headers, "GET", "https://tubex.example/a") is True

    public = client.get(botauth.DIRECTORY_PATH)
    assert public.status_code == 200
    assert public.json()["keys"][0]["kid"] == sess._signer.kid

    report = client.get("/api/bot-auth").json()
    assert report["enabled"] is True and report["directory"].endswith(botauth.DIRECTORY_PATH)


def test_directory_is_404_when_signing_is_off(client, admin):
    state = admin.app.state.ov
    state.settings.set_many({"bot_auth_enabled": False})

    assert client.get(botauth.DIRECTORY_PATH).status_code == 404
    assert client.get("/api/bot-auth").json()["enabled"] is False
