"""
OIDC JWT validation via OIDC discovery + JWKS.
Tokens are standard RS256-signed JWTs. Works with any OIDC-compliant provider
(Zitadel, Keycloak, Auth0, Okta, etc.).
"""

import asyncio
import logging
import time
from typing import Any

import httpx
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKSet
from jwt.exceptions import InvalidTokenError

from app.config import settings

logger = logging.getLogger(__name__)
security = HTTPBearer()
_optional_security = HTTPBearer(auto_error=False)

_discovery_cache: dict | None = None
_jwks_cache: dict | None = None
# time.monotonic() of the last refetch attempt caused by an unknown kid
_jwks_refetched_at: float | None = None
_JWKS_REFETCH_COOLDOWN_S = 60.0
# Cache display names by sub so we only hit UserInfo once per process lifetime
_display_name_cache: dict[str, str] = {}

_discovery_lock = asyncio.Lock()
_jwks_lock = asyncio.Lock()
_display_name_lock = asyncio.Lock()


async def _get_discovery() -> dict:
    global _discovery_cache
    if _discovery_cache is not None:
        return _discovery_cache
    async with _discovery_lock:
        if _discovery_cache is not None:
            return _discovery_cache
        url = f"{settings.oidc_issuer}/.well-known/openid-configuration"
        logger.info("Fetching OIDC discovery document from %s", url)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                discovery = resp.json()
            # Never cache an unusable document: it would outlive the outage
            jwks_uri = httpx.URL(discovery["jwks_uri"])
            if jwks_uri.scheme not in ("http", "https") or not jwks_uri.host:
                raise ValueError(f"jwks_uri is not an absolute URL: {jwks_uri}")
            _discovery_cache = discovery
            logger.info("OIDC discovery document fetched successfully")
        except httpx.ConnectTimeout:
            logger.error(
                "Timeout connecting to OIDC provider at %s"
                " — is OIDC_ISSUER reachable from the container?",
                url,
            )
            raise
        except httpx.HTTPStatusError as exc:
            logger.error(
                "OIDC discovery returned HTTP %s: %s",
                exc.response.status_code,
                url,
            )
            raise
        except Exception as exc:
            logger.error("Failed to fetch OIDC discovery from %s: %s", url, exc)
            raise
    return _discovery_cache


def _can_verify_rs256(jwk: dict) -> bool:
    """A JWKS may also publish encryption keys and keys of other types."""
    return (
        jwk.get("kty") == "RSA"
        and jwk.get("use") in (None, "sig")
        and jwk.get("alg") in (None, "RS256")
        and (jwk.get("key_ops") is None or "verify" in jwk["key_ops"])
    )


async def _fetch_jwks() -> dict:
    """
    Download the JWKS and return its RS256 verification keys. Raises, without
    caching anything, if there are none.
    """
    discovery = await _get_discovery()
    jwks_uri = discovery["jwks_uri"]
    logger.info("Fetching JWKS from %s", jwks_uri)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            jwks_resp = await client.get(jwks_uri)
            jwks_resp.raise_for_status()
            keys = jwks_resp.json()["keys"]
        jwks = {"keys": [key for key in keys if _can_verify_rs256(key)]}
        PyJWKSet.from_dict(jwks)  # raises if no key is usable
        logger.info("JWKS fetched (%d keys)", len(jwks["keys"]))
    except Exception as exc:
        logger.error("Failed to fetch JWKS from %s: %s", jwks_uri, exc)
        raise
    return jwks


async def _get_jwks() -> dict:
    global _jwks_cache
    if _jwks_cache is not None:
        return _jwks_cache
    async with _jwks_lock:
        if _jwks_cache is not None:
            return _jwks_cache
        _jwks_cache = await _fetch_jwks()
    return _jwks_cache


async def _refetch_jwks(stale: dict) -> dict:
    """
    Refetch the JWKS after a kid was not found in stale (signing key rotation).
    Runs at most once per cooldown, successful or not, so that tokens with random
    kids cannot flood the provider. Returns the old keys if nothing was fetched.
    """
    global _jwks_cache, _jwks_refetched_at
    async with _jwks_lock:
        if _jwks_cache is not None and _jwks_cache is not stale:
            return _jwks_cache  # a concurrent request already refetched
        now = time.monotonic()
        if (
            _jwks_refetched_at is not None
            and now - _jwks_refetched_at < _JWKS_REFETCH_COOLDOWN_S
        ):
            return stale
        _jwks_refetched_at = now
        try:
            _jwks_cache = await _fetch_jwks()
        except Exception as exc:
            logger.warning("JWKS refetch failed, keeping the old keys: %s", exc)
            return stale
        return _jwks_cache


