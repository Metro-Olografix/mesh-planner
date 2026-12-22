"""API tests for /api/path/find: draft privacy, failed coverage, mixed hardware."""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.services.pathfinder import (
    COVERAGE_MAX_DBM,
    COVERAGE_MIN_DBM,
    build_snr_matrix,
    noise_floor_dbm,
)
from tests.test_pathfinder import _make_geotiff, _make_node

RASTER = _make_geotiff(42.0, 43.0, 14.0, 15.0, pixel_value=200)


@pytest.fixture
def create(client, node_payload):
    async def _create(name: str, **overrides) -> str:
        payload = node_payload(name=name, **overrides)
        resp = await client.post("/api/nodes/", json=payload)
        assert resp.status_code == 201
        return resp.json()["id"]

    return _create


@pytest.fixture
def find(client):
    async def _find(src: str, dst: str) -> dict:
        body = {"source_node_id": src, "destination_node_id": dst}
        resp = await client.post("/api/path/find", json=body)
        assert resp.status_code == 200
        return resp.json()

    return _find


@pytest.mark.asyncio
async def test_foreign_drafts_are_ignored(client, create, find, splat_stub):
    splat_stub.return_value = RASTER
    draft = await create("Secret", status="draft", lat=42.355)
    a, b = await create("A"), await create("B", lat=42.36)

    client.user = "bob"
    first = await find(a, b)
    assert "A, B" in first["message"] or "B, A" in first["message"]
    assert "Secret" not in first["message"]
    assert splat_stub.call_count == 2
    second = await find(a, b)
    assert second["found"]
    assert [h["name"] for h in second["hops"]] == ["A", "B"]

    # As an endpoint, it is indistinguishable from a node that does not exist
    missing = str(uuid4())
    assert await find(draft, b) == await find(missing, b)
    assert await find(a, draft) == await find(a, missing)
    assert await find(draft, draft) == await find(missing, missing)
    assert splat_stub.call_count == 2

    client.user = "alice"
    assert "Secret" in (await find(draft, b))["message"]
    assert (await find(draft, b))["found"]


@pytest.mark.asyncio
async def test_failed_node_uses_fallback_until_its_parameters_change(
    client, create, find, splat_stub
):
    a, b = await create("A"), await create("Broken", lat=42.36)

    def fail_for_broken(req):
        if req.lat == 42.36:
            raise RuntimeError("boom")
        return RASTER

    splat_stub.side_effect = fail_for_broken
    assert "triggered" in (await find(a, b))["message"]
    assert splat_stub.call_count == 2

    for _ in range(2):
        result = await find(a, b)
        assert result["found"]
        assert "coverage failed for: Broken " in result["message"]
    assert splat_stub.call_count == 2

    await client.patch(f"/api/nodes/{b}", json={"lat": 42.361})
    assert "triggered for: Broken." in (await find(a, b))["message"]
    assert splat_stub.call_count == 3
    result = await find(a, b)
    assert result["found"]
    assert "failed" not in result["message"]


def _mixed_pair(sensitivity_a=-137.0, sensitivity_b=-120.0):
    a = _make_node(0, lat=42.35, lon=14.4, rx_sensitivity_dbm=sensitivity_a)
    b = _make_node(1, lat=42.36, lon=14.4, rx_sensitivity_dbm=sensitivity_b)
    return [a, b]


def _raster(dbm: float) -> bytes:
    """A coverage raster with a uniform level."""
    span = COVERAGE_MAX_DBM - COVERAGE_MIN_DBM
    pixel = round((dbm - COVERAGE_MIN_DBM) / span * 254)
    return _make_geotiff(42.0, 43.0, 14.0, 15.0, pixel_value=pixel)


def test_rasters_do_not_depend_on_the_hardware_sensitivity():
    cov = {"node-0": _raster(-100.0), "node-1": _raster(-100.0)}
    matrix = build_snr_matrix(_mixed_pair(), cov)
    expected = pytest.approx(-100.0 - noise_floor_dbm(), abs=0.2)
    assert matrix[0][1] == expected
    assert matrix[1][0] == expected


def test_signal_below_receiver_sensitivity_is_rejected():
    # -123 dBm passes the SF9 SNR threshold (about -126.5 dBm) but not hw -120
    cov = {"node-0": _raster(-123.0), "node-1": _raster(-100.0)}
    matrix = build_snr_matrix(_mixed_pair(), cov)
    assert matrix[0][1] is None
    assert matrix[1][0] is None
    assert build_snr_matrix(_mixed_pair(sensitivity_b=-130.0), cov)[0][1] is not None


def test_sensitive_receiver_hears_a_node_with_a_poor_one():
    # Below node 0's own sensitivity, where its raster used to end
    nodes = _mixed_pair(sensitivity_a=-120.0, sensitivity_b=-137.0)
    cov = {"node-0": _raster(-124.0), "node-1": _raster(-110.0)}
    assert build_snr_matrix(nodes, cov)[0][1] is not None


def test_receiver_gain_counts_in_each_direction():
    nodes = _mixed_pair()
    nodes[1].rx_gain_dbi = 8.0  # node 0 keeps the 2 dBi that rasters assume
    cov = {"node-0": _raster(-106.0), "node-1": _raster(-90.0)}
    expected = -106.0 + 6.0 - noise_floor_dbm()
    assert build_snr_matrix(nodes, cov)[0][1] == pytest.approx(expected, abs=0.2)


def test_free_space_return_path_respects_receiver_sensitivity():
    nodes = _mixed_pair(sensitivity_a=-60.0)
    nodes[1].tx_dbm = 0.0
    matrix = build_snr_matrix(nodes, {})
    assert matrix[0][1] is None
    assert matrix[1][0] is None


@pytest.mark.asyncio
async def test_auto_trigger_claims_nodes_once(client, create, find, monkeypatch):
    queued = []

    async def enqueue(node_id, token):
        queued.append((str(node_id), token))

    monkeypatch.setattr("app.api.coverage._run_splat", enqueue)
    a, b = await create("A"), await create("B", lat=42.36)
    assert "triggered" in (await find(a, b))["message"]
    for node_id in (a, b):
        status = (await client.get(f"/api/coverage/{node_id}/status")).json()
        assert status["status"] == "processing"
    result = await find(a, b)
    assert result["found"]
    assert "still computing for: " in result["message"]
    assert sorted(node_id for node_id, _ in queued) == sorted([a, b])


@pytest.mark.asyncio
async def test_old_raster_is_not_used_during_a_recompute(
    client, create, find, splat_stub, monkeypatch
):
    splat_stub.return_value = _make_geotiff(42.0, 43.0, 14.0, 15.0, pixel_value=255)
    a, b = await create("A"), await create("B", lat=42.36)
    await find(a, b)
    assert not (await find(a, b))["found"]  # the rasters say: out of reach

    async def enqueue(*_args):
        pass

    monkeypatch.setattr("app.api.coverage._run_splat", enqueue)
    await client.post("/api/coverage/recompute_all")
    result = await find(a, b)
    assert result["found"]
    assert "still computing" in result["message"]
