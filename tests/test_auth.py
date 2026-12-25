from __future__ import annotations

import time

import pytest

from onionvault import auth as auth_mod


def test_password_hash_roundtrip():
    stored = auth_mod.hash_password("hunter2")
    assert stored.startswith("pbkdf2_sha256$")
    assert auth_mod.verify_password("hunter2", stored) is True
    assert auth_mod.verify_password("wrong", stored) is False
    assert auth_mod.verify_password("hunter2", "") is False
    assert auth_mod.verify_password("hunter2", "garbage") is False


def test_auth_set_and_check(state):
    guard = auth_mod.Auth(state.db, state.settings)
    assert guard.password_set() is True
    assert guard.check("admin", "secret123") is True
    assert guard.check("Admin ", "secret123") is False
    assert guard.check("admin", "nope") is False
    assert guard.username() == "admin"


def test_auth_rejects_short_password(state):
    guard = auth_mod.Auth(state.db, state.settings)
    with pytest.raises(ValueError):
        guard.set_password("123")


def test_session_cookie_signature(state):
    guard = auth_mod.Auth(state.db, state.settings)
    token = guard.issue("admin")
    assert guard.verify(token) == "admin"
    assert guard.verify(token + "x") is None
    assert guard.verify("") is None


def test_expired_cookie_is_rejected(state):
    guard = auth_mod.Auth(state.db, state.settings)
    state.settings.set("session_hours", -1)
    token = guard.issue("admin")
    payload = token
    # session_hours is clamped to at least one hour on issue, so craft an old stamp
    name = "admin"
    stamp = int(time.time()) - 10
    signature = auth_mod.hmac.new(
        guard.secret().encode(), f"{name}.{stamp}".encode(), auth_mod.hashlib.sha256
    ).hexdigest()
    import base64

    stale = base64.urlsafe_b64encode(f"{name}.{stamp}.{signature}".encode()).decode()
    assert payload
    assert guard.verify(stale) is None


def test_bootstrap_password_from_env(state, monkeypatch):
    state.settings.set("auth_password_hash", "")
    guard = auth_mod.Auth(state.db, state.settings)
    assert guard.bootstrap_from_env() is False
    monkeypatch.setenv("OV_ADMIN_PASSWORD", "from-env")
    assert auth_mod.Auth(state.db, state.settings).bootstrap_from_env() is True
    assert guard.check("admin", "from-env") is True


def test_worker_token_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("OV_WORKER_TOKEN", "env-token")
    assert auth_mod.worker_token(str(tmp_path)) == "env-token"

    monkeypatch.delenv("OV_WORKER_TOKEN")
    token_file = tmp_path / "token"
    token_file.write_text("file-token")
    monkeypatch.setenv("OV_WORKER_TOKEN_FILE", str(token_file))
    assert auth_mod.worker_token(str(tmp_path)) == "file-token"

    monkeypatch.delenv("OV_WORKER_TOKEN_FILE")
    generated = auth_mod.worker_token(str(tmp_path))
    assert len(generated) == 64
    assert (tmp_path / "worker_token").read_text() == generated
    assert oct((tmp_path / "worker_token").stat().st_mode)[-3:] == "600"


def test_require_worker_token():
    assert auth_mod.require_worker_token("abc", "abc") is True
    assert auth_mod.require_worker_token("abc", "abd") is False
    assert auth_mod.require_worker_token("", "abc") is False


def test_sanitize_settings_drops_masks():
    cleaned = auth_mod.sanitize_settings({"a": "***", "b": "value"})
    assert cleaned == {"b": "value"}
