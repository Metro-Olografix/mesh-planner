"""API tests for coverage computation: draft privacy and failure handling."""

from __future__ import annotations

import asyncio
import threading
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.api.coverage import _run_splat
from app.models.coverage_cache import CoverageCache
from app.models.node import Node
from app.services.sse import sse_manager

ROUTES = [
    ("POST", "invalidate"),
    ("POST", "invalidate_and_recompute"),
    ("POST", "compute"),
    ("GET", "status"),
    ("GET", "geotiff"),
]


@pytest.fixture
def create(client, node_payload):
    async def _create(**overrides) -> str:
        resp = await client.post("/api/nodes/", json=node_payload(**overrides))
        assert resp.status_code == 201
        return resp.json()["id"]

    return _create


@pytest.fixture
def get_cache(session_factory):
    async def _get(node_id: str) -> CoverageCache | None:
        async with session_factory() as db:
            result = await db.execute(
                select(CoverageCache).where(CoverageCache.node_id == UUID(node_id))
            )
            return result.scalar_one_or_none()

    return _get


@pytest.fixture
def write(session_factory):
    """Run SQL statements in their own transaction, as another request would."""

    async def _write(*statements) -> None:
        async with session_factory() as db:
            for statement in statements:
                await db.execute(statement)
            await db.commit()

    return _write


@pytest_asyncio.fixture
async def broadcasts(monkeypatch):
    sent = []

    async def record(event_type, data, visible_to=None):
        if event_type == "coverage_updated":
            sent.append((data["status"], visible_to))

    monkeypatch.setattr(sse_manager, "broadcast", record)
    return sent


def _during_run(splat_stub, coro_factory, result=b"geotiff"):
    """Make the SPLAT! stub run a coroutine on the event loop before it returns."""
    loop = asyncio.get_running_loop()

    def run(_req):
        asyncio.run_coroutine_threadsafe(coro_factory(), loop).result(timeout=5)
        if isinstance(result, Exception):
            raise result
        return result

    splat_stub.side_effect = run


# ── Draft privacy ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("method,route", ROUTES)
async def test_foreign_draft_is_404_without_side_effects(
    client, create, get_cache, splat_stub, method, route
):
    node_id = await create(status="draft")
    await client.post(f"/api/coverage/{node_id}/compute")
    splat_stub.reset_mock()

    client.user = "bob"
    resp = await client.request(method, f"/api/coverage/{node_id}/{route}")
    missing = await client.request(method, f"/api/coverage/{uuid4()}/{route}")
    assert resp.status_code == missing.status_code == 404
    assert resp.json() == missing.json()
    splat_stub.assert_not_called()
    assert (await get_cache(node_id)).invalidated is False

    client.user = "alice"
    resp = await client.request(method, f"/api/coverage/{node_id}/{route}")
    assert resp.status_code < 300


@pytest.mark.asyncio
async def test_recompute_all_skips_foreign_drafts(client, create, get_cache):
    draft = await create(status="draft")
    shared = await create()
    client.user = "bob"
    resp = await client.post("/api/coverage/recompute_all")
    assert resp.json()["nodes_queued"] == 1
    assert await get_cache(draft) is None
    assert (await get_cache(shared)).status == "completed"
    client.user = "alice"
    resp = await client.post("/api/coverage/recompute_all")
    assert resp.json()["nodes_queued"] == 2


@pytest.mark.asyncio
async def test_broadcast_audience(client, create, broadcasts):
    for status, audience in (("draft", "alice"), ("planned", None)):
        node_id = await create(status=status)
        await client.post(f"/api/coverage/{node_id}/compute")
        assert broadcasts.pop() == ("completed", audience)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "before,after,audience", [("draft", "planned", None), ("planned", "draft", "alice")]
)
async def test_broadcast_audience_follows_status_change_during_run(
    create, write, splat_stub, broadcasts, before, after, audience
):
    node_id = await create(status=before)
    _during_run(splat_stub, lambda: write(update(Node).values(status=after)))
    await _run_splat(UUID(node_id))
    assert broadcasts == [("completed", audience)]


