"""Tests for JWKS caching and signing key rotation."""

from __future__ import annotations

import asyncio
import json

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from jwt.algorithms import RSAAlgorithm

from app import auth

pytestmark = pytest.mark.asyncio
ISSUER = "https://idp.test"
KEYS = {
    kid: rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for kid in ("old", "new")
}


def token(kid: str, signer: str = "old") -> str:
    return jwt.encode(
        {"sub": "alice", "iss": ISSUER},
        KEYS[signer],
        algorithm="RS256",
        headers={"kid": kid},
    )


class Provider:
    """Fake identity provider that counts JWKS requests."""

    def __init__(self):
        self.fetches = 0
        self.now = 1000.0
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
    monkeypatch.setattr(auth, "_discovery_cache", {"jwks_uri": f"{ISSUER}/jwks"})
    monkeypatch.setattr(auth, "_jwks_cache", None)
    monkeypatch.setattr(auth, "_jwks_refetched_at", None, raising=False)
    monkeypatch.setattr(auth, "_jwks_lock", asyncio.Lock())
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


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"keys": []}),
        httpx.Response(200, json=["unexpected"]),
    ],
)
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
