"""Concurrency tests for coverage runs, which need PostgreSQL row locks.

They create and drop their own database on the server in DATABASE_URL, and are
skipped if that is not set or not reachable.
"""

from __future__ import annotations

import asyncio
import os
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi.responses import StreamingResponse
from sqlalchemy import event, make_url, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from app.api import try_coverage
from app.database import Base
from app.models.coverage_cache import CoverageCache
from app.models.hardware_profile import HardwareProfile
from app.models.node import Node, NodeStatus
from app.services.sse import sse_manager


@pytest_asyncio.fixture
async def engine():
    server_url = os.environ.get("DATABASE_URL", "")
    if not server_url.startswith("postgresql"):
        pytest.skip("DATABASE_URL is not a PostgreSQL server")
    name = f"meshplanner_test_{uuid4().hex}"
    admin = create_async_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'CREATE DATABASE "{name}"'))
        except OSError as exc:
            pytest.skip(f"PostgreSQL is not reachable: {exc}")
        # A database in the query string would override the scratch name
        url = make_url(server_url).difference_update_query(["database", "dbname"])
        engine = create_async_engine(url.set(database=name))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            yield engine
        finally:
            await engine.dispose()
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    finally:
        await admin.dispose()


@pytest_asyncio.fixture
async def session_factory(engine, monkeypatch):
    """Overrides the SQLite fixture, so that client uses PostgreSQL as well."""
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("app.api.coverage.AsyncSessionLocal", factory)
    async with factory() as db:
        db.add(
            HardwareProfile(
                id="hw-137",
                name="hw-137",
                manufacturer="test",
                tx_power_dbm=20.0,
                rx_sensitivity_dbm=-137.0,
            )
        )
        await db.commit()
    return factory


@pytest_asyncio.fixture
async def node_id(client, node_payload) -> UUID:
    resp = await client.post("/api/nodes/", json=node_payload())
    assert resp.status_code == 201
    return UUID(resp.json()["id"])


@pytest.fixture
def broadcasts(monkeypatch):
    sent = []

    async def record(event_type, data, visible_to=None):
        if event_type == "coverage_updated":
            sent.append((data["status"], visible_to))

    monkeypatch.setattr(sse_manager, "broadcast", record)
    return sent


async def _lock(db: AsyncSession, node_id: UUID) -> Node:
    """Lock a node the way PATCH and DELETE do."""
    query = select(Node).where(Node.id == node_id).with_for_update()
    query = query.options(selectinload(Node.coverage))
    query = query.execution_options(populate_existing=True)
    return (await db.execute(query)).scalar_one()


