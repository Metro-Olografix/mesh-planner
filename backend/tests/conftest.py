"""Fixtures for API tests: the real app on in-memory SQLite, SPLAT! never runs."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# The routers build Splat() at import time, which requires executable binaries.
_splat_dir = tempfile.TemporaryDirectory()
for _name in ("splat", "splat-hd", "srtm2sdf", "srtm2sdf-hd"):
    _binary = Path(_splat_dir.name) / _name
    _binary.write_text("#!/bin/sh\nexit 1\n")
    _binary.chmod(0o755)
os.environ["SPLAT_PATH"] = _splat_dir.name
os.environ["TILE_CACHE_DIR"] = str(Path(_splat_dir.name) / "tiles")

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import app.models  # noqa: E402, F401 — registers models with Base.metadata
from app.auth import get_current_user, get_optional_user  # noqa: E402
from app.database import Base, get_db  # noqa: E402
from app.main import app as fastapi_app  # noqa: E402
from app.models.hardware_profile import HardwareProfile  # noqa: E402


@pytest_asyncio.fixture
async def session_factory(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    # Background tasks open their own session instead of using get_db
    monkeypatch.setattr("app.api.coverage.AsyncSessionLocal", factory)
    async with factory() as db:
        db.add_all(
            HardwareProfile(
                id=hw_id,
                name=hw_id,
                manufacturer="test",
                tx_power_dbm=20.0,
                frequency_mhz=869.525,
                rx_sensitivity_dbm=sensitivity,
                default_antenna_gain_dbi=2.0,
            )
            for hw_id, sensitivity in (("hw-120", -120.0), ("hw-137", -137.0))
        )
        await db.commit()
    yield factory
    await engine.dispose()


@pytest.fixture
def splat_stub(monkeypatch):
    """Replaces the SPLAT! run; tests may set .side_effect or .return_value."""
    from unittest.mock import MagicMock

    stub = MagicMock(return_value=b"geotiff")
    monkeypatch.setattr("app.api.coverage._splat.coverage_prediction", stub)
    monkeypatch.setattr("app.api.try_coverage._splat.coverage_prediction", stub)
    return stub


@pytest_asyncio.fixture
async def client(session_factory, splat_stub):
    """HTTP client. Set client.user to a sub ("alice"), or None for anonymous.

    Anonymous requests behave as with PUBLIC_ACCESS=true on optional-auth routes.
    """
    from fastapi import HTTPException

    async def override_db():
        async with session_factory() as db:
            yield db

    def claims():
        if http.user is None:
            return None
        return {
            "sub": http.user,
            "preferred_username": http.user,
            "_access_token": "test",
        }

    def required_user():
        user = claims()
        if user is None:
            raise HTTPException(401, "Authentication required")
        return user

    fastapi_app.dependency_overrides[get_db] = override_db
    fastapi_app.dependency_overrides[get_current_user] = required_user
    fastapi_app.dependency_overrides[get_optional_user] = claims
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        http.user = "alice"
        yield http
    fastapi_app.dependency_overrides.clear()


@pytest.fixture
def node_payload():
    """Build a valid POST /api/nodes/ body; keyword arguments override fields."""

    def build(**overrides) -> dict:
        return {
            "name": "Node",
            "lat": 42.35,
            "lon": 14.40,
            "height_m": 5.0,
            "hardware_id": "hw-137",
            "environment": "open",
            **overrides,
        }

    return build
