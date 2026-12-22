"""API tests for the public simulation endpoint: client IP and event loop use."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from starlette.requests import Request

from app.api import try_coverage
from app.api.try_coverage import _client_ip, _parse_trusted_proxies
from app.auth import get_optional_user
from app.config import settings
from app.main import app as fastapi_app
from app.services import clutter

BODY = {"lat": 42.35, "lon": 14.4, "hardware_id": "hw-137", "environment": "open"}
TRUSTED = "10.0.0.0/8, 192.0.2.7, 2001:db8::/32"


@pytest.fixture(autouse=True)
def _clean_buckets():
    try_coverage._rate_buckets.clear()
    yield
    try_coverage._rate_buckets.clear()


def _request(peer: str | None, *forwarded: str) -> Request:
    return Request(
        {
            "type": "http",
            "client": (peer, 1234) if peer is not None else None,
            "headers": [(b"x-forwarded-for", f.encode("latin1")) for f in forwarded],
        }
    )


@pytest.mark.parametrize(
    "trusted,peer,forwarded,expected",
    [
        # The header is ignored unless the peer is a trusted proxy
        ("", "10.0.0.1", ["1.1.1.1"], "10.0.0.1"),
        (TRUSTED, "9.9.9.9", ["1.1.1.1"], "9.9.9.9"),
        (TRUSTED, "10.0.0.1", [], "10.0.0.1"),
        (TRUSTED, "10.0.0.1", ["1.1.1.1"], "1.1.1.1"),
        # Right to left: values supplied by the client are never reached
        (TRUSTED, "10.0.0.1", ["6.6.6.6, 1.1.1.1"], "1.1.1.1"),
        (TRUSTED, "10.0.0.1", ["6.6.6.6, 1.1.1.1, 192.0.2.7"], "1.1.1.1"),
        (TRUSTED, "10.0.0.1", ["6.6.6.6", "1.1.1.1, 10.0.0.2"], "1.1.1.1"),
        (TRUSTED, "10.0.0.1", ["10.0.0.3, 10.0.0.2"], "10.0.0.3"),
        # Malformed entries: keep the last known address
        (TRUSTED, "10.0.0.1", ["1.1.1.1, garbage"], "10.0.0.1"),
        (TRUSTED, "10.0.0.1", ["1.1.1.1, \xff\xfe, 10.0.0.2"], "10.0.0.2"),
        (TRUSTED, "10.0.0.1", [""], "10.0.0.1"),
        (TRUSTED, "10.0.0.1", [" , 1.1.1.1, ,"], "1.1.1.1"),
        # Ports, IPv6 and IPv4-mapped addresses
        (TRUSTED, "10.0.0.1", ["1.1.1.1:5555"], "1.1.1.1"),
        (TRUSTED, "2001:db8::1", ["[2606:4700::1]:443"], "2606:4700::1"),
        (TRUSTED, "::ffff:10.0.0.1", ["::ffff:1.1.1.1"], "1.1.1.1"),
        # Peers without an IP address
        (TRUSTED, None, ["1.1.1.1"], "unknown"),
        (TRUSTED, "testclient", ["1.1.1.1"], "testclient"),
    ],
)
def test_client_ip(monkeypatch, trusted, peer, forwarded, expected):
    monkeypatch.setattr(
        try_coverage, "_trusted_proxies", _parse_trusted_proxies(trusted)
    )
    assert _client_ip(_request(peer, *forwarded)) == expected


@pytest.mark.parametrize("value", ["proxy.local", "10.0.0.0/33", "10.0.0.1/8", "*"])
def test_invalid_trusted_proxies_are_rejected(value):
    with pytest.raises(ValueError, match="TRUSTED_PROXIES"):
        _parse_trusted_proxies(f"192.0.2.1, {value}")


def test_invalid_trusted_proxies_stop_startup():
    result = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "TRUSTED_PROXIES": "nonsense"},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "Invalid TRUSTED_PROXIES entry 'nonsense'" in result.stderr


@pytest.mark.asyncio
async def test_rate_limit_ignores_spoofed_header(client):
    for i in range(settings.try_rate_limit_per_hour + 1):
        resp = await client.post(
            "/api/try/simulate", json=BODY, headers={"X-Forwarded-For": f"1.1.1.{i}"}
        )
    assert resp.status_code == 429


@pytest.mark.asyncio
async def test_rate_limit_is_per_client_behind_trusted_proxy(client, monkeypatch):
    monkeypatch.setattr(
        try_coverage, "_trusted_proxies", _parse_trusted_proxies("10.0.0.1")
    )
    transport = httpx.ASGITransport(app=fastapi_app, client=("10.0.0.1", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:

        async def simulate(forwarded: str) -> int:
            headers = {"X-Forwarded-For": forwarded}
            resp = await http.post("/api/try/simulate", json=BODY, headers=headers)
            return resp.status_code

        for i in range(settings.try_rate_limit_per_hour):
            assert await simulate(f"6.6.6.{i}, 1.1.1.1") == 200
        assert await simulate("6.6.6.99, 1.1.1.1") == 429
        assert await simulate("2.2.2.2") == 200


@pytest.mark.asyncio
async def test_clutter_lookup_runs_off_the_event_loop(client, monkeypatch):
    threads = []

    def lookup(*_args):
        threads.append(threading.current_thread())
        return 0.0

    monkeypatch.setattr(try_coverage, "resolve_clutter_height", lookup)
    resp = await client.post("/api/try/simulate", json=BODY)
    assert resp.status_code == 200
    assert len(threads) == 1
    assert threads[0] is not threading.main_thread()


def test_clutter_lookup_is_safe_in_parallel(monkeypatch):
    barrier = threading.Barrier(8)

    def sample(lat, _lon):
        barrier.wait(timeout=5)  # all lookups overlap, so none holds the lock
        return lat

    monkeypatch.setattr(clutter, "_cache", {})
    monkeypatch.setattr(clutter, "_sample_worldcover", sample)
    with ThreadPoolExecutor(8) as pool:
        lats = [float(i) for i in range(8)]
        results = pool.map(
            lambda lat: clutter.resolve_clutter_height("auto", lat, 0.0), lats
        )
        assert list(results) == lats


@pytest.mark.asyncio
@pytest.mark.parametrize("public", [False, True])
async def test_device_catalogue_needs_no_login(client, monkeypatch, public):
    # With the real authentication, which refuses guests unless access is public
    fastapi_app.dependency_overrides.pop(get_optional_user)
    monkeypatch.setattr(settings, "public_access", public)
    resp = await client.get("/api/hardware/")
    assert resp.status_code == 200
    assert {hw["id"] for hw in resp.json()} == {"hw-120", "hw-137"}


@pytest.mark.asyncio
async def test_position_zero_is_accepted(client, splat_stub):
    resp = await client.post("/api/try/simulate", json=BODY | {"lat": 0, "lon": 0})
    assert resp.status_code == 200
