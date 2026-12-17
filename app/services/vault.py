"""Secure credential vault for AI provider API keys.

Credentials are encrypted at rest with AES-256-GCM using a master key that lives
outside the SQLite database. The master key is read from OMNIVIEW_MASTER_KEY
(environment variable) or, as a convenience, from ``<data_dir>/master.key``.
If neither exists, a new key is generated and stored in that file (with a
warning). If the key is present but invalid, credential operations are blocked
and a clear error is raised.
"""
from __future__ import annotations

import base64
import os
import secrets
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .. import db

KEY_ENV = "OMNIVIEW_MASTER_KEY"
KEY_FILE = db.DATA_DIR / "master.key"


class MasterKeyError(RuntimeError):
    """Raised when the master key is missing or invalid."""


def _load_or_create_master_key() -> bytes:
    raw = os.environ.get(KEY_ENV, "").strip()
    if raw:
        try:
            key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        except Exception as exc:  # noqa: BLE001
            raise MasterKeyError(
                f"{KEY_ENV} is not valid base64. Set it to 32 url-safe base64 bytes."
            ) from exc
        if len(key) != 32:
            raise MasterKeyError(
                f"{KEY_ENV} must decode to 32 bytes (got {len(key)}). "
                "Generate one with: python -c \"import secrets,base64;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())\""
            )
        return key
    # file-based key
    if KEY_FILE.exists():
        try:
            text = KEY_FILE.read_text(encoding="utf-8").strip()
            key = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        except Exception as exc:  # noqa: BLE001
            raise MasterKeyError(f"Master key file {KEY_FILE} is invalid: {exc}") from exc
        if len(key) != 32:
            raise MasterKeyError(f"Master key file {KEY_FILE} has wrong length.")
        return key
    # generate
    key = secrets.token_bytes(32)
    KEY_FILE.write_text(base64.urlsafe_b64encode(key).decode("ascii"), encoding="utf-8")
    try:
        os.chmod(KEY_FILE, 0o600)
    except OSError:
        pass
    return key


def master_key() -> bytes:
    return _load_or_create_master_key()


def is_available() -> bool:
    try:
        master_key()
        return True
    except MasterKeyError:
        return False


def encrypt(plaintext: str) -> tuple[str, str]:
    """Return (ciphertext_b64, nonce_b64)."""
    key = master_key()
    nonce = secrets.token_bytes(12)
    aes = AESGCM(key)
    ct = aes.encrypt(nonce, plaintext.encode("utf-8"), b"omniview-ai-credential")
    return base64.b64encode(ct).decode("ascii"), base64.b64encode(nonce).decode("ascii")


def decrypt(ciphertext_b64: str, nonce_b64: str) -> str:
    key = master_key()
    try:
        ct = base64.b64decode(ciphertext_b64)
        nonce = base64.b64decode(nonce_b64)
    except Exception as exc:  # noqa: BLE001
        raise MasterKeyError("Stored credential is corrupt.") from exc
    aes = AESGCM(key)
    try:
        pt = aes.decrypt(nonce, ct, b"omniview-ai-credential")
    except InvalidTag as exc:
        raise MasterKeyError("Could not decrypt credential: master key may have changed.") from exc
    return pt.decode("utf-8")


def mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "•" * len(value)
    return "•" * (len(value) - 4) + value[-4:]