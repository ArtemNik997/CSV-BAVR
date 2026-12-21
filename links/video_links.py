"""Opaque share tokens for company videos (HMAC-SHA256 of the company id)."""

import hashlib
import hmac
import os
import math

MIN_VIEW_SECONDS = 5  # only views longer than this are stored
MAX_VIEW_SECONDS = 24 * 3600  # absurd values are clamped to one day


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


class ProgressError(ValueError):
    """The /watch_progress body is not usable."""


def parse_progress(payload):
    """Return (token, seconds) from a decoded JSON body, or raise ProgressError."""
    if not isinstance(payload, dict):
        raise ProgressError("JSON object expected")

    token = payload.get("token")
    if not isinstance(token, str) or not token.strip():
        raise ProgressError("token is required")

    seconds = payload.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ProgressError("seconds must be a number")
    try:
        value = float(seconds)
    except OverflowError:
        raise ProgressError("seconds is out of range")
    if not math.isfinite(value) or value < 0:
        raise ProgressError("seconds must be a finite, non-negative number")

    return token.strip(), min(value, MAX_VIEW_SECONDS)
