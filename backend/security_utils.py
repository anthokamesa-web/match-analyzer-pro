"""
Fernet-based encryption helper for sensitive user secrets
(currently: Betway username + password).

Key comes from env var `FERNET_KEY` generated via
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""
from __future__ import annotations

import os
from typing import Tuple

from cryptography.fernet import Fernet, InvalidToken


_KEY = os.environ.get("FERNET_KEY", "").strip()
if not _KEY:
    # Fail loudly at import so misconfig is obvious in startup logs
    raise RuntimeError("FERNET_KEY missing from environment — required for credential storage")

_cipher = Fernet(_KEY.encode("utf-8"))


def encrypt_str(plain: str) -> str:
    return _cipher.encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_str(token: str) -> str:
    try:
        return _cipher.decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as e:
        raise ValueError("Failed to decrypt credential — Fernet key mismatch") from e


def encrypt_pair(username: str, password: str) -> Tuple[str, str]:
    return encrypt_str(username), encrypt_str(password)


def decrypt_pair(enc_username: str, enc_password: str) -> Tuple[str, str]:
    return decrypt_str(enc_username), decrypt_str(enc_password)
