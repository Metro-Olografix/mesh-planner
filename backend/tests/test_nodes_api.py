"""API tests for node CRUD: draft privacy, partial updates and events."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import InvalidRequestError

from app.api.nodes import _load_node
from app.models.coverage_cache import CoverageCache
from app.models.node import Node
from app.models.node_event import NodeEvent
from app.schemas.node import NodeUpdate
from app.services.sse import sse_manager

pytestmark = pytest.mark.asyncio


class Listeners:
    """SSE clients of alice, bob and an anonymous visitor."""

    def __init__(self):
        self.queues = {s: sse_manager.connect(s) for s in ("alice", "bob", None)}

    def drain(self) -> dict:
        """Return the (type, name) pairs received by each client since last time."""
        received = {}
        for sub, q in self.queues.items():
            msgs = [json.loads(q.get_nowait()) for _ in range(q.qsize())]
            received[sub] = [(m["type"], m["data"]["name"]) for m in msgs]
        return received


@pytest.fixture
def listeners():
    result = Listeners()
    yield result
    for q in result.queues.values():
        sse_manager.disconnect(q)


@pytest.fixture
def create(client, node_payload):
    async def _create(**overrides) -> str:
        resp = await client.post("/api/nodes/", json=node_payload(**overrides))
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    return _create


@pytest.fixture
def stored_events(session_factory):
    async def _events() -> list[NodeEvent]:
        async with session_factory() as db:
            query = select(NodeEvent).order_by(NodeEvent.timestamp)
            return list((await db.execute(query)).scalars())

    return _events


def everyone(*messages) -> dict:
    return {sub: list(messages) for sub in ("alice", "bob", None)}


def only_alice(*messages) -> dict:
    return {"alice": list(messages), "bob": [], None: []}


async def test_created_event_has_node_id(create, stored_events):
    node_id = await create()
    (stored,) = await stored_events()
    assert stored.node_id == node_id


async def test_draft_is_hidden_from_others(client, create):
    draft, public = await create(status="draft"), await create()

    async def listed() -> set[str]:
        return {n["id"] for n in (await client.get("/api/nodes/")).json()}

    assert await listed() == {draft, public}
    client.user = "bob"
    assert await listed() == {public}
    assert (await client.get(f"/api/nodes/{draft}")).status_code == 404


async def test_draft_is_hidden_from_anonymous(client, create, monkeypatch):
    monkeypatch.setattr("app.config.settings.privacy_secret", "s" * 32)
    draft, public = await create(status="draft"), await create()
    client.user = None
    assert [n["id"] for n in (await client.get("/api/nodes/")).json()] == [public]
    assert (await client.get(f"/api/nodes/{draft}")).status_code == 404


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize("missing", [False, True])
async def test_writing_someone_elses_draft_is_404_without_side_effects(
    client, create, stored_events, listeners, method, missing
):
    draft = await create(status="draft", name="secret")
    listeners.drain()

    client.user = "bob"
    target = uuid.uuid4() if missing else draft
    body = {"name": "stolen", "status": "planned"} if method == "PATCH" else None
    resp = await client.request(method, f"/api/nodes/{target}", json=body)
    # Same answer as for an unknown node, so drafts cannot be probed
    assert (resp.status_code, resp.json()) == (404, {"detail": "Node not found"})
    assert listeners.drain() == everyone()
    assert len(await stored_events()) == 1

    client.user = "alice"
    node = (await client.get(f"/api/nodes/{draft}")).json()
    assert (node["name"], node["status"]) == ("secret", "draft")


async def test_only_creator_can_make_a_node_a_draft(client, create, listeners):
    node_id = await create(name="tower")
    listeners.drain()
    client.user = "bob"
    resp = await client.patch(
        f"/api/nodes/{node_id}", json={"status": "draft", "name": "x"}
    )
    assert resp.status_code == 403
    assert listeners.drain() == everyone()
    assert (await client.get(f"/api/nodes/{node_id}")).json()["name"] == "tower"


async def test_shared_nodes_stay_editable_by_any_user(client, create):
    node_id = await create()
    client.user = "bob"
    resp = await client.patch(f"/api/nodes/{node_id}", json={"status": "deployed"})
    assert (resp.status_code, resp.json()["status"]) == (200, "deployed")
    assert (await client.delete(f"/api/nodes/{node_id}")).status_code == 204


async def test_draft_events_are_private(client, create, stored_events, listeners):
    draft = await create(status="draft", name="d")
    assert listeners.drain() == only_alice(("node_created", "d"))
    await client.patch(f"/api/nodes/{draft}", json={"notes": "n"})
    assert listeners.drain() == only_alice(("node_updated", "d"))
    await client.delete(f"/api/nodes/{draft}")
    assert listeners.drain() == only_alice(("node_deleted", "d"))
    assert [e.visible_to for e in await stored_events()] == ["alice"] * 3


async def test_shared_node_events_are_public(client, create, stored_events, listeners):
    node_id = await create(name="p")
    await client.patch(f"/api/nodes/{node_id}", json={"notes": "n"})
    await client.delete(f"/api/nodes/{node_id}")
    assert listeners.drain() == everyone(
        ("node_created", "p"), ("node_updated", "p"), ("node_deleted", "p")
    )
    assert [e.visible_to for e in await stored_events()] == [None] * 3


@pytest.mark.parametrize("status", ["planned", "deployed"])
async def test_node_vanishes_for_others_when_it_becomes_a_draft(
    client, create, stored_events, listeners, status
):
    node_id = await create(status=status, name="old")
    listeners.drain()
    resp = await client.patch(
        f"/api/nodes/{node_id}", json={"status": "draft", "name": "private"}
    )
    assert resp.status_code == 200
    # Others learn neither that it is a draft now nor its new name
    assert listeners.drain() == {
        "alice": [("node_updated", "private")],
        "bob": [("node_deleted", "old")],
        None: [("node_deleted", "old")],
    }
    assert (await stored_events())[-1].visible_to == "alice"


async def test_publishing_a_draft_is_public(client, create, stored_events, listeners):
    draft = await create(status="draft", name="d")
    listeners.drain()
    await client.patch(f"/api/nodes/{draft}", json={"status": "planned"})
    assert listeners.drain() == everyone(("node_updated", "d"))
    assert [e.visible_to for e in await stored_events()] == ["alice", None]


async def test_nullable_fields_can_be_cleared(client, create):
    node_id = await create(notes="old", antenna_gain_dbi=5.0)
    resp = await client.patch(f"/api/nodes/{node_id}", json={"notes": None})
    assert (resp.json()["notes"], resp.json()["antenna_gain_dbi"]) == (None, 5.0)
    resp = await client.patch(f"/api/nodes/{node_id}", json={"antenna_gain_dbi": None})
    assert (resp.status_code, resp.json()["antenna_gain_dbi"]) == (200, None)


async def test_null_is_rejected_for_every_not_null_field(client, create):
    node_id = await create()
    before = (await client.get(f"/api/nodes/{node_id}")).json()
    server_managed = {"id", "created_by", "created_at", "updated_at"}
    required = {
        c.name for c in Node.__table__.columns if not c.nullable
    } - server_managed
    assert len(required) == 10
    for field in required:
        resp = await client.patch(f"/api/nodes/{node_id}", json={field: None})
        assert resp.status_code == 422, field
        assert resp.json()["detail"][0]["loc"] == ["body", field]
    assert (await client.get(f"/api/nodes/{node_id}")).json() == before


@pytest.mark.parametrize("gain, status", [(-30, 200), (-30.1, 422), (None, 200)])
async def test_antenna_gain_lower_bound(client, create, node_payload, gain, status):
    node_id = await create(antenna_gain_dbi=3)
    body = {"antenna_gain_dbi": gain}
    resp = await client.patch(f"/api/nodes/{node_id}", json=body)
    assert resp.status_code == status
    resp = await client.post("/api/nodes/", json=node_payload(**body))
    assert resp.status_code == (201 if status == 200 else status)


async def test_existing_out_of_range_gain_stays_readable(
    client, create, session_factory
):
    node_id = await create()
    async with session_factory() as db:
        (await db.get(Node, uuid.UUID(node_id))).antenna_gain_dbi = -99
        await db.commit()
    resp = await client.get(f"/api/nodes/{node_id}")
    assert (resp.status_code, resp.json()["antenna_gain_dbi"]) == (200, -99)


async def test_changing_hardware_returns_the_new_profile(client, create):
    node_id = await create(hardware_id="hw-137")
    resp = await client.patch(f"/api/nodes/{node_id}", json={"hardware_id": "hw-120"})
    assert resp.status_code == 200
    assert resp.json()["hardware"]["id"] == resp.json()["hardware_id"] == "hw-120"


async def test_unknown_hardware_is_rejected(
    client, create, node_payload, stored_events
):
    node_id = await create()
    body = {"hardware_id": "nope"}
    create_resp = await client.post("/api/nodes/", json=node_payload(**body))
    update_resp = await client.patch(f"/api/nodes/{node_id}", json=body)
    for resp in (create_resp, update_resp):
        assert (resp.status_code, resp.json()) == (
            422,
            {"detail": "Unknown hardware_id"},
        )
    assert len((await client.get("/api/nodes/")).json()) == 1
    assert len(await stored_events()) == 1


@pytest.fixture
def add_coverage(session_factory):
    async def _add(node_id: str, status: str = "completed") -> None:
        async with session_factory() as db:
            db.add(CoverageCache(node_id=uuid.UUID(node_id), status=status))
            await db.commit()

    return _add


@pytest.mark.parametrize("status", ["completed", "failed"])
@pytest.mark.parametrize("gain", [None, 5.5])
async def test_rename_with_all_fields_sent_keeps_coverage(
    client, create, add_coverage, status, gain
):
    fields = {"lat": 42.123456789, "antenna_gain_dbi": gain, "sim_radius_km": 12}
    node_id = await create(**fields)
    await add_coverage(node_id, status)
    node = (await client.get(f"/api/nodes/{node_id}")).json()
    body = {key: node[key] for key in NodeUpdate.model_fields} | {"name": "renamed"}
    resp = await client.patch(f"/api/nodes/{node_id}", json=body)
    assert resp.status_code == 200
    assert (resp.json()["name"], resp.json()["coverage_status"]) == ("renamed", status)


@pytest.mark.parametrize("status", ["completed", "failed"])
@pytest.mark.parametrize(
    "change",
    [
        {"lat": 42.36},
        {"lon": 14.41},
        {"height_m": 6},
        {"hardware_id": "hw-120"},
        {"antenna_gain_dbi": None},
        {"sim_radius_km": 11},
        {"environment": "urban"},
        {"high_resolution": False},
    ],
    ids=lambda change: next(iter(change)),
)
async def test_real_rf_change_invalidates_coverage(
    client, create, add_coverage, status, change
):
    node_id = await create(antenna_gain_dbi=5)
    await add_coverage(node_id, status)
    resp = await client.patch(f"/api/nodes/{node_id}", json=change)
    assert resp.json()["coverage_status"] == "invalidated"


async def test_edit_during_a_run_still_reports_processing(
    client, create, add_coverage, session_factory
):
    node_id = await create()
    await add_coverage(node_id, "processing")
    resp = await client.patch(f"/api/nodes/{node_id}", json={"height_m": 9})
    assert resp.json()["coverage_status"] == "processing"
    async with session_factory() as db:
        cache = (await db.execute(select(CoverageCache))).scalar_one()
    assert cache.invalidated


async def test_coverage_revision_is_returned(client, create):
    node_id = await create()
    url = f"/api/nodes/{node_id}"
    assert (await client.get(url)).json()["coverage_computed_at"] is None
    await client.post(f"/api/coverage/{node_id}/compute")
    first = (await client.get(url)).json()["coverage_computed_at"]
    await client.post(f"/api/coverage/{node_id}/compute")
    assert None is not first != (await client.get(url)).json()["coverage_computed_at"]


async def test_lora_preset_keeps_coverage(client, create, add_coverage):
    node_id = await create()
    await add_coverage(node_id, "completed")
    resp = await client.patch(
        f"/api/nodes/{node_id}", json={"lora_preset": "LONG_FAST"}
    )
    assert resp.json()["lora_preset"] == "LONG_FAST"
    assert resp.json()["coverage_status"] == "completed"


async def test_geotiff_is_never_loaded(client, create, session_factory):
    node_id = await create()
    async with session_factory() as db:
        db.add(
            CoverageCache(
                node_id=uuid.UUID(node_id), status="completed", geotiff=b"blob"
            )
        )
        await db.commit()
        engine = db.bind.sync_engine
    async with session_factory() as db:
        node = await _load_node(db, uuid.UUID(node_id), "alice")
        with pytest.raises(InvalidRequestError, match="raiseload"):
            node.coverage.geotiff

    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(conn, cursor, statement, *args):
        statements.append(statement)

    url = f"/api/nodes/{node_id}"
    assert (await client.get("/api/nodes/")).json()[0]["coverage_status"] == "completed"
    assert (await client.get(url)).json()["coverage_status"] == "completed"
    resp = await client.patch(url, json={"height_m": 9})
    assert resp.json()["coverage_status"] == "invalidated"
    async with session_factory() as db:
        assert (await db.execute(select(CoverageCache.status))).scalar() == "completed"
    assert (await client.delete(url)).status_code == 204

    assert any("coverage_cache" in s for s in statements)
    assert not [s for s in statements if "geotiff" in s]
    async with session_factory() as db:
        assert (await db.execute(select(CoverageCache.id))).first() is None
