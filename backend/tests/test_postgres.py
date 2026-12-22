"""Tests that need a real Postgres: data migration and row locking.

They run when DATABASE_URL points to a reachable server (as in CI), inside a
temporary database that is dropped afterwards. The database named in the URL is
only used to connect.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.nodes import _load_node
from app.models.hardware_profile import HardwareProfile
from app.models.node import Node, NodeStatus
from app.models.node_event import NodeEvent
from app.services.sse import sse_manager

pytestmark = pytest.mark.asyncio
BACKEND = Path(__file__).resolve().parents[1]


def dsn(url) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def scratch_url(configured: str, name: str):
    """The configured URL, but for database name, whatever its query says."""
    url = make_url(configured).difference_update_query(["database", "dbname"])
    return url.set(database=name)


async def assert_connects_to(url, name: str) -> None:
    """Check both ways the tests connect, before anything is written."""
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            current = (await conn.execute(text("SELECT current_database()"))).scalar()
    finally:
        await engine.dispose()
    assert current == name
    conn = await asyncpg.connect(dsn(url))
    try:
        assert await conn.fetchval("SELECT current_database()") == name
    finally:
        await conn.close()


def upgrade(url, revision: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        cwd=BACKEND,
        env={
            **os.environ,
            "DATABASE_URL": url.render_as_string(hide_password=False),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest_asyncio.fixture
async def pg_url():
    """URL of a new, empty temporary database."""
    configured = os.environ.get("DATABASE_URL", "")
    if not configured.startswith("postgresql"):
        pytest.skip("DATABASE_URL does not point to Postgres")
    server = make_url(configured)
    try:
        admin = await asyncpg.connect(dsn(server), timeout=5)
    except (OSError, asyncio.TimeoutError, asyncpg.PostgresError) as exc:
        pytest.skip(f"Postgres is not reachable: {exc}")
    name = f"mp_test_{uuid.uuid4().hex}"
    try:
        await admin.execute(f"CREATE DATABASE {name}")
        try:
            url = scratch_url(configured, name)
            await assert_connects_to(url, name)
            yield url
        finally:
            await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    finally:
        await admin.close()


@pytest.mark.parametrize("query", ["", "?database=prod", "?dbname=prod&ssl=prefer"])
async def test_scratch_url_ignores_database_in_query(query):
    url = scratch_url(f"postgresql+asyncpg://u:p@localhost/prod{query}", "scratch")
    _, connect_args = url.get_dialect()().create_connect_args(url)
    assert connect_args["database"] == "scratch"
    assert "dbname" not in connect_args
    assert ("ssl" in connect_args) == ("ssl" in query)


# ── Migration 0003 ───────────────────────────────────────────────────────────


async def test_0003_backfills_event_visibility(pg_url):
    upgrade(pg_url, "0002")
    ids = {k: uuid.uuid4() for k in ("draft", "public", "renamed", "dup_a", "dup_b")}
    ids["published"] = uuid.uuid4()
    nodes = [
        ("draft", "Secret", "draft", "alice"),
        ("public", "Tower", "planned", "alice"),
        ("renamed", "New name", "deployed", "alice"),
        # Was a draft called "Hidden plan", then renamed and published
        ("published", "Site", "planned", "alice"),
        # Same name, one shared and one draft, different creators
        ("dup_a", "Roof", "planned", "alice"),
        ("dup_b", "Roof", "draft", "bob"),
    ]
    gone = str(uuid.uuid4())
    # label: (node_id, node_name, expected visible_to)
    events = {
        "draft": (str(ids["draft"]), "Secret", "alice"),
        "draft, old name": (str(ids["draft"]), "Tower", "alice"),
        "other creator's draft": (str(ids["dup_b"]), "Roof", "bob"),
        "public": (str(ids["public"]), "Tower", None),
        "public, name also used by a draft": (str(ids["dup_a"]), "Roof", None),
        "public, old name": (str(ids["renamed"]), "Old name", ""),
        "public, new name": (str(ids["renamed"]), "New name", None),
        "published, name as a draft": (str(ids["published"]), "Hidden plan", ""),
        "published, current name": (str(ids["published"]), "Site", None),
        "published, name of another node": (str(ids["published"]), "Tower", ""),
        "deleted": (gone, "Gone", ""),
        "deleted, name of a public node": (gone, "Tower", ""),
        "no id": (None, "Tower", ""),
        "legacy public": ("None", "Tower", ""),
        "legacy draft": ("None", "Secret", ""),
        "legacy public and draft": ("None", "Roof", ""),
        "legacy renamed": ("None", "Old name", ""),
        "legacy deleted": ("None", "Gone", ""),
    }
    conn = await asyncpg.connect(dsn(pg_url))
    try:
        await conn.execute(
            "INSERT INTO hardware_profiles (id, name, manufacturer, tx_power_dbm)"
            " VALUES ('hw', 'hw', 'test', 20)"
        )
        await conn.executemany(
            "INSERT INTO nodes (id, name, lat, lon, status, hardware_id, created_by)"
            " VALUES ($1, $2, 1, 2, $3, 'hw', $4)",
            [(ids[key], *rest) for key, *rest in nodes],
        )
        # "by" is not touched by the migration, so it can carry the label
        await conn.executemany(
            "INSERT INTO node_events (id, event_type, node_id, node_name, by,"
            " timestamp) VALUES ($1, 'node_updated', $2, $3, $4, $5)",
            [
                (uuid.uuid4(), node_id, name, label, datetime(2026, 1, 1))
                for label, (node_id, name, _) in events.items()
            ],
        )
        upgrade(pg_url, "head")
        rows = await conn.fetch("SELECT by, node_id, visible_to FROM node_events")
    finally:
        await conn.close()
    assert {r["by"]: (r["node_id"], r["visible_to"]) for r in rows} == {
        label: (None if node_id == "None" else node_id, expected)
        for label, (node_id, _, expected) in events.items()
    }


async def test_0004_discards_rasters_with_the_old_scale(pg_url):
    upgrade(pg_url, "0003")
    conn = await asyncpg.connect(dsn(pg_url))
    try:
        await conn.execute(
            "INSERT INTO hardware_profiles (id, name, manufacturer, tx_power_dbm)"
            " VALUES ('hw', 'hw', 'test', 20)"
        )
        for status, raster in (("completed", b"old"), ("failed", None)):
            node_id = uuid.uuid4()
            await conn.execute(
                "INSERT INTO nodes (id, name, lat, lon, hardware_id, created_by)"
                " VALUES ($1, 'n', 1, 2, 'hw', 'alice')",
                node_id,
            )
            await conn.execute(
                "INSERT INTO coverage_cache (id, node_id, status, geotiff,"
                " invalidated) VALUES ($1, $2, $3, $4, false)",
                uuid.uuid4(),
                node_id,
                status,
                raster,
            )
        upgrade(pg_url, "head")
        rows = await conn.fetch("SELECT * FROM coverage_cache")
    finally:
        await conn.close()
    assert {(r["status"], r["invalidated"], r["geotiff"]) for r in rows} == {
        ("completed", True, None),
        ("failed", False, None),
    }


# ── Concurrent changes ───────────────────────────────────────────────────────


class HookedSession(AsyncSession):
    """Runs a one-shot callback right after the next commit."""

    after_commit = None

    async def commit(self) -> None:
        await super().commit()
        hook, HookedSession.after_commit = HookedSession.after_commit, None
        if hook:
            await hook()


@pytest_asyncio.fixture
async def session_factory(pg_url):
    """Replaces the SQLite factory of conftest, also for the client fixture."""
    upgrade(pg_url, "head")
    engine = create_async_engine(pg_url)
    factory = async_sessionmaker(engine, class_=HookedSession, expire_on_commit=False)
    async with factory() as db:
        db.add(
            HardwareProfile(
                id="hw-137", name="hw", manufacturer="test", tx_power_dbm=20
            )
        )
        await db.commit()
    yield factory
    HookedSession.after_commit = None
    await engine.dispose()


@pytest_asyncio.fixture
async def shared_node(client, node_payload) -> uuid.UUID:
    """A planned node of alice; the client continues as bob."""
    resp = await client.post("/api/nodes/", json=node_payload(name="old"))
    assert resp.status_code == 201
    client.user = "bob"
    return uuid.UUID(resp.json()["id"])


async def wait_until_blocked(session_factory) -> None:
    """Return once a session of this database waits for a lock."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with asyncio.timeout(10):
        while True:
            async with session_factory() as db:
                if (await db.execute(query)).scalar():
                    return
            await asyncio.sleep(0.01)