async def _wait_for_blocked(engine, count: int) -> None:
    """Wait until this many statements are waiting for a lock."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    for _ in range(300):
        async with engine.connect() as conn:
            if (await conn.execute(query)).scalar() >= count:
                return
        await asyncio.sleep(0.01)
    pytest.fail(f"expected {count} statements to wait for the node lock")


async def _caches(session_factory) -> list[CoverageCache]:
    async with session_factory() as db:
        return list((await db.execute(select(CoverageCache))).scalars())


async def _change_while_finishing(
    engine, session_factory, client, splat_stub, node_id, change
) -> None:
    """Commit a change that was already in progress when the run finishes."""
    loop = asyncio.get_running_loop()
    editor = session_factory()

    async def begin():
        await change(editor, await _lock(editor, node_id))
        await editor.flush()

    def simulate(_req):
        asyncio.run_coroutine_threadsafe(begin(), loop).result(timeout=5)
        return b"old parameters"

    splat_stub.side_effect = simulate
    async with editor:
        request = asyncio.create_task(client.post(f"/api/coverage/{node_id}/compute"))
        try:
            await _wait_for_blocked(engine, 1)
        finally:
            await editor.commit()
            resp = await request
    assert resp.status_code == 202


@pytest.mark.asyncio
async def test_edit_committed_while_finishing_is_noticed(
    engine, session_factory, client, splat_stub, broadcasts, node_id
):
    async def change(_db, node):
        node.height_m = 9.0
        node.coverage.invalidated = True

    await _change_while_finishing(
        engine, session_factory, client, splat_stub, node_id, change
    )
    (cache,) = await _caches(session_factory)
    assert (cache.status, cache.invalidated, cache.geotiff) == ("failed", True, None)
    assert broadcasts == [("failed", None)]


@pytest.mark.asyncio
async def test_invalidation_during_a_run_is_kept(
    engine, session_factory, client, splat_stub, broadcasts, node_id
):
    async def change(_db, node):
        node.coverage.invalidated = True

    await _change_while_finishing(
        engine, session_factory, client, splat_stub, node_id, change
    )
    (cache,) = await _caches(session_factory)
    assert (cache.status, cache.invalidated, cache.geotiff) == ("failed", True, None)


@pytest.mark.asyncio
async def test_node_and_raster_are_read_in_one_statement(
    engine, session_factory, client, node_id
):
    statements = []

    def record(_conn, _cursor, statement, *_args):
        if "coverage_cache" in statement:
            statements.append(statement)

    await client.post(f"/api/coverage/{node_id}/compute")
    event.listen(engine.sync_engine, "before_cursor_execute", record)
    assert (await client.get(f"/api/coverage/{node_id}/geotiff")).status_code == 200
    path = {"source_node_id": str(node_id), "destination_node_id": str(uuid4())}
    assert (await client.post("/api/path/find", json=path)).status_code == 200
    assert len(statements) == 2
    assert all("FROM nodes" in s for s in statements)


@pytest.mark.asyncio
async def test_draft_committed_while_finishing_is_private(
    engine, session_factory, client, splat_stub, broadcasts, node_id
):
    async def change(_db, node):
        node.status = NodeStatus.draft

    await _change_while_finishing(
        engine, session_factory, client, splat_stub, node_id, change
    )
    assert broadcasts == [("completed", "alice")]


@pytest.mark.asyncio
async def test_delete_committed_while_finishing_drops_the_run(
    engine, session_factory, client, splat_stub, broadcasts, node_id
):
    async def change(db, node):
        await db.delete(node)

    await _change_while_finishing(
        engine, session_factory, client, splat_stub, node_id, change
    )
    assert await _caches(session_factory) == []
    assert broadcasts == []


@pytest.mark.asyncio
async def test_simultaneous_first_claims(engine, session_factory, client, node_id):
    async with session_factory() as db:
        await _lock(db, node_id)
        requests = [
            asyncio.create_task(client.post(f"/api/coverage/{node_id}/{route}"))
            for route in ("compute", "invalidate_and_recompute", "compute")
        ]
        try:
            await _wait_for_blocked(engine, 3)
        finally:
            await db.commit()
            responses = await asyncio.gather(*requests)
    assert [r.status_code for r in responses] == [202] * 3
    (cache,) = await _caches(session_factory)
    assert (cache.status, cache.task_id) == ("completed", None)


@pytest.mark.asyncio
async def test_simultaneous_path_requests_start_one_run_per_node(
    engine, session_factory, client, splat_stub, node_payload, node_id
):
    resp = await client.post("/api/nodes/", json=node_payload(lat=42.36))
    body = {"source_node_id": str(node_id), "destination_node_id": resp.json()["id"]}
    async with session_factory() as db:
        await _lock(db, node_id)
        await _lock(db, UUID(resp.json()["id"]))
        requests = [
            asyncio.create_task(client.post("/api/path/find", json=body))
            for _ in range(2)
        ]
        try:
            await _wait_for_blocked(engine, 2)
        finally:
            await db.commit()
            responses = await asyncio.gather(*requests)
    assert all("triggered" in r.json()["message"] for r in responses)
    assert splat_stub.call_count == 2


@pytest.mark.asyncio
async def test_concurrent_requests_do_not_deadlock(
    session_factory, client, node_payload, node_id
):
    ids = [str(node_id)]
    for i in range(5):
        resp = await client.post("/api/nodes/", json=node_payload(lat=42.36 + i / 100))
        ids.append(resp.json()["id"])
    path = {"source_node_id": ids[0], "destination_node_id": ids[1]}
    requests = []
    for i in range(3):
        requests.append(client.post("/api/coverage/recompute_all"))
        requests.append(client.post("/api/path/find", json=path))
        for node in ids:
            requests.append(client.post(f"/api/coverage/{node}/compute"))
            requests.append(
                client.patch(f"/api/nodes/{node}", json={"height_m": 5.0 + i})
            )
    responses = await asyncio.wait_for(asyncio.gather(*requests), timeout=60)
    assert {r.status_code for r in responses} == {200, 202}
    caches = await _caches(session_factory)
    assert len(caches) == len(ids)
    assert {c.status for c in caches} <= {"completed", "failed"}
    assert all(c.invalidated for c in caches if c.status == "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["coverage", "try"])
async def test_no_connection_is_held_while_computing(
    engine, client, splat_stub, monkeypatch, node_id, endpoint
):
    checked_out = []

    def lookup(*_args):
        checked_out.append(engine.pool.checkedout())
        return 0.0

    def simulate(_req):
        checked_out.append(engine.pool.checkedout())
        return b"geotiff"

    monkeypatch.setattr("app.api.coverage.resolve_clutter_height", lookup)
    monkeypatch.setattr(try_coverage, "resolve_clutter_height", lookup)
    monkeypatch.setattr(try_coverage, "_rate_buckets", {})
    splat_stub.side_effect = simulate
    if endpoint == "coverage":
        resp = await client.post(f"/api/coverage/{node_id}/compute")
        assert resp.status_code == 202
    else:
        body = {"lat": 42.35, "lon": 14.4, "hardware_id": "hw-137"}
        semaphore = asyncio.Semaphore(1)
        monkeypatch.setattr(try_coverage, "_semaphore", semaphore)
        async with semaphore:
            request = asyncio.create_task(client.post("/api/try/simulate", json=body))
            while not semaphore._waiters:
                await asyncio.sleep(0.01)
            checked_out.append(engine.pool.checkedout())
        assert (await request).status_code == 200
        assert len(checked_out) == 3
    assert set(checked_out) == {0}


@pytest.mark.asyncio
async def test_geotiff_download_does_not_hold_a_connection(
    engine, client, node_id, monkeypatch
):
    await client.post(f"/api/coverage/{node_id}/compute")
    checked_out = []

    def respond(*args, **kwargs):
        checked_out.append(engine.pool.checkedout())
        return StreamingResponse(*args, **kwargs)

    monkeypatch.setattr("app.api.coverage.StreamingResponse", respond)
    resp = await client.get(f"/api/coverage/{node_id}/geotiff")
    assert resp.content == b"geotiff"
    assert checked_out == [0]
