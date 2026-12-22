"""Tests for JWKS caching and signing key rotation."""

from __future__ import annotations

import asyncio
import json

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from app import auth

pytestmark = pytest.mark.asyncio
ISSUER = "https://idp.test"
KEYS = {
    kid: rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for kid in ("old", "new")
}


def token(kid: str | None, signer: str = "old") -> str:
    return jwt.encode(
        {"sub": "alice", "iss": ISSUER},
        KEYS[signer],
        algorithm="RS256",
        headers={"kid": kid} if kid else None,
    )


def token_with_sub(sub) -> str:
    """Token with an arbitrary sub claim, or without one if sub is None."""
    claims = {"iss": ISSUER} | ({} if sub is None else {"sub": sub})
    return jwt.api_jws.encode(
        json.dumps(claims).encode(), KEYS["old"], "RS256", {"kid": "old"}
    )


class Provider:
    """Fake identity provider that counts JWKS requests."""

    def __init__(self):
        self.fetches = 0
        self.now = 1000.0
        self.discovery = {"jwks_uri": f"{ISSUER}/jwks"}
        self.publish("old")

    def publish(self, *kids: str) -> None:
        jwks = [
            {
                **json.loads(RSAAlgorithm.to_jwk(KEYS[kid].public_key())),
                "kid": kid,
                "use": "sig",
            }
            for kid in kids
        ]
        self.response = httpx.Response(200, json={"keys": jwks})

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=self.discovery)
        assert request.url.path == "/jwks"
        self.fetches += 1
        await asyncio.sleep(0)  # let concurrent requests pile up on the lock
        return httpx.Response(self.response.status_code, content=self.response.content)


@pytest.fixture
def provider(monkeypatch):
    fake = Provider()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(fake.handle), **kw),
    )
    monkeypatch.setattr(auth.settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(auth.settings, "oidc_audience", "")
    monkeypatch.setattr(auth, "_discovery_cache", None)
    monkeypatch.setattr(auth, "_jwks_cache", None)
    monkeypatch.setattr(auth, "_jwks_refetched_at", None, raising=False)
    monkeypatch.setattr(auth, "_jwks_lock", asyncio.Lock())
    monkeypatch.setattr(auth, "_discovery_lock", asyncio.Lock())
    monkeypatch.setattr("time.monotonic", lambda: fake.now)
    return fake


async def assert_rejected(value: str) -> None:
    with pytest.raises(HTTPException) as exc:
        await auth.validate_token(value)
    assert exc.value.status_code == 401


async def test_rotated_key_is_picked_up(provider):
    assert (await auth.validate_token(token("old")))["sub"] == "alice"
    provider.publish("new")
    assert (await auth.validate_token(token("new", "new")))["sub"] == "alice"
    assert provider.fetches == 2
    await assert_rejected(token("old"))  # the retired key is gone


async def test_unknown_kids_refetch_once_per_cooldown(provider):
    await auth.validate_token(token("old"))
    for i in range(5):
        await assert_rejected(token(f"random-{i}"))
    assert provider.fetches == 2
    provider.now += 59
    await assert_rejected(token("random"))
    assert provider.fetches == 2
    provider.now += 2
    await assert_rejected(token("random"))
    assert provider.fetches == 3


async def test_concurrent_requests_share_one_refetch(provider):
    await auth.validate_token(token("old"))
    provider.publish("old", "new")
    results = await asyncio.gather(
        *(auth.validate_token(token("new", "new")) for _ in range(10))
    )
    assert [r["sub"] for r in results] == ["alice"] * 10
    assert provider.fetches == 2


BAD_JWKS = pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"keys": []}),
        httpx.Response(200, json={"keys": [{"kty": "EC", "kid": "ec"}]}),
        httpx.Response(200, json={"keys": [{"kty": "RSA", "key_ops": []}]}),
        httpx.Response(200, json=["unexpected"]),
    ],
)