def make_private(node: Node) -> None:
    node.status = NodeStatus.draft
    node.name = "secret"


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_access_is_checked_after_waiting_for_a_concurrent_change(
    client, session_factory, shared_node, method
):
    queue = sse_manager.connect("carol")
    try:
        async with session_factory() as alice:
            make_private(await _load_node(alice, shared_node, "alice", for_update=True))
            await alice.flush()
            body = {"notes": "from bob"} if method == "PATCH" else None
            request = asyncio.create_task(
                client.request(method, f"/api/nodes/{shared_node}", json=body)
            )
            await wait_until_blocked(session_factory)
            await alice.commit()
        assert (await request).status_code == 404
        assert queue.empty()
    finally:
        sse_manager.disconnect(queue)
    async with session_factory() as db:
        node = await _load_node(db, shared_node, "alice")
        assert (node.name, node.notes) == ("secret", None)
        types = (await db.execute(select(NodeEvent.event_type))).scalars().all()
        assert types == ["node_created"]


async def test_response_and_event_show_the_state_that_was_committed(
    client, session_factory, shared_node
):
    async def alice_makes_it_private():
        async with session_factory() as db:
            make_private(await _load_node(db, shared_node, "alice", for_update=True))
            await db.commit()

    queue = sse_manager.connect("bob")
    HookedSession.after_commit = alice_makes_it_private
    try:
        resp = await client.patch(f"/api/nodes/{shared_node}", json={"notes": "n"})
        assert HookedSession.after_commit is None
        assert resp.status_code == 200
        assert (resp.json()["name"], resp.json()["status"]) == ("old", "planned")
        assert '"name": "old"' in queue.get_nowait()
    finally:
        sse_manager.disconnect(queue)


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_display_name_is_resolved_before_locking(
    client, session_factory, shared_node, monkeypatch, method
):
    calls = []

    async def display_name(token, user):
        async with session_factory() as db:  # fails if the request holds the lock
            await db.execute(select(Node.id).with_for_update(nowait=True))
        calls.append(user["sub"])
        return "bob"

    monkeypatch.setattr("app.api.nodes.get_display_name", display_name)
    body = {"notes": "n"} if method == "PATCH" else None
    resp = await client.request(method, f"/api/nodes/{shared_node}", json=body)
    assert resp.is_success
    assert calls == ["bob"]
