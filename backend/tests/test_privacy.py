"""Public coordinates must be fuzzed with a key only the server knows."""

from __future__ import annotations

import uuid

import pytest

from app.config import settings
from app.main import app, lifespan
from app.utils.privacy import fuzz_coords

LAT, LON = 42.35, 14.40


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setattr(settings, "privacy_secret", "s" * 32)


def _djb2_offsets(node_id: str) -> tuple[float, float]:
    """Offsets of the former unkeyed algorithm, computable from the public ID."""
    h = 5381
    for c in node_id:
        h = (h * 33 + ord(c)) & 0xFFFFFFFF
    return (
        (h & 0xFFFF) / 0xFFFF * 0.01 - 0.005,
        (h >> 16) / 0xFFFF * 0.01 - 0.005,
    )


def test_offsets_are_stable_bounded_and_independent():
    offsets = []
    for i in range(500):
        node_id = str(uuid.UUID(int=i))
        lat, lon = fuzz_coords(LAT, LON, node_id)
        assert (lat, lon) == fuzz_coords(LAT, LON, node_id)
        offsets.append((lat - LAT, lon - LON))
    for axis in zip(*offsets):
        assert all(abs(o) <= 0.005 + 1e-9 for o in axis)
        # The whole range is used, on both sides
        assert min(axis) < -0.004 and max(axis) > 0.004
    assert all(abs(a - b) > 1e-12 for a, b in offsets)


def test_offset_depends_only_on_node_id():
    lat_a, lon_a = fuzz_coords(LAT, LON, "node")
    lat_b, lon_b = fuzz_coords(LAT + 1, LON + 1, "node")
    assert lat_b - lat_a == pytest.approx(1)
    assert lon_b - lon_a == pytest.approx(1)


def test_offset_depends_on_secret(monkeypatch):
    before = fuzz_coords(LAT, LON, "node")
    monkeypatch.setattr(settings, "privacy_secret", "t" * 32)
    assert fuzz_coords(LAT, LON, "node") != before


def test_empty_secret_raises(monkeypatch):
    monkeypatch.setattr(settings, "privacy_secret", "")
    with pytest.raises(RuntimeError, match="PRIVACY_SECRET"):
        fuzz_coords(LAT, LON, "node")


@pytest.mark.asyncio
async def test_public_api_position_is_not_recoverable_from_the_id(client, node_payload):
    recovered = 0
    for _ in range(20):
        resp = await client.post("/api/nodes/", json=node_payload(lat=LAT, lon=LON))
        assert resp.status_code == 201
    client.user = None
    nodes = (await client.get("/api/nodes/")).json()
    assert len(nodes) == 20
    for node in nodes:
        assert (node["lat"], node["lon"]) != (LAT, LON)
        single = (await client.get(f"/api/nodes/{node['id']}")).json()
        assert (single["lat"], single["lon"]) == (node["lat"], node["lon"])
        d_lat, d_lon = _djb2_offsets(node["id"])
        recovered += (
            abs(node["lat"] - d_lat - LAT) < 1e-6
            and abs(node["lon"] - d_lon - LON) < 1e-6
        )
    assert recovered == 0


@pytest.fixture
def startup(monkeypatch):
    """Stub the slow startup steps and record whether migrations ran."""
    ran = []

    async def seed(db):
        pass

    async def reset():
        pass

    monkeypatch.setattr("app.main.command.upgrade", lambda *a: ran.append("migrate"))
    monkeypatch.setattr("app.main.seed_hardware", seed)
    monkeypatch.setattr("app.main.coverage.reset_interrupted_runs", reset)
    return ran


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "x" * 31])
async def test_startup_fails_without_strong_secret(monkeypatch, startup, value):
    monkeypatch.setattr(settings, "public_access", True)
    monkeypatch.setattr(settings, "privacy_secret", value)
    with pytest.raises(RuntimeError, match="PRIVACY_SECRET"):
        async with lifespan(app):
            pass
    assert startup == []


@pytest.mark.asyncio
@pytest.mark.parametrize("public, value", [(True, "x" * 32), (False, "")])
async def test_startup_succeeds(monkeypatch, startup, public, value):
    monkeypatch.setattr(settings, "public_access", public)
    monkeypatch.setattr(settings, "privacy_secret", value)
    async with lifespan(app):
        assert startup == ["migrate"]
