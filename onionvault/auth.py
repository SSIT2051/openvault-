"""Admin auth: PBKDF2 password hashes and HMAC-signed session cookies."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path
from typing import Any

ITERATIONS = 260_000
COOKIE = "ov_session"


def hash_password(password: str, *, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if not stored:
        return False
    try:
        algorithm, iterations, salt, expected = stored.split("$", 3)
    except ValueError:
        return False
    if algorithm != "pbkdf2_sha256":
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iterations))
    return hmac.compare_digest(digest.hex(), expected)


class Auth:
    def __init__(self, db, settings, home: str | Path | None = None):
        self.db = db
        self.settings = settings
        self.home = Path(home) if home else None
        self._failures: dict[str, list[float]] = {}

    # ------------------------------------------------------------------ setup

    def secret(self) -> str:
        secret = self.settings.str("auth_secret")
        if not secret:
            secret = secrets.token_hex(32)
            self.settings.set("auth_secret", secret)
        return secret

    def password_set(self) -> bool:
        return bool(self.settings.str("auth_password_hash"))

    def set_password(self, password: str) -> None:
        if len(password) < 6:
            raise ValueError("password must be at least 6 characters")
        self.settings.set("auth_password_hash", hash_password(password))
        self.secret()

    def bootstrap_from_env(self) -> bool:
        """Allow OV_ADMIN_PASSWORD to seed the first password (deploy convenience)."""
        if self.password_set():
            return False
        password = os.environ.get("OV_ADMIN_PASSWORD", "")
        if not password:
            return False
        self.set_password(password)
        return True

    def ensure_password(self) -> str:
        """Generate a first password when none exists and nothing came from the env."""
        if self.password_set():
            return ""
        password = secrets.token_urlsafe(12)
        self.set_password(password)
        if self.home:
            target = self.home / "admin_password.txt"
            target.write_text(f"{self.username()}: {password}\n")
            target.chmod(0o600)
        return password

    def username(self) -> str:
        return self.settings.str("auth_username") or "admin"

    # ------------------------------------------------------------- lockout

    def _window(self) -> int:
        return max(1, self.settings.int("login_lockout_minutes")) * 60

    def locked_for(self, key: str) -> int:
        """Seconds still to wait for this key, zero when it may try again.

        The dashboard answers on a public Worker URL and the login form is the
        only door, so a password may not be guessed at whatever rate the box can
        hash: five misses inside the window lock the key out.
        """
        if not key:
            return 0
        now = time.time()
        window = self._window()
        hits = [stamp for stamp in self._failures.get(key, []) if now - stamp < window]
        if hits:
            self._failures[key] = hits
        else:
            self._failures.pop(key, None)
        if len(hits) < max(1, self.settings.int("login_max_failures")):
            return 0
        return int(window - (now - hits[0])) + 1

    def note_failure(self, *keys: str) -> None:
        now = time.time()
        for key in keys:
            if key:
                self._failures.setdefault(key, []).append(now)

    def note_success(self, *keys: str) -> None:
        for key in keys:
            self._failures.pop(key, None)

    # ----------------------------------------------------------------- verify

    def check(self, username: str, password: str) -> bool:
        if not self.password_set():
            return False
        if not hmac.compare_digest((username or "").strip(), self.username()):
            return False
        return verify_password(password, self.settings.str("auth_password_hash"))

    # ---------------------------------------------------------------- cookies

    def issue(self, username: str | None = None) -> str:
        name = username or self.username()
        expires = int(time.time()) + max(3600, self.settings.int("session_hours") * 3600)
        payload = f"{name}.{expires}"
        signature = hmac.new(self.secret().encode(), payload.encode(), hashlib.sha256).hexdigest()
        return base64.urlsafe_b64encode(f"{payload}.{signature}".encode()).decode()

    def verify(self, token: str | None) -> str | None:
        if not token:
            return None
        try:
            raw = base64.urlsafe_b64decode(token.encode()).decode()
            name, expires, signature = raw.rsplit(".", 2)
            expected = hmac.new(
                self.secret().encode(), f"{name}.{expires}".encode(), hashlib.sha256
            ).hexdigest()
        except (ValueError, UnicodeDecodeError, base64.binascii.Error):
            return None
        if not hmac.compare_digest(signature, expected):
            return None
        try:
            if int(expires) < int(time.time()):
                return None
        except ValueError:
            return None
        return name


def cookie_header(token: str, *, max_age: int) -> str:
    return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"


def worker_token(home_path: str | None = None) -> str:
    """Shared secret for remote worker calls (env, file, or generated once)."""
    token = os.environ.get("OV_WORKER_TOKEN", "").strip()
    if token:
        return token
    candidates = [os.environ.get("OV_WORKER_TOKEN_FILE", "")]
    if home_path:
        candidates.append(os.path.join(home_path, "worker_token"))
    for path in candidates:
        if path and os.path.exists(path):
            value = open(path).read().strip()
            if value:
                return value
    generated = secrets.token_hex(32)
    if home_path:
        path = os.path.join(home_path, "worker_token")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(generated)
        os.chmod(path, 0o600)
    return generated


def require_worker_token(provided: str, expected: str) -> bool:
    return bool(provided) and hmac.compare_digest(provided, expected)


def sanitize_settings(values: dict[str, Any]) -> dict[str, Any]:
    """Drop masked secret placeholders coming back from the dashboard."""
    return {key: value for key, value in values.items() if value != "***"}
