"""
Public coverage simulation endpoint for unauthenticated users.
No auth, no persistence — GeoTIFF is returned directly in the response.
"""

import asyncio
import io
import ipaddress
import logging
import threading
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.config import settings
from app.database import get_db
from app.models.hardware_profile import HardwareProfile
from app.models.coverage_request import CoveragePredictionRequest
from app.services.clutter import resolve_clutter_height
from app.services.pathfinder import COVERAGE_RX_GAIN_DBI
from app.services.splat import Splat

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/try", tags=["try"])

# Colour range above the hardware's sensitivity. These rasters are only displayed,
# so unlike node coverage they need no common scale.
_DISPLAY_RANGE_DB = 50.0

_splat = Splat(
    splat_path=settings.splat_path,
    cache_dir=settings.tile_cache_dir,
    cache_size_gb=settings.tile_cache_gb,
)

# ── Concurrency guard ────────────────────────────────────────────────────────
# Limits simultaneous SPLAT! processes and land-cover lookups of this endpoint.
# NOTE: in-process only — does not coordinate across multiple workers/replicas.
_semaphore = asyncio.Semaphore(settings.try_max_concurrent)

# ── Rate limiter (in-memory sliding window by client IP) ─────────────────────
# Sufficient for a single-process deployment. If you run multiple uvicorn
# workers or replicas, replace this with a shared Redis counter.
_rate_lock = threading.Lock()
_rate_buckets: dict[str, list[float]] = {}


def _check_rate_limit(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - 3600.0
    with _rate_lock:
        timestamps = [t for t in _rate_buckets.get(ip, []) if t > cutoff]
        if len(timestamps) >= settings.try_rate_limit_per_hour:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Rate limit reached. You can run up to "
                    f"{settings.try_rate_limit_per_hour} simulations per hour."
                ),
                headers={"Retry-After": "3600"},
            )
        timestamps.append(now)
        _rate_buckets[ip] = timestamps


# ── Client IP ────────────────────────────────────────────────────────────────
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_trusted_proxies(value: str) -> list[_IPNetwork]:
    networks = []
    for entry in filter(None, (part.strip() for part in value.split(","))):
        try:
            networks.append(ipaddress.ip_network(entry))
        except ValueError as exc:
            raise ValueError(
                f"Invalid TRUSTED_PROXIES entry {entry!r}, "
                f"expected comma-separated IPs or CIDRs: {exc}"
            ) from exc
    return networks


# Parsed at import time so that a bad value stops the application at startup
_trusted_proxies = _parse_trusted_proxies(settings.trusted_proxies)


def _parse_ip(value: str) -> _IPAddress | None:
    """Parse an address, with or without a port. Returns None if malformed."""
    value = value.strip()
    if value.startswith("["):  # [IPv6] or [IPv6]:port
        value = value[1:].partition("]")[0]
    elif value.count(":") == 1:  # IPv4:port
        value = value.partition(":")[0]
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    # Dual-stack sockets report IPv4 peers as ::ffff:a.b.c.d
    return getattr(ip, "ipv4_mapped", None) or ip


def _client_ip(request: Request) -> str:
    """
    Return the client address, using X-Forwarded-For only from trusted proxies.

    Each proxy appends its peer to the header, so the chain is walked from right
    to left up to the first untrusted address: everything before that is supplied
    by the client.

    uvicorn must run with --no-proxy-headers: otherwise it applies the header by
    its own rules first, and request.client is no longer the direct peer.
    """
    peer = request.client.host if request.client else "unknown"
    ip = _parse_ip(peer)
    if ip is None:
        return peer
    chain = ",".join(request.headers.getlist("X-Forwarded-For")).split(",")
    for entry in reversed([e for e in chain if e.strip()]):
        if not any(ip in network for network in _trusted_proxies):
            break
        forwarded = _parse_ip(entry)
        if forwarded is None:
            break  # malformed: stay with the last address that is known
        ip = forwarded
    return str(ip)


# ── Request model ────────────────────────────────────────────────────────────
class TrySimulationRequest(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    hardware_id: str
    height_m: float = Field(default=3.0, ge=1.0, le=30.0)
    environment: Literal["auto", "urban", "suburban", "rural", "open"] = "auto"
    lora_preset: Literal[
        "SHORT_FAST",
        "SHORT_SLOW",
        "MEDIUM_FAST",
        "MEDIUM_SLOW",
        "LONG_FAST",
        "LONG_SLOW",
        "VERY_LONG_SLOW",
    ] = "MEDIUM_FAST"


# ── Endpoint ─────────────────────────────────────────────────────────────────
@router.post("/simulate")
async def try_simulate(
    body: TrySimulationRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Run a constrained SPLAT! RF propagation simulation and return the
    GeoTIFF directly. No authentication or persistence required.
    Radius is capped at try_max_radius_km (default 3 km).
    """
    client_ip = _client_ip(request)
    _check_rate_limit(client_ip)

    result = await db.execute(
        select(HardwareProfile).where(HardwareProfile.id == body.hardware_id)
    )
    hw = result.scalar_one_or_none()
    if not hw:
        raise HTTPException(404, f"Hardware profile '{body.hardware_id}' not found")

    tx_power = hw.tx_power_dbm
    tx_gain = hw.default_antenna_gain_dbi
    frequency = hw.frequency_mhz
    sensitivity = hw.rx_sensitivity_dbm
    # Return the pooled connection: waiting and simulating can take minutes
    await db.close()

    # The WorldCover lookup blocks, so it runs in a thread pool like SPLAT! below
    loop = asyncio.get_running_loop()
    async with _semaphore:
        clutter_m = await loop.run_in_executor(
            None, resolve_clutter_height, body.environment, body.lat, body.lon
        )
    logger.info(
        "Try simulate: ip=%s hw=%s env=%s preset=%s → clutter=%.1fm",
        client_ip,
        body.hardware_id,
        body.environment,
        body.lora_preset,
        clutter_m,
    )

    req = CoveragePredictionRequest(
        lat=body.lat,
        lon=body.lon,
        tx_height=max(body.height_m, 1.0),
        tx_power=tx_power,
        tx_gain=tx_gain,
        frequency_mhz=frequency,
        rx_height=1.5,
        rx_gain=COVERAGE_RX_GAIN_DBI,
        signal_threshold=sensitivity,
        clutter_height=clutter_m,
        radius=settings.try_max_radius_km * 1000,
        colormap="plasma",
        min_dbm=sensitivity,
        max_dbm=sensitivity + _DISPLAY_RANGE_DB,
        high_resolution=False,
    )

    async with _semaphore:
        try:
            geotiff = await loop.run_in_executor(None, _splat.coverage_prediction, req)
        except Exception as exc:
            logger.error("Try simulation failed for ip=%s: %s", client_ip, exc)
            raise HTTPException(500, "Simulation failed. Please try again.")

    return StreamingResponse(
        io.BytesIO(geotiff),
        media_type="image/tiff",
        headers={"Content-Disposition": "attachment; filename=coverage.tif"},
    )
