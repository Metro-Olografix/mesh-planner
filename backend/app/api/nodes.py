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
from app.models.hardware_profile import HardwareProfile
from app.models.node import Node, NodeStatus
from app.models.node_event import NodeEvent
from app.schemas.node import NodeCreate, NodeOut, NodePublicOut, NodeUpdate
from app.services.sse import sse_manager
from app.utils.privacy import fuzz_coords

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/nodes", tags=["nodes"])

# Fields that invalidate the coverage cache when changed. lora_preset is not one:
# it only matters for the SNR, which the pathfinder computes on each request.
_RF_FIELDS = {
    "lat",
    "lon",
    "height_m",
    "hardware_id",
    "antenna_gain_dbi",
    "sim_radius_km",
    "environment",
    "high_resolution",
}


# Everything the serializers need; the GeoTIFF blob is never read here
_LOAD_OPTIONS = (
    selectinload(Node.hardware),
    selectinload(Node.coverage).defer(CoverageCache.geotiff, raiseload=True),
)


async def _load_node(
    db: AsyncSession, node_id: UUID, user_sub: str | None, for_update: bool = False
) -> Node:
    """Load a node, raising 404 if it is missing or someone else's draft.

    With for_update the row stays locked until commit, so that the access check
    still holds when the change is written.
    """
    query = select(Node).where(Node.id == node_id).options(*_LOAD_OPTIONS)
    if for_update:
        query = query.with_for_update()
    result = await db.execute(query)
    node = result.scalar_one_or_none()
    if not node or not can_access_node(node, user_sub):
        raise HTTPException(status_code=404, detail="Node not found")
    return node


async def _check_hardware(db: AsyncSession, hardware_id: str) -> None:
    if await db.get(HardwareProfile, hardware_id) is None:
        raise HTTPException(status_code=422, detail="Unknown hardware_id")


def _coverage_status(node: Node) -> str | None:
    cov = node.coverage
    if cov is None:
        return None
    # An active run is reported as such even if its result will be discarded
    if cov.invalidated and cov.status != "processing":
        return "invalidated"
    return cov.status


def _serialize(node: Node) -> NodeOut:
    return NodeOut.model_validate(
        {
            **node.__dict__,
            "coverage_status": _coverage_status(node),
            "coverage_computed_at": node.coverage and node.coverage.computed_at,
        }
    )


def _serialize_public(node: Node) -> NodePublicOut:
    fuzzed_lat, fuzzed_lon = fuzz_coords(node.lat, node.lon, str(node.id))
    return NodePublicOut.model_validate(
        {
            **node.__dict__,
            "lat": fuzzed_lat,
            "lon": fuzzed_lon,
            "coverage_status": _coverage_status(node),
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
    await _check_hardware(db, payload.hardware_id)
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
    await db.flush()
    node = await _load_node(db, node.id, user["sub"])
    response = _serialize(node)
    await db.commit()
    logger.info("Node created: id=%s name='%s' by=%s", node.id, node.name, by)
    await sse_manager.broadcast(
        "node_created",
        {"id": str(node.id), "name": node.name, "by": by},
        visible_to=audience,
    )
    return response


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
    # May call the identity provider, so do it before locking the row
    by = await get_display_name(user["_access_token"], user)
    node = await _load_node(db, node_id, user["sub"], for_update=True)
    update_data = payload.model_dump(exclude_unset=True)
    if update_data.get("status") == NodeStatus.draft and node.created_by != user["sub"]:
        raise HTTPException(
            status_code=403, detail="Only the node's creator can make it a draft"
        )
    if "hardware_id" in update_data:
        await _check_hardware(db, update_data["hardware_id"])
    logger.info(
        "Updating node %s ('%s') by %s — fields: %s",
        node_id,
        node.name,
        by,
        list(update_data.keys()),
    )

    previous_name = node.name
    was_public = event_audience(node) is None
    # Clients may send every field on save, so compare with the stored values
    rf_changed = any(
        getattr(node, key) != update_data[key]
        for key in update_data.keys() & _RF_FIELDS
    )
    for key, value in update_data.items():
        setattr(node, key, value)
    audience = event_audience(node)
    node.updated_at = datetime.utcnow()

    # Invalidate coverage if RF-relevant params changed
    if rf_changed and node.coverage:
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
    await db.flush()
    if "hardware_id" in update_data:
        await db.refresh(node, ["hardware"])
    # Serialize while the row is locked: after the commit someone else may change
    # the node to a state this user must not see
    response = _serialize(node)
    await db.commit()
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
    return response


@router.delete("/{node_id}", status_code=204)
async def delete_node(
    node_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    # May call the identity provider, so do it before locking the row
    by = await get_display_name(user["_access_token"], user)
    node = await _load_node(db, node_id, user["sub"], for_update=True)
    name = node.name
    audience = event_audience(node)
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
