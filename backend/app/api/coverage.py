"""
Coverage API: trigger SPLAT! simulations per node and serve the resulting GeoTIFF.
"""

import asyncio
import io
import logging
import uuid
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy import ColumnElement, select, update

from app.access import accessible_nodes_clause, can_access_node, event_audience
from app.auth import get_current_user
from app.config import settings
from app.database import get_db, AsyncSessionLocal
from app.models.coverage_cache import CoverageCache
from app.models.node import Node
from app.models.coverage_request import CoveragePredictionRequest
from app.services.clutter import resolve_clutter_height
from app.services.pathfinder import (
    COVERAGE_MAX_DBM,
    COVERAGE_MIN_DBM,
    COVERAGE_RX_GAIN_DBI,
)
from app.services.splat import Splat
from app.services.sse import sse_manager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/coverage", tags=["coverage"])

_splat = Splat(
    splat_path=settings.splat_path,
    cache_dir=settings.tile_cache_dir,
    cache_size_gb=settings.tile_cache_gb,
)


# How a run moves through the coverage_cache row of its node:
#   claim    status=processing, invalidated=False, task_id=<new token>
#   finish   status=completed or failed, task_id=None
# A newer claim replaces the token, which makes any older run void. If the node was
# edited or invalidated while a run was computing, its result is discarded:
# failed + invalidated.
# Every change to the row is made while holding a lock on the node row (always
# node first, then cache), and no lock or connection is held while a run computes.


async def _load_node(db: AsyncSession, node_id: UUID) -> Node | None:
    # One statement, so that the node and its raster come from the same snapshot
    result = await db.execute(
        select(Node)
        .where(Node.id == node_id)
        .options(joinedload(Node.hardware), joinedload(Node.coverage))
    )
    return result.scalar_one_or_none()


