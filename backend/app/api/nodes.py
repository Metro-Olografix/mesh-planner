from datetime import datetime
from uuid import UUID, uuid4

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.access import accessible_nodes_clause, can_access_node, event_audience
from app.auth import get_current_user, get_display_name, get_optional_user
from app.database import get_db
from app.models.coverage_cache import CoverageCache
from app.models.node import Node, NodeStatus
from app.models.node_event import NodeEvent
from app.schemas.node import NodeCreate, NodeOut, NodePublicOut, NodeUpdate
from app.services.sse import sse_manager
from app.utils.privacy import fuzz_coords

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/nodes", tags=["nodes"])

# Fields that invalidate the coverage cache when changed
_RF_FIELDS = {
    "lat",
    "lon",
    "height_m",
    "hardware_id",
    "antenna_gain_dbi",
    "sim_radius_km",
    "environment",
    "lora_preset",
    "high_resolution",
}


# Everything the serializers need; the GeoTIFF blob is never read here
_LOAD_OPTIONS = (
    selectinload(Node.hardware),
    selectinload(Node.coverage).defer(CoverageCache.geotiff, raiseload=True),
)


async def _load_node(db: AsyncSession, node_id: UUID, user_sub: str | None) -> Node:
    """Load a node, raising 404 if it is missing or someone else's draft."""
    result = await db.execute(
        select(Node).where(Node.id == node_id).options(*_LOAD_OPTIONS)
    )
    node = result.scalar_one_or_none()
    if not node or not can_access_node(node, user_sub):
        raise HTTPException(status_code=404, detail="Node not found")
    return node


def _serialize(node: Node) -> NodeOut:
    cov_status: str | None = None
    if node.coverage:
        cov_status = (
            "invalidated" if node.coverage.invalidated else node.coverage.status
        )
    return NodeOut.model_validate({**node.__dict__, "coverage_status": cov_status})


def _serialize_public(node: Node) -> NodePublicOut:
    cov_status: str | None = None
    if node.coverage:
        cov_status = (
            "invalidated" if node.coverage.invalidated else node.coverage.status
        )
    fuzzed_lat, fuzzed_lon = fuzz_coords(node.lat, node.lon, str(node.id))
    return NodePublicOut.model_validate(
        {
            **node.__dict__,
            "lat": fuzzed_lat,
            "lon": fuzzed_lon,
            "coverage_status": cov_status,
        }
    )


@router.get("/")
async def list_nodes(
    db: AsyncSession = Depends(get_db),
    user: dict | None = Depends(get_optional_user),
):
    user_sub = user["sub"] if user else None
    result = await db.execute(
        select(Node)
        .where(accessible_nodes_clause(user_sub))
        .options(*_LOAD_OPTIONS)
        .order_by(Node.created_at.desc())
    )
    nodes = result.scalars().all()
    if user is None:
        # Public mode: no drafts, fuzz coords, strip sensitive fields
        logger.info("Listed %d nodes (public/unauthenticated)", len(nodes))
        return [_serialize_public(n) for n in nodes]
    logger.info("Listed %d nodes visible to %s", len(nodes), user_sub)
    return [_serialize(n) for n in nodes]


@router.post("/", response_model=NodeOut, status_code=201)
async def create_node(
    payload: NodeCreate,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    by = await get_display_name(user["_access_token"], user)
    logger.info("Creating node '%s' by %s", payload.name, by)
    # The event below needs the ID before the column default would set it
    node = Node(id=uuid4(), **payload.model_dump(), created_by=user["sub"])
    audience = event_audience(node)
    db.add(node)
    db.add(
        NodeEvent(
            event_type="node_created",
            node_id=str(node.id),
            node_name=payload.name,
            by=by,
            visible_to=audience,
        )
    )
    await db.commit()
    node = await _load_node(db, node.id, user["sub"])
    logger.info("Node created: id=%s name='%s' by=%s", node.id, node.name, by)
    await sse_manager.broadcast(
        "node_created",
        {"id": str(node.id), "name": node.name, "by": by},
        visible_to=audience,
    )
    return _serialize(node)


@router.get("/{node_id}")
async def get_node(
    node_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict | None = Depends(get_optional_user),
):
    logger.debug("Fetching node %s", node_id)
    node = await _load_node(db, node_id, user["sub"] if user else None)
    if user is None:
        return _serialize_public(node)
    return _serialize(node)


@router.patch("/{node_id}", response_model=NodeOut)
async def update_node(
    node_id: UUID,
    payload: NodeUpdate,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    node = await _load_node(db, node_id, user["sub"])
    update_data = payload.model_dump(exclude_unset=True)
    if update_data.get("status") == NodeStatus.draft and node.created_by != user["sub"]:
        raise HTTPException(
            status_code=403, detail="Only the node's creator can make it a draft"
        )
    by = await get_display_name(user["_access_token"], user)
    logger.info(
        "Updating node %s ('%s') by %s — fields: %s",
        node_id,
        node.name,
        by,
        list(update_data.keys()),
    )

    previous_name = node.name
    was_public = event_audience(node) is None
    for key, value in update_data.items():
        setattr(node, key, value)
    audience = event_audience(node)
    node.updated_at = datetime.utcnow()

    # Invalidate coverage if RF-relevant params changed
    if update_data.keys() & _RF_FIELDS and node.coverage:
        logger.info(
            "RF-relevant fields changed for node %s — invalidating coverage cache",
            node_id,
        )
        node.coverage.invalidated = True

    db.add(
        NodeEvent(
            event_type="node_updated",
            node_id=str(node_id),
            node_name=node.name,
            by=by,
            visible_to=audience,
        )
    )
    await db.commit()
    node = await _load_node(db, node_id, user["sub"])
    await sse_manager.broadcast(
        "node_updated",
        {"id": str(node.id), "name": node.name, "by": by},
        visible_to=audience,
    )
    if was_public and audience is not None:
        # The node just became a draft: make it vanish for everyone else, using
        # the name they already know
        await sse_manager.broadcast(
            "node_deleted",
            {"id": str(node.id), "name": previous_name, "by": by},
            exclude=audience,
        )
    return _serialize(node)


@router.delete("/{node_id}", status_code=204)
async def delete_node(
    node_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    node = await _load_node(db, node_id, user["sub"])
    name = node.name
    audience = event_audience(node)
    by = await get_display_name(user["_access_token"], user)
    logger.info("Deleting node %s ('%s') by %s", node_id, name, by)
    db.add(
        NodeEvent(
            event_type="node_deleted",
            node_id=str(node_id),
            node_name=name,
            by=by,
            visible_to=audience,
        )
    )
    await db.delete(node)
    await db.commit()
    logger.info("Node deleted: id=%s name='%s'", node_id, name)
    await sse_manager.broadcast(
        "node_deleted",
        {"id": str(node_id), "name": name, "by": by},
        visible_to=audience,
    )
