"""API tests for the activity feed and the SSE stream."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException

from app.api import events
from app.models.node_event import NodeEvent
from app.services.sse import SSEManager

pytestmark = pytest.mark.asyncio
URL = "/api/events/recent"


@pytest_asyncio.fixture
async def add_events(session_factory):
    async def _add(*audiences: str | None) -> None:
        """Store one event per audience, oldest first; node_id is the index."""
        start = datetime(2026, 1, 1)
        async with session_factory() as db:
            db.add_all(
                NodeEvent(
                    event_type="node_updated",
                    node_id=str(i),
                    node_name="n",
                    by="b",
                    visible_to=audience,
                    timestamp=start + timedelta(seconds=i),
                )
                for i, audience in enumerate(audiences)
            )
            await db.commit()

    return _add


@pytest.mark.parametrize(
    "user, expected",
    [("alice", ["3", "1", "0"]), ("bob", ["2", "0"]), (None, ["0"])],
)
async def test_recent_shows_public_and_own_events(client, add_events, user, expected):
    await add_events(None, "alice", "bob", "alice")
    client.user = user
    assert [e["data"]["id"] for e in (await client.get(URL)).json()] == expected


async def test_recent_limit_counts_visible_events(client, add_events):
    await add_events(None, None, "bob", "bob", "bob")
    resp = await client.get(URL, params={"limit": 2})
    assert [e["data"]["id"] for e in resp.json()] == ["1", "0"]


async def test_recent_limit_is_bounded(client, add_events):
    await add_events(*[None] * 201)
    for limit, status in ((-1, 422), (0, 422), (1, 200), (200, 200), (201, 422)):
        resp = await client.get(URL, params={"limit": limit})
        assert resp.status_code == status, limit
        if status == 200:
            assert len(resp.json()) == limit
    assert len((await client.get(URL)).json()) == 50


@pytest.mark.parametrize("token, received", [("alice", 1), ("bob", 0), (None, 0)])
async def test_stream_registers_the_token_subject(monkeypatch, token, received):
    async def validate(value):
        return {"sub": value}

    manager = SSEManager()
    monkeypatch.setattr(events, "sse_manager", manager)
    monkeypatch.setattr(events, "validate_token", validate)
    monkeypatch.setattr(events.settings, "public_access", True)
    await events.sse_stream(SimpleNamespace(client="test"), token)
    await manager.broadcast("node_updated", {"id": "1"}, visible_to="alice")
    (queue,) = manager._subscribers
    assert queue.qsize() == received


@pytest.mark.parametrize("token, name", [("alice", "n"), ("", None), (None, None)])
async def test_stream_redacts_names_unless_token_was_validated(
    monkeypatch, token, name
):
    async def validate(value):
        return {"sub": value}

    async def is_disconnected():
        return False

    manager = SSEManager()
    monkeypatch.setattr(events, "sse_manager", manager)
    monkeypatch.setattr(events, "validate_token", validate)
    monkeypatch.setattr(events.settings, "public_access", True)
    request = SimpleNamespace(client="test", is_disconnected=is_disconnected)
    stream = (await events.sse_stream(request, token)).body_iterator
    await manager.broadcast("node_updated", {"id": "1", "name": "n", "by": name or "b"})
    message = json.loads((await anext(stream)).removeprefix("data: "))
    await stream.aclose()
    assert message["data"] == {"id": "1", "name": name, "by": name}


async def test_empty_token_is_rejected_without_public_access(monkeypatch):
    monkeypatch.setattr(events.settings, "public_access", False)
    with pytest.raises(HTTPException) as exc:
        await events.sse_stream(SimpleNamespace(client="test"), "")
    assert exc.value.status_code == 401


async def test_quarantined_events_are_visible_to_nobody(client, add_events):
    await add_events("")
    for user in ("alice", "", None):
        client.user = user
        assert (await client.get(URL)).json() == [], user
    manager = SSEManager()
    queues = [manager.connect(user) for user in ("alice", "", None)]
    await manager.broadcast("node_updated", {"id": "1"}, visible_to="")
    assert [q.qsize() for q in queues] == [0, 0, 0]