async def _lock_nodes(db: AsyncSession, *where: ColumnElement[bool]) -> list[Node]:
    """Lock the matching nodes until commit and return their current state.

    Coverage is loaded without the GeoTIFF, which must not be read afterwards.
    """
    result = await db.execute(
        select(Node)
        .where(*where)
        .order_by(Node.id)  # same order for everyone, to avoid deadlocks
        .with_for_update()
        .options(selectinload(Node.coverage).defer(CoverageCache.geotiff))
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def _lock_node(db: AsyncSession, node_id: UUID, user: dict) -> Node:
    """Lock a node, answering 404 if it is missing or someone else's draft."""
    nodes = await _lock_nodes(
        db, Node.id == node_id, accessible_nodes_clause(user["sub"])
    )
    if not nodes:
        raise HTTPException(404, "Node not found")
    return nodes[0]


async def _start_runs(
    db: AsyncSession, nodes: list[Node], background_tasks: BackgroundTasks
) -> None:
    """Claim locked nodes for new runs, commit, and enqueue the runs."""
    runs = []
    for node in nodes:
        if node.coverage is None:
            node.coverage = CoverageCache(id=uuid.uuid4(), node_id=node.id)
        node.coverage.status = "processing"
        node.coverage.invalidated = False
        node.coverage.task_id = str(uuid.uuid4())
        runs.append((node.id, node.coverage.task_id))
    await db.commit()
    for node_id, token in runs:
        background_tasks.add_task(_run_splat, node_id, token)


async def start_missing_runs(
    db: AsyncSession,
    node_ids: list[UUID],
    user: dict,
    background_tasks: BackgroundTasks,
) -> None:
    """Start runs for those nodes that still need one once they are locked."""
    nodes = await _lock_nodes(
        db, Node.id.in_(node_ids), accessible_nodes_clause(user["sub"])
    )
    missing = [n for n in nodes if needs_coverage(n)]
    await _start_runs(db, missing, background_tasks)


def needs_coverage(node: Node) -> bool:
    """True if there is no result for the current parameters and none is coming.

    A failure counts as a result: retrying it with the same parameters is futile.
    """
    cov = node.coverage
    if cov is None:
        return True
    if cov.status == "processing":
        return False
    return cov.invalidated or cov.status not in ("completed", "failed")


async def reset_interrupted_runs() -> None:
    """Release runs that a restart interrupted, so they are computed on demand.

    Call this at startup only, before serving requests: it assumes that no run is
    active, which holds because the application is a single process.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            update(CoverageCache)
            .where(CoverageCache.status == "processing")
            .values(status="failed", invalidated=True, task_id=None)
        )
        await db.commit()
    if result.rowcount:
        logger.info("Reset %d interrupted coverage runs", result.rowcount)


async def _get_node_with_coverage(db: AsyncSession, node_id: UUID, user: dict) -> Node:
    """Load a node, answering 404 if it is missing or someone else's draft."""
    node = await _load_node(db, node_id)
    if node is None or not can_access_node(node, user["sub"]):
        raise HTTPException(404, "Node not found")
    return node


def _raster_params(node: Node) -> tuple:
    """The node fields a coverage raster depends on."""
    return (
        node.lat,
        node.lon,
        node.height_m,
        node.hardware_id,
        node.antenna_gain_dbi,
        node.sim_radius_km,
        node.environment,
        node.high_resolution,
    )


async def _compute_coverage(node: Node) -> bytes:
    """Run SPLAT! for a node, which may be detached, and return the GeoTIFF."""
    hw = node.hardware
    gain = (
        node.antenna_gain_dbi
        if node.antenna_gain_dbi is not None
        else hw.default_antenna_gain_dbi
    )

    # Both the WorldCover lookup and the SPLAT! subprocess block, so they run in
    # a thread pool to keep the async event loop responsive.
    loop = asyncio.get_running_loop()
    environment = getattr(node, "environment", "auto") or "auto"
    clutter_m = await loop.run_in_executor(
        None, resolve_clutter_height, environment, node.lat, node.lon
    )
    logger.info(
        "Node %s: environment=%s → clutter_height=%.1f m",
        node.name,
        environment,
        clutter_m,
    )

    tx_height = max(node.height_m, 1.0)
    if tx_height != node.height_m:
        logger.info(
            "Node %s: height %.2f m raised to %.1f m, the minimum for SPLAT!",
            node.name,
            node.height_m,
            tx_height,
        )

    req = CoveragePredictionRequest(
        lat=node.lat,
        lon=node.lon,
        tx_height=tx_height,
        tx_power=hw.tx_power_dbm,
        tx_gain=gain,
        frequency_mhz=hw.frequency_mhz,
        rx_height=1.5,
        rx_gain=COVERAGE_RX_GAIN_DBI,
        signal_threshold=COVERAGE_MIN_DBM,
        clutter_height=clutter_m,
        radius=(node.sim_radius_km or 10.0) * 1000,
        colormap="plasma",
        min_dbm=COVERAGE_MIN_DBM,
        max_dbm=COVERAGE_MAX_DBM,
        high_resolution=getattr(node, "high_resolution", True),
    )
    return await loop.run_in_executor(None, _splat.coverage_prediction, req)


async def _store_result(
    node_id: UUID, token: str, params: tuple | None, geotiff: bytes | None
) -> None:
    """Persist and broadcast the outcome of a run; geotiff is None if it failed.

    params are the ones the run used, or None if it did not get that far.
    """
    async with AsyncSessionLocal() as db:
        nodes = await _lock_nodes(db, Node.id == node_id)
        if not nodes:
            logger.info("Node %s was deleted, coverage result discarded", node_id)
            return
        node = nodes[0]
        cache = node.coverage
        if cache is None or cache.task_id != token:
            logger.info("Coverage run for node %s was superseded", node_id)
            return
        # The claim cleared invalidated, so if it is set, that happened during the run
        changed = cache.invalidated or _raster_params(node) != params
        if changed and geotiff is not None:
            logger.info("Node %s changed, coverage result discarded", node_id)
            geotiff = None
        cache.geotiff = geotiff
        if geotiff is None:
            cache.status = "failed"
        else:
            cache.status = "completed"
            cache.computed_at = datetime.utcnow()
        # A failure is only retried automatically if the parameters are new
        cache.invalidated = changed
        cache.task_id = None
        event = {"id": str(node_id), "name": node.name, "status": cache.status}
        audience = event_audience(node)
        await db.commit()
        await sse_manager.broadcast("coverage_updated", event, visible_to=audience)


async def _run_splat(node_id: UUID, token: str) -> None:
    """Background task: run SPLAT! and persist GeoTIFF to the coverage_cache table.

    Does nothing if the node was claimed again since this token was issued. Never
    raises, since that would skip the background tasks queued after it.
    """
    params = geotiff = None
    try:
        async with AsyncSessionLocal() as db:
            node = await _load_node(db, node_id)
        if node is None or node.coverage is None or node.coverage.task_id != token:
            logger.info("Coverage run for node %s is obsolete, skipped", node_id)
            return
        params = _raster_params(node)
        geotiff = await _compute_coverage(node)
        logger.info("Coverage computed for node %s", node_id)
    except Exception as exc:
        logger.error("SPLAT! failed for node %s: %s", node_id, exc)
    try:
        await _store_result(node_id, token, params, geotiff)
    except Exception as exc:
        # Do not leave the node in "processing" if only the raster is at fault
        logger.error("Storing coverage failed for node %s: %s", node_id, exc)
        try:
            await _store_result(node_id, token, params, None)
        except Exception:
            logger.exception("Coverage task failed for node %s", node_id)


@router.post("/{node_id}/invalidate", status_code=200)
async def invalidate_coverage(
    node_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Mark the coverage cache as invalidated, forcing a recompute on next request."""
    node = await _lock_node(db, node_id, user)
    if node.coverage:
        node.coverage.invalidated = True
        await db.commit()
        logger.info("Coverage invalidated for node %s by user", node_id)
    else:
        logger.info(
            "Invalidate requested for node %s but no coverage cache exists", node_id
        )
    return {"status": "invalidated", "node_id": str(node_id)}


@router.post("/{node_id}/invalidate_and_recompute", status_code=202)
async def invalidate_and_recompute(
    node_id: UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Invalidate existing coverage and immediately enqueue a fresh SPLAT! computation."""
    node = await _lock_node(db, node_id, user)
    await _start_runs(db, [node], background_tasks)
    logger.info("Coverage invalidated and recompute enqueued for node %s", node_id)
    return {"status": "queued", "node_id": str(node_id)}


@router.post("/{node_id}/compute", status_code=202)
async def trigger_coverage(
    node_id: UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Enqueue a SPLAT! coverage computation for a node."""
    node = await _lock_node(db, node_id, user)
    await _start_runs(db, [node], background_tasks)
    return {"status": "queued", "node_id": str(node_id)}


@router.get("/{node_id}/status")
async def coverage_status(
    node_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    node = await _get_node_with_coverage(db, node_id, user)
    if not node.coverage:
        return {"status": "none"}
    return {
        "status": node.coverage.status,
        "invalidated": node.coverage.invalidated,
        "computed_at": node.coverage.computed_at,
    }


@router.get("/{node_id}/geotiff")
async def get_geotiff(
    node_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Stream the GeoTIFF coverage raster for a node."""
    node = await _get_node_with_coverage(db, node_id, user)
    if not node.coverage or not node.coverage.geotiff:
        raise HTTPException(404, "Coverage data not available — trigger /compute first")
    # Dependencies are cleaned up after the response: do not occupy a pooled
    # connection while a slow client downloads
    await db.close()
    return StreamingResponse(
        io.BytesIO(node.coverage.geotiff),
        media_type="image/tiff",
        headers={"Content-Disposition": f"attachment; filename={node_id}.tif"},
    )


@router.post("/recompute_all", status_code=202)
async def recompute_all_coverage(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Invalidate and recompute coverage for all nodes the user can access."""
    nodes = await _lock_nodes(db, accessible_nodes_clause(user["sub"]))
    await _start_runs(db, nodes, background_tasks)
    logger.info("Recompute-all triggered for %d nodes", len(nodes))
    return {"status": "queued", "nodes_queued": len(nodes)}
