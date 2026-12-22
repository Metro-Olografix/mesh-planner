"""
Server-side coordinate fuzzing for public (unauthenticated) API responses.

The offset is keyed with settings.privacy_secret, so it can only be computed on
the server. It is unrelated to the cosmetic fuzzing in the frontend.
"""

import hashlib
import hmac

from app.config import settings

MIN_SECRET_LENGTH = 32
_MAX_OFFSET_DEG = 0.005


def check_privacy_secret() -> None:
    """Raise if public access is enabled without a strong PRIVACY_SECRET."""
    if settings.public_access and len(settings.privacy_secret) < MIN_SECRET_LENGTH:
        raise RuntimeError(
            "PUBLIC_ACCESS=true requires PRIVACY_SECRET to be a random string of"
            f" at least {MIN_SECRET_LENGTH} characters"
            " (generate one with: openssl rand -hex 32)"
        )


def _offset(raw: bytes) -> float:
    """Map 8 bytes uniformly to [-_MAX_OFFSET_DEG, +_MAX_OFFSET_DEG]."""
    fraction = int.from_bytes(raw) / (2**64 - 1)
    return (2 * fraction - 1) * _MAX_OFFSET_DEG


def fuzz_coords(lat: float, lon: float, node_id: str) -> tuple[float, float]:
    """
    Apply a ±0.005° offset (~500 m) derived from the node ID and the secret.
    The offset is stable for a given ID so markers don't jump around.
    """
    if not settings.privacy_secret:
        raise RuntimeError("PRIVACY_SECRET is not set; refusing to fuzz coordinates")
    digest = hmac.new(
        settings.privacy_secret.encode(), node_id.encode(), hashlib.sha256
    ).digest()
    return lat + _offset(digest[:8]), lon + _offset(digest[8:16])
