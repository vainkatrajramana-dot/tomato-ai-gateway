from __future__ import annotations

import hashlib
import secrets
from typing import Tuple


def generate_api_key() -> Tuple[str, str, str]:
    """Generate a new per-team gateway key.

    Returns (plaintext_key, sha256_hash, short_prefix).
    Show plaintext_key to the user once; store only sha256_hash in the database.
    """
    raw = "tmt_" + secrets.token_urlsafe(24)
    return raw, hash_api_key(raw), raw[:12]


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
