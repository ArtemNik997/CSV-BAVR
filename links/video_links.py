"""Opaque share tokens for company videos (HMAC-SHA256 of the company id)."""

import hashlib
import hmac
import os


def get_secret() -> str:
    secret = os.environ.get("VIDEO_LINK_SECRET", "").strip()
    if not secret:
        raise RuntimeError("VIDEO_LINK_SECRET is not set")
    return secret


def make_token(company_id: int, secret: str | None = None) -> str:
    """64-char hex token. Same id + same secret always gives the same token."""
    key = (secret or get_secret()).encode("utf-8")
    message = str(int(company_id)).encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()
