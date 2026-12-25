"""Web Bot Auth: tell the hosts we crawl who is asking, with a signature.

Tube sites increasingly answer an anonymous scraper with a challenge page. Web
Bot Auth (draft-meunier-web-bot-auth, built on RFC 9421 HTTP Message Signatures)
is the non-hostile answer: every request carries an Ed25519 signature over the
authority it is sent to, plus a ``Signature-Agent`` header pointing at a JWKS on
our own domain. A host that trusts the key lets the request through; a host that
ignores the headers sees an ordinary request, so nothing breaks.

The private key lives beside the database and never leaves the box; the public
half is published at ``/.well-known/http-message-signatures-directory``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

KEY_FILE = "bot_key.pem"
DIRECTORY_PATH = "/.well-known/http-message-signatures-directory"
LABEL = "sig1"
# Long enough for a slow fetch to land, short enough that a captured signature is
# not reusable tomorrow.
LIFETIME_SECONDS = 300


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def load_key(home: str | Path) -> Ed25519PrivateKey:
    """The signing key, created on first use with owner-only permissions."""
    path = Path(home) / KEY_FILE
    if path.exists():
        return serialization.load_pem_private_key(path.read_bytes(), password=None)
    key = Ed25519PrivateKey.generate()
    path.parent.mkdir(parents=True, exist_ok=True)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    return key


def public_bytes(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )


def key_id(key: Ed25519PrivateKey) -> str:
    """RFC 7638-style thumbprint: stable for the key, safe to publish."""
    return _b64(hashlib.sha256(public_bytes(key)).digest()[:16])


def jwk(key: Ed25519PrivateKey) -> dict[str, Any]:
    return {
        "kty": "OKP",
        "crv": "Ed25519",
        "x": _b64(public_bytes(key)),
        "kid": key_id(key),
        "use": "sig",
        "alg": "Ed25519",
    }


def directory(key: Ed25519PrivateKey) -> dict[str, Any]:
    """The JWKS a verifier fetches from the Signature-Agent URL."""
    return {"keys": [jwk(key)]}


def signature_base(method: str, url: str, agent: str, created: int, kid: str) -> str:
    """The exact string signed: covered fields, then the parameters.

    Only ``@authority`` and ``signature-agent`` are covered, which is what the
    draft requires: a signature stays valid across the path and query, so a host
    can reuse one for a whole crawl of its own site.
    """
    authority = urlsplit(url).netloc
    return (
        f'"@authority": {authority}\n'
        f'"signature-agent": "{agent}"\n'
        f'"@signature-params": ("@authority" "signature-agent");created={created};'
        f'keyid="{kid}";alg="ed25519"'
    )


class Signer:
    """Signs outgoing requests for one public identity."""

    def __init__(self, key: Ed25519PrivateKey, agent: str, *, lifetime: int = LIFETIME_SECONDS):
        self.key = key
        self.agent = agent.rstrip("/")
        self.lifetime = lifetime
        self.kid = key_id(key)

    @classmethod
    def from_settings(cls, settings) -> "Signer | None":
        """A signer for this install, or None when Web Bot Auth is off.

        Without a public base URL there is nowhere to publish the key, so a host
        could not verify the signature and sending one would only add noise.
        """
        if not settings.bool("bot_auth_enabled"):
            return None
        agent = settings.str("public_base_url").strip().rstrip("/")
        if not agent.startswith("https://"):
            return None
        home = settings.str("bot_key_dir").strip()
        if not home:
            from .config import home_dir

            home = home_dir()
        try:
            return cls(load_key(home), agent)
        except OSError:
            return None

    def headers(self, method: str, url: str, *, now: float | None = None) -> dict[str, str]:
        if not url.startswith("https://"):
            return {}
        created = int(now if now is not None else time.time())
        base = signature_base(method, url, self.agent, created, self.kid)
        signature = _b64(self.key.sign(base.encode()))
        return {
            "Signature-Agent": f'"{self.agent}"',
            "Signature-Input": (
                f'{LABEL}=("@authority" "signature-agent");created={created};'
                f'keyid="{self.kid}";alg="ed25519"'
            ),
            "Signature": f"{LABEL}=:{signature}:",
        }

    def directory(self) -> dict[str, Any]:
        return directory(self.key)

    def verify(self, headers: dict[str, str], method: str, url: str, *, now: float | None = None) -> bool:
        """Check our own headers: used by the probe and by the tests."""
        try:
            params = headers["Signature-Input"]
            created = int(params.split("created=")[1].split(";")[0])
            signature = headers["Signature"].split(":", 1)[1].rstrip(":")
            agent = headers["Signature-Agent"].strip('"')
        except (KeyError, IndexError, ValueError):
            return False
        current = int(now if now is not None else time.time())
        if abs(current - created) > self.lifetime * 2:
            return False
        base = signature_base(method, url, agent, created, self.kid)
        try:
            self.key.public_key().verify(base64.urlsafe_b64decode(signature + "=="), base.encode())
        except Exception:
            return False
        return True


class SignedSession:
    """Signs every request before handing it to the real session.

    The signature covers the authority, so it must be computed per request; a
    pre-signed session header would be wrong for the next host.
    """

    def __init__(self, inner, signer: Signer):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_signer", signer)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._inner, name, value)

    def request(self, method: str, url: str, **kwargs):
        headers = dict(kwargs.pop("headers", None) or {})
        for key, value in self._signer.headers(method.upper(), url).items():
            headers.setdefault(key, value)
        return self._inner.request(method, url, headers=headers, **kwargs)

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def head(self, url: str, **kwargs):
        return self.request("HEAD", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def close(self) -> None:
        self._inner.close()

    def __enter__(self) -> "SignedSession":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def wrap(sess, settings):
    """A signing session when the install has an identity, else the session."""
    signer = Signer.from_settings(settings)
    if signer is None:
        return sess
    return SignedSession(sess, signer)


def status(settings) -> dict[str, Any]:
    """What the dashboard shows: are we announcing ourselves, and with which key."""
    signer = Signer.from_settings(settings)
    if signer is None:
        return {
            "enabled": False,
            "reason": "bot_auth_enabled is off or public_base_url is not https",
        }
    return {
        "enabled": True,
        "agent": signer.agent,
        "keyid": signer.kid,
        "directory": f"{signer.agent}{DIRECTORY_PATH}",
        "jwks": signer.directory(),
        "sample": signer.headers("GET", f"{signer.agent}/").get("Signature-Input", ""),
    }
