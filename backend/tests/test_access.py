"""Contract tests for the shared draft-visibility helpers."""

from __future__ import annotations

import pytest

from app.access import accessible_nodes_clause, can_access_node, event_audience
from app.models.node import Node
from app.services.sse import SSEManager
from sqlalchemy import select


@pytest.mark.asyncio
async def test_sql_and_python_rules_agree(client, session_factory, node_payload):
    for status in ("draft", "planned"):
        resp = await client.post("/api/nodes/", json=node_payload(status=status))
        assert resp.status_code == 201
    async with session_factory() as db:
        nodes = (await db.execute(select(Node))).scalars().all()
        for sub, expected in (("alice", 2), ("bob", 1), (None, 1)):
            rows = await db.execute(select(Node).where(accessible_nodes_clause(sub)))
            allowed = {n.id for n in rows.scalars()}
            assert len(allowed) == expected
            assert allowed == {n.id for n in nodes if can_access_node(n, sub)}
    assert {event_audience(n) for n in nodes} == {"alice", None}


@pytest.mark.asyncio
async def test_private_broadcast_reaches_only_its_audience():
    manager = SSEManager()
    alice, bob, anon = (manager.connect(s) for s in ("alice", "bob", None))
    await manager.broadcast("node_updated", {"id": "1"}, visible_to="alice")
    assert (alice.qsize(), bob.qsize(), anon.qsize()) == (1, 0, 0)
    await manager.broadcast("node_updated", {"id": "1"})
    assert (alice.qsize(), bob.qsize(), anon.qsize()) == (2, 1, 1)
