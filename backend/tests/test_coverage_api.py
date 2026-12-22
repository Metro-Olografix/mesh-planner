"""API tests for coverage computation: draft privacy and failure handling."""

from __future__ import annotations

import asyncio
import threading
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.api import coverage
from app.api.coverage import _run_splat, reset_interrupted_runs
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


@pytest.fixture
def run(client):
    """Request a run; the background task has finished when this returns."""

    async def _run(node_id: str) -> None:
        resp = await client.post(f"/api/coverage/{node_id}/compute")
        assert resp.status_code == 202

    return _run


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
    create, run, write, splat_stub, broadcasts, before, after, audience
):
    node_id = await create(status=before)
    _during_run(splat_stub, lambda: write(update(Node).values(status=after)))
    await run(node_id)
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
@pytest.mark.parametrize("result", [b"new", RuntimeError("boom")])
async def test_result_for_outdated_parameters_is_discarded(
    create, run, get_cache, write, splat_stub, broadcasts, result
):
    node_id = await create()
    await run(node_id)
    _during_run(splat_stub, lambda: write(update(Node).values(height_m=9.0)), result)
    await run(node_id)
    cache = await get_cache(node_id)
    assert (cache.status, cache.invalidated, cache.geotiff) == ("failed", True, None)
    assert [b[0] for b in broadcasts] == ["completed", "failed"]


# ── Claims ───────────────────────────────────────────────────────────────────


@pytest.fixture
def queued(monkeypatch):
    """Collect the enqueued runs instead of executing them."""
    runs = []

    async def enqueue(node_id, token):
        runs.append((node_id, token))

    monkeypatch.setattr(coverage, "_run_splat", enqueue)
    return runs


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", [None, "failed", "completed"])
@pytest.mark.parametrize(
    "path", ["{}/compute", "{}/invalidate_and_recompute", "recompute_all"]
)
async def test_run_is_claimed_before_the_response(
    client, create, run, get_cache, splat_stub, request, path, previous
):
    node_id = await create()
    if previous:
        splat_stub.side_effect = RuntimeError("boom") if previous == "failed" else None
        await run(node_id)
        assert (await get_cache(node_id)).status == previous

    queued = request.getfixturevalue("queued")
    resp = await client.post("/api/coverage/" + path.format(node_id))
    assert resp.status_code == 202
    assert queued == [(UUID(node_id), (await get_cache(node_id)).task_id)]
    status = (await client.get(f"/api/coverage/{node_id}/status")).json()
    assert (status["status"], status["invalidated"]) == ("processing", False)
    node = (await client.get(f"/api/nodes/{node_id}")).json()
    assert node["coverage_status"] == "processing"


@pytest.mark.asyncio
async def test_superseded_run_is_skipped(client, create, queued, splat_stub, get_cache):
    node_id = await create()
    for _ in range(2):
        await client.post(f"/api/coverage/{node_id}/compute")
    old, new = queued
    assert old[1] != new[1]
    await _run_splat(*old)
    splat_stub.assert_not_called()
    assert (await get_cache(node_id)).status == "processing"
    await _run_splat(*new)
    cache = await get_cache(node_id)
    assert (cache.status, cache.task_id) == ("completed", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [b"old", RuntimeError("boom")])
async def test_older_run_does_not_replace_a_newer_result(
    create, run, get_cache, splat_stub, broadcasts, result
):
    node_id = await create()

    async def newer_run():
        splat_stub.side_effect = None
        splat_stub.return_value = b"new"
        await run(node_id)

    _during_run(splat_stub, newer_run, result)
    await run(node_id)
    cache = await get_cache(node_id)
    assert (cache.status, cache.geotiff) == ("completed", b"new")
    assert broadcasts == [("completed", None)]


@pytest.mark.asyncio
async def test_failure_to_start_does_not_leave_the_node_processing(
    client, create, queued, get_cache, monkeypatch
):
    node_id = await create()
    await client.post(f"/api/coverage/{node_id}/compute")

    async def fail(*_args):
        raise OSError("connection lost")

    monkeypatch.setattr(coverage, "_load_node", fail)
    await _run_splat(*queued[0])
    cache = await get_cache(node_id)
    assert (cache.status, cache.invalidated) == ("failed", True)


@pytest.mark.asyncio
async def test_reset_interrupted_runs(client, create, queued, get_cache):
    interrupted, untouched = await create(), await create()
    await client.post(f"/api/coverage/{interrupted}/compute")
    await reset_interrupted_runs()
    cache = await get_cache(interrupted)
    assert (cache.status, cache.invalidated) == ("failed", True)
    assert cache.task_id is None
    assert await get_cache(untouched) is None
    node = (await client.get(f"/api/nodes/{interrupted}")).json()
    assert node["coverage_status"] == "invalidated"


# ── Unusual input and deleted nodes ──────────────────────────────────────────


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
    client, create, write, get_cache, broadcasts
):
    bad = await create()
    await write(update(Node).values(antenna_gain_dbi=-500.0))
    good = await create()
    resp = await client.post("/api/coverage/recompute_all")
    assert resp.status_code == 202
    assert (await get_cache(bad)).status == "failed"
    assert (await get_cache(good)).status == "completed"
    assert sorted(b[0] for b in broadcasts) == ["completed", "failed"]


@pytest.mark.asyncio
async def test_clutter_failure_is_stored(create, run, get_cache, monkeypatch):
    def fail(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.api.coverage.resolve_clutter_height", fail)
    node_id = await create()
    await run(node_id)
    assert (await get_cache(node_id)).status == "failed"


@pytest.mark.asyncio
async def test_unstorable_raster_is_a_failure(create, run, get_cache, splat_stub):
    splat_stub.return_value = object()  # rejected by the database driver
    node_id = await create()
    await run(node_id)
    assert (await get_cache(node_id)).status == "failed"


@pytest.mark.asyncio
async def test_node_deleted_before_run(session_factory, splat_stub, broadcasts):
    await _run_splat(uuid4(), "token")
    splat_stub.assert_not_called()
    assert broadcasts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [b"geotiff", RuntimeError("boom")])
async def test_node_deleted_during_run(
    create, run, get_cache, write, splat_stub, broadcasts, result
):
    node_id = await create()
    _during_run(splat_stub, lambda: write(delete(CoverageCache), delete(Node)), result)
    await run(node_id)
    assert await get_cache(node_id) is None
    assert broadcasts == []


@pytest.mark.asyncio
async def test_clutter_lookup_runs_off_the_event_loop(create, run, monkeypatch):
    threads = []

    def lookup(*_args):
        threads.append(threading.current_thread())
        return 0.0

    monkeypatch.setattr("app.api.coverage.resolve_clutter_height", lookup)
    await run(await create())
    assert len(threads) == 1
    assert threads[0] is not threading.main_thread()