async def get_display_name(token: str, payload: dict) -> str:
    """
    Return a human-readable name for the authenticated user.
    Tries JWT claims first; if absent, calls the UserInfo endpoint
    (cached by sub).
    """
    sub = payload["sub"]

    # 1. Try claims already present in the JWT
    name = (
        payload.get("preferred_username") or payload.get("name") or payload.get("email")
    )
    if name:
        return name

    # 2. Try the in-process cache
    if sub in _display_name_cache:
        return _display_name_cache[sub]

    # 3. Call the UserInfo endpoint with the bearer token
    async with _display_name_lock:
        if sub in _display_name_cache:
            return _display_name_cache[sub]
        try:
            discovery = await _get_discovery()
            userinfo_url = discovery["userinfo_endpoint"]
            logger.debug("Fetching UserInfo for sub=%s", sub)
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    userinfo_url,
                    headers={"Authorization": f"Bearer {token}"},
                )
                resp.raise_for_status()
                info = resp.json()
            name = (
                info.get("preferred_username")
                or info.get("name")
                or info.get("email")
                or sub
            )
        except Exception as exc:
            logger.warning("UserInfo lookup failed for sub=%s: %s", sub, exc)
            name = sub

        _display_name_cache[sub] = name
    return name


async def validate_token(token: str) -> dict[str, Any]:
    """
    Validate a JWT and return the decoded payload.
    Raises HTTP 401 on any validation failure, or 503 if no signing keys could be
    obtained yet, since the token may well be valid.
    """
    try:
        jwks_dict = await _get_jwks()
    except Exception as exc:
        # _get_discovery / _fetch_jwks have already logged the cause
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity provider unavailable, please try again later",
        ) from exc

    try:
        jwks_set = PyJWKSet.from_dict(jwks_dict)

        # Select the signing key via the kid header (standard in OIDC RS256 tokens)
        unverified_header = jwt.get_unverified_header(token)
        kid = unverified_header.get("kid")
        if kid:
            if kid not in {key.key_id for key in jwks_set.keys}:
                jwks_set = PyJWKSet.from_dict(await _refetch_jwks(jwks_dict))
        signing_key = next(
            (key.key for key in jwks_set.keys if not kid or key.key_id == kid), None
        )
        if signing_key is None:
            raise InvalidTokenError(f"no RS256 signing key for kid={kid}")

        decode_options: dict[str, Any] = {}
        decode_kwargs: dict[str, Any] = {
            "algorithms": ["RS256"],
            "issuer": settings.oidc_issuer,
        }
        if settings.oidc_audience:
            decode_kwargs["audience"] = settings.oidc_audience
        else:
            # Some providers (e.g. Zitadel) put a project resource ID in aud
            # rather than the OAuth client ID — skip verification in that case.
            decode_options["verify_aud"] = False
        if decode_options:
            decode_kwargs["options"] = decode_options

        payload = jwt.decode(token, signing_key, **decode_kwargs)
        if not payload.get("sub"):
            raise InvalidTokenError("missing or empty sub claim")
        # Stash the raw token so callers can use it for UserInfo lookups
        payload["_access_token"] = token
        logger.debug("JWT validated for sub=%s", payload["sub"])
        return payload
    except InvalidTokenError as exc:
        logger.warning("JWT validation failed (%s): %s", type(exc).__name__, exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict[str, Any]:
    return await validate_token(credentials.credentials)


async def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_security),
) -> dict[str, Any] | None:
    """
    Returns the authenticated user, or None for unauthenticated requests when
    PUBLIC_ACCESS is enabled. Raises 401 when PUBLIC_ACCESS is disabled, and 503
    in both cases if the token could not be checked.
    """
    if credentials is None:
        if settings.public_access:
            return None
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    try:
        return await validate_token(credentials.credentials)
    except HTTPException as exc:
        if settings.public_access and exc.status_code == status.HTTP_401_UNAUTHORIZED:
            return None
        raise