@BAD_JWKS
async def test_failed_refetch_keeps_old_keys(provider, response):
    await auth.validate_token(token("old"))
    provider.response = response
    await assert_rejected(token("new", "new"))
    await assert_rejected(token("new", "new"))
    assert provider.fetches == 2  # the cooldown applies to failures too
    assert (await auth.validate_token(token("old")))["sub"] == "alice"

    provider.publish("new")
    provider.now += 61
    assert (await auth.validate_token(token("new", "new")))["sub"] == "alice"


async def assert_unavailable_then_recovers(monkeypatch, provider, restore) -> None:
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=token("old")
    )
    # With public access too: a login must not silently turn into a guest view
    for public in (False, True):
        monkeypatch.setattr(auth.settings, "public_access", public)
        with pytest.raises(HTTPException) as exc:
            await auth.get_optional_user(credentials)
        assert exc.value.status_code == 503
        assert "Identity provider unavailable" in exc.value.detail
    restore()
    assert (await auth.get_optional_user(credentials))["sub"] == "alice"


@BAD_JWKS
async def test_unusable_first_jwks_is_503(monkeypatch, provider, response):
    provider.response = response
    await assert_unavailable_then_recovers(
        monkeypatch, provider, lambda: provider.publish("old")
    )


@pytest.mark.parametrize(
    "document",
    [
        {},
        ["unexpected"],
        None,
        *(
            {"jwks_uri": uri}
            for uri in (None, "", 5, "/jwks", "idp.test/jwks", "ftp://idp.test/jwks")
        ),
        {"jwks_uri": "https:///jwks"},
    ],
)
async def test_malformed_discovery_is_503_and_not_cached(
    monkeypatch, provider, document
):
    valid, provider.discovery = provider.discovery, document
    await assert_unavailable_then_recovers(
        monkeypatch, provider, lambda: setattr(provider, "discovery", valid)
    )


def publish_mixed_keys(provider, *, with_signing_key: bool) -> None:
    """Publish an EC key and an RSA encryption key ahead of the signing key."""
    ec_key = ec.generate_private_key(ec.SECP256R1()).public_key()
    provider.publish("new", *(["old"] if with_signing_key else []))
    keys = provider.response.json()["keys"]
    keys[0]["use"] = "enc"
    keys.insert(0, {**json.loads(ECAlgorithm.to_jwk(ec_key)), "kid": "ec"})
    provider.response = httpx.Response(200, json={"keys": keys})


async def test_kid_of_a_non_rsa_key_is_rejected(provider):
    publish_mixed_keys(provider, with_signing_key=True)
    await assert_rejected(token("ec"))
    assert (await auth.validate_token(token("old")))["sub"] == "alice"


async def test_token_without_kid_uses_the_first_rsa_signing_key(provider):
    publish_mixed_keys(provider, with_signing_key=True)
    assert (await auth.validate_token(token(None)))["sub"] == "alice"


async def test_no_signing_key_at_all_is_503(provider):
    publish_mixed_keys(provider, with_signing_key=False)
    with pytest.raises(HTTPException) as exc:
        await auth.validate_token(token(None))
    assert exc.value.status_code == 503


@pytest.mark.parametrize(
    "marks",
    [{"use": "enc"}, {"alg": "RSA-OAEP"}, {"key_ops": ["encrypt"]}, {"key_ops": []}],
)
async def test_kid_of_an_rsa_key_for_another_purpose_is_rejected(provider, marks):
    provider.publish("new", "old")
    keys = provider.response.json()["keys"]
    del keys[0]["use"]
    keys[0].pop("key_ops", None)
    keys[0].update(marks)
    provider.response = httpx.Response(200, json={"keys": keys})
    await assert_rejected(token("new", "new"))
    assert (await auth.validate_token(token("old")))["sub"] == "alice"


@pytest.mark.parametrize("sub", [None, "", 5])
async def test_token_without_usable_sub_is_rejected(provider, sub):
    await assert_rejected(token_with_sub(sub))