# ── Failures ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_failed_run_clears_raster_and_can_be_recomputed(
    client, create, get_cache, splat_stub, broadcasts
):
    node_id = await create()
    await client.post(f"/api/coverage/{node_id}/compute")
    assert (await get_cache(node_id)).geotiff == b"geotiff"

    splat_stub.side_effect = RuntimeError("boom")
    await client.post(f"/api/coverage/{node_id}/invalidate_and_recompute")
    cache = await get_cache(node_id)
    assert (cache.status, cache.invalidated, cache.geotiff) == ("failed", False, None)

    splat_stub.side_effect = None
    for route in ("compute", "invalidate_and_recompute"):
        await client.post(f"/api/coverage/{node_id}/{route}")
        cache = await get_cache(node_id)
        assert (cache.status, cache.invalidated) == ("completed", False)
        assert cache.geotiff == b"geotiff"
    assert [b[0] for b in broadcasts] == ["completed", "failed"] + ["completed"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [b"geotiff", RuntimeError("boom")])
async def test_parameters_changed_during_run_stay_invalidated(
    create, get_cache, write, splat_stub, result
):
    node_id = await create()
    await _run_splat(UUID(node_id))
    await write(update(CoverageCache).values(invalidated=True))
    _during_run(splat_stub, lambda: write(update(Node).values(height_m=9.0)), result)
    await _run_splat(UUID(node_id))
    assert (await get_cache(node_id)).invalidated is True


@pytest.mark.asyncio
async def test_low_height_is_clamped(client, create, get_cache, splat_stub, caplog):
    node_id = await create(height_m=0.1)
    with caplog.at_level("INFO", logger="app.api.coverage"):
        await client.post(f"/api/coverage/{node_id}/compute")
    assert (await get_cache(node_id)).status == "completed"
    assert splat_stub.call_args.args[0].tx_height == 1.0
    assert "0.10 m raised to 1.0 m" in caplog.text


@pytest.mark.asyncio
async def test_negative_gain_is_simulated(client, create, get_cache, splat_stub):
    node_id = await create(antenna_gain_dbi=-3.0)
    await client.post(f"/api/coverage/{node_id}/compute")
    assert (await get_cache(node_id)).status == "completed"
    assert splat_stub.call_args.args[0].tx_gain == -3.0


@pytest.mark.asyncio
async def test_invalid_request_is_a_failure_and_does_not_stop_other_nodes(
    client, create, get_cache, broadcasts
):
    bad = await create(antenna_gain_dbi=-500.0)
    good = await create()
    resp = await client.post("/api/coverage/recompute_all")
    assert resp.status_code == 202
    assert (await get_cache(bad)).status == "failed"
    assert (await get_cache(good)).status == "completed"
    assert sorted(b[0] for b in broadcasts) == ["completed", "failed"]


@pytest.mark.asyncio
async def test_clutter_failure_is_stored(create, get_cache, monkeypatch):
    def fail(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.api.coverage.resolve_clutter_height", fail)
    node_id = await create()
    await _run_splat(UUID(node_id))
    assert (await get_cache(node_id)).status == "failed"


@pytest.mark.asyncio
async def test_unstorable_raster_is_a_failure(create, get_cache, splat_stub):
    splat_stub.return_value = object()  # rejected by the database driver
    node_id = await create()
    await _run_splat(UUID(node_id))
    assert (await get_cache(node_id)).status == "failed"


@pytest.mark.asyncio
async def test_node_deleted_before_run(session_factory, splat_stub, broadcasts):
    await _run_splat(uuid4())
    splat_stub.assert_not_called()
    assert broadcasts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [b"geotiff", RuntimeError("boom")])
async def test_node_deleted_during_run(
    create, get_cache, write, splat_stub, broadcasts, result
):
    node_id = await create()
    _during_run(splat_stub, lambda: write(delete(CoverageCache), delete(Node)), result)
    await _run_splat(UUID(node_id))
    assert await get_cache(node_id) is None
    assert broadcasts == []


@pytest.mark.asyncio
async def test_clutter_lookup_runs_off_the_event_loop(create, monkeypatch):
    threads = []

    def lookup(*_args):
        threads.append(threading.current_thread())
        return 0.0

    monkeypatch.setattr("app.api.coverage.resolve_clutter_height", lookup)
    await _run_splat(UUID(await create()))
    assert len(threads) == 1
    assert threads[0] is not threading.main_thread()
