from nkz_platform_sdk.auth import require_auth, AuthContext
"""
GIS Routing - Sync API with WatermelonDB protocol and route generation.

Provides WatermelonDB-compatible GET/POST /sync endpoints for delta-based
offline sync, plus the existing POST /routing/generate endpoint with
Orion-LD persistence.
"""

import asyncio
import hashlib
from contextlib import asynccontextmanager
import csv
import json
import logging
import math
import os
import time
import io
from types import SimpleNamespace
from datetime import datetime, timezone
from fastapi import APIRouter, Request, Query, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from fastapi.responses import Response as FastAPIResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from typing import Annotated, Optional, Literal, Union

import httpx
from app.services.sync_service import PushRefusedError, SyncService, SyncConflictError
from app.services.context_aliases import names_of
from nkz_platform_sdk.notify_auth import accept_master_from_env, verify_notification
from nkz_platform_sdk.orion import OrionClient
from app.services.timescale_client import TimescaleDBClient
from app.services.export_service import RouteExporter
from app.services.pmtiles_generator import PMTileGenerator
from app.services.parcel_constraints import fetch_parcel_constraints, fetch_tenant_parcels_in_bbox
from app.api.pathfinding_router import build_dem_registry
from app.config import get_settings
from nkz_platform_sdk.crypto import generate_hmac_signature
from app.services.machines import fetch_machine_kinematics
from app.services.coverage.machine_geometry import check_roles, machine_geometry, machine_role
from app.services.coverage.errors import PlanError
from app.services.plan_store import PLAN_STORE
from app.services.pathfinding.job_store import JobStore, JobLimitError
from app.services.coverage.ladder import plan_with_fallbacks, LadderInput
from app.services.coverage.isolated import run_ladder_isolated
from shapely.geometry import mapping
from app.services.exclusion import validate_access_point
from app.services.routing.base import project_polygon_to_utm
from shapely.geometry import Point
from shapely.ops import transform as shp_transform


logger = logging.getLogger(__name__)
router = APIRouter(tags=["routing"])

_PATTERN_ALIASES = {"ab-line": "boustrophedon", "ab-skip": "snake"}


def _relationship_target(entity: dict, key: str) -> str:
    for name in names_of(key):
        rel = entity.get(name, {}) or {}
        target = rel.get("object") or rel.get("value") if isinstance(rel, dict) else None
        if target:
            return str(target)
    return ""


def _machine_role_from_category(category: str) -> str:
    return machine_role(category)


def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _explicit_value(props: dict) -> dict:
    """Classification value as given: value, else mean_value, else (last resort) an explicit
    prescription_rate. A defaulted prescription_rate is never used as a value."""
    for key in ("value", "mean_value", "prescription_rate", "prescriptionRate"):
        raw = props.get(key)
        if raw in (None, ""):
            continue
        try:
            v = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            return {"value": v}
    return {}


def _normalize_external_zone_features(raw_features: list[dict]) -> list[dict]:
    normalized: list[dict] = []
    for idx, feat in enumerate(raw_features):
        if not isinstance(feat, dict):
            continue
        geometry = feat.get("geometry")
        if not isinstance(geometry, dict):
            continue
        properties = feat.get("properties", {}) or {}
        normalized.append(
            {
                "type": "Feature",
                "geometry": geometry,
                "properties": {
                    "zone_id": properties.get("zone_id", properties.get("zoneId", f"ext-{idx + 1}")),
                    "zone_class": str(properties.get("zone_class", properties.get("zoneClass", "external"))),
                    "prescription_rate": _to_float(
                        properties.get("prescription_rate", properties.get("prescriptionRate", 1.0)),
                        1.0,
                    ),
                    **_explicit_value(properties),
                },
            }
        )
    return normalized


def _parse_external_zones_csv(content: str) -> list[dict]:
    """
    Expected columns: geometry (GeoJSON geometry as string), optional zone_id, zone_class, prescription_rate.
    """
    reader = csv.DictReader(io.StringIO(content))
    out: list[dict] = []
    for idx, row in enumerate(reader):
        geom_raw = (row.get("geometry") or "").strip()
        if not geom_raw:
            continue
        try:
            geometry = json.loads(geom_raw)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid CSV geometry at row {idx + 2}: {exc}",
            ) from exc
        out.append(
            {
                "type": "Feature",
                "geometry": geometry,
                "properties": {
                    "zone_id": (row.get("zone_id") or f"csv-{idx + 1}").strip(),
                    "zone_class": (row.get("zone_class") or "external").strip(),
                    "prescription_rate": _to_float(row.get("prescription_rate"), 1.0),
                    **_explicit_value(row),
                },
            }
        )
    return out


def _pick_trajectory_alternative(
    alternatives: list[dict],
    selected_alternative_id: Optional[str],
    heading_deg: float,
) -> dict:
    if selected_alternative_id:
        for alt in alternatives:
            if alt.get("id") == selected_alternative_id:
                return alt
    for alt in alternatives:
        if abs(float(alt.get("heading_deg", 0)) - heading_deg) < 0.01:
            return alt
    return alternatives[0]



@router.get("/health")
async def api_health_check():
    return {"status": "healthy", "service": "gis-routing", "version": get_settings().app_version}

@router.get("/parcels")
async def list_parcels(request: Request, auth: AuthContext = require_auth()):
    """List AgriParcel entities for the authenticated tenant."""
    tenant_id = auth.tenant_id
    if not tenant_id or tenant_id == "default":
        raise HTTPException(status_code=404, detail="Tenant not found")
    settings = get_settings()
    orion = OrionClient(
        tenant_id,
        base_url=settings.context_broker_url,
        context_url=settings.ngsi_ld_context,
    )
    try:
        entities = await orion.query_entities(
            "AgriParcel", attrs="name,location,area,ownedBy,dateCreated",
            limit=200,
        )
        return [
            {
                "id": e.get("id", ""),
                "name": (e.get("name", {}) or {}).get("value", ""),
                "location": (e.get("location", {}) or {}).get("value"),
                "area": (e.get("area", {}) or {}).get("value"),
                "ownedBy": (e.get("ownedBy", {}) or {}).get("object", ""),
            }
            for e in entities
        ]
    finally:
        await orion.close()

_CONTEXT_MAX_SIDE_DEG = 0.2
_CONTEXT_TTL_S = 60.0
_CONTEXT_CACHE_MAX = 256
_CONTEXT_CACHE: dict[tuple, tuple[float, list]] = {}
_context_clock = time.monotonic


async def _context_parcels(tenant_id: str, bbox: tuple) -> list:
    """The tenant's parcels in bbox, cached per tenant + bbox for 60 s (a pan re-asks every ~400 ms
    and each read pages through all of the tenant's parcels). Only the map context is cached; A-B
    searches always read fresh."""
    now = _context_clock()
    for k in [k for k, (at, _p) in _CONTEXT_CACHE.items() if now - at >= _CONTEXT_TTL_S]:
        del _CONTEXT_CACHE[k]
    key = (tenant_id, bbox)
    hit = _CONTEXT_CACHE.get(key)
    if hit is not None:
        return hit[1]
    parcels = await fetch_tenant_parcels_in_bbox(tenant_id, bbox)
    while len(_CONTEXT_CACHE) >= _CONTEXT_CACHE_MAX:
        del _CONTEXT_CACHE[min(_CONTEXT_CACHE, key=lambda k: _CONTEXT_CACHE[k][0])]
    _CONTEXT_CACHE[key] = (now, parcels)
    return parcels


@router.get("/parcels/context")
async def parcels_context(bbox: str = Query(..., description="minLon,minLat,maxLon,maxLat"),
                          auth: AuthContext = require_auth()):
    """Light parcel context for a map area: geometry, gate and no-go zones of the tenant's parcels."""
    tenant_id = auth.tenant_id
    if not tenant_id or tenant_id == "default":
        raise HTTPException(status_code=404, detail="Tenant not found")
    try:
        min_lon, min_lat, max_lon, max_lat = (float(v) for v in bbox.split(","))
        valid = (min_lon < max_lon and min_lat < max_lat and
                 all(math.isfinite(v) for v in (min_lon, min_lat, max_lon, max_lat)))
    except ValueError:
        valid = False
    if not valid:
        raise PlanError("BBOX_INVALID", "bbox must be minLon,minLat,maxLon,maxLat with min < max")
    if max_lon - min_lon > _CONTEXT_MAX_SIDE_DEG or max_lat - min_lat > _CONTEXT_MAX_SIDE_DEG:
        raise PlanError("AREA_TOO_LARGE", "The requested area is too large",
                        {"max_side_deg": _CONTEXT_MAX_SIDE_DEG})
    parcels = await _context_parcels(tenant_id, (min_lon, min_lat, max_lon, max_lat))
    return {"parcels": [
        {
            "id": p["id"],
            "name": p["name"],
            "geometry": p["geometry"],
            "access_point": ({"type": "Point", "coordinates": list(p["access_point"])}
                             if p["access_point"] else None),
            "zones": [mapping(z) for z in p["zones"]],
        }
        for p in parcels if p["geometry"] is not None
    ]}


@router.get("/parcels/{parcel_id}/geometry")
async def get_parcel_geometry(request: Request, parcel_id: str, auth: AuthContext = require_auth()):
    """Get the full geometry (GeoJSON) of a specific AgriParcel."""
    tenant_id = auth.tenant_id
    if not tenant_id or tenant_id == "default":
        raise HTTPException(status_code=404, detail="Tenant not found")
    settings = get_settings()
    orion = OrionClient(
        tenant_id,
        base_url=settings.context_broker_url,
        context_url=settings.ngsi_ld_context,
    )
    try:
        entity = await orion.get_entity(parcel_id)
        if not entity:
            raise HTTPException(status_code=404, detail="Parcel not found")
        location_val = (entity.get("location", {}) or {}).get("value")
        if not location_val:
            raise HTTPException(status_code=404, detail="Parcel has no geometry")
        return {
            "id": entity.get("id", ""),
            "name": (entity.get("name", {}) or {}).get("value", ""),
            "geometry": location_val,
        }
    finally:
        await orion.close()

@router.get("/equipment")
async def list_equipment(request: Request, auth: AuthContext = require_auth()):
    """List ManufacturingMachine entities (tractors/implements) for the tenant."""
    tenant_id = auth.tenant_id
    if not tenant_id or tenant_id == "default":
        raise HTTPException(status_code=404, detail="Tenant not found")
    settings = get_settings()
    orion = OrionClient(
        tenant_id,
        base_url=settings.context_broker_url,
        context_url=settings.ngsi_ld_context,
    )
    try:
        entities = await orion.query_entities(
            "ManufacturingMachine",
            attrs=(
                "name,category,description,serialNumber,isobusCompatible,"
                "implementWidth,trackWidth,wheelbase,minTurningRadius,gpsOffsetX,gpsOffsetY,gpsOffsetZ,"
                "hitchType,hitchOffsetX,implementLength,implementOffsetX,steeringType,steeringAxles,dateCreated,"
                "frontHitchOffsetX,mountPosition,implementOffsetY,transportWidth,"
                "guidanceDeviceOffsetX,guidanceDeviceOffsetY"
            ),
            limit=100,
        )
        return [
            {
                "id": e.get("id", ""),
                "name": (e.get("name", {}) or {}).get("value", ""),
                "category": (e.get("category", {}) or {}).get("value", ""),
                "machine_role": _machine_role_from_category((e.get("category", {}) or {}).get("value", "")),
                "description": (e.get("description", {}) or {}).get("value", ""),
                "serialNumber": (e.get("serialNumber", {}) or {}).get("value", ""),
                "isobusCompatible": (e.get("isobusCompatible", {}) or {}).get("value", False),
                "implementWidth": (e.get("implementWidth", {}) or {}).get("value"),
                "trackWidth": (e.get("trackWidth", {}) or {}).get("value"),
                "wheelbase": (e.get("wheelbase", {}) or {}).get("value"),
                "minTurningRadius": (e.get("minTurningRadius", {}) or {}).get("value"),
                "gpsOffsetX": (e.get("gpsOffsetX", {}) or {}).get("value"),
                "gpsOffsetY": (e.get("gpsOffsetY", {}) or {}).get("value"),
                "gpsOffsetZ": (e.get("gpsOffsetZ", {}) or {}).get("value"),
                "hitchType": (e.get("hitchType", {}) or {}).get("value"),
                "hitchOffsetX": (e.get("hitchOffsetX", {}) or {}).get("value"),
                "implementLength": (e.get("implementLength", {}) or {}).get("value"),
                "implementOffsetX": (e.get("implementOffsetX", {}) or {}).get("value"),
                "steeringType": (e.get("steeringType", {}) or {}).get("value"),
                "steeringAxles": (e.get("steeringAxles", {}) or {}).get("value"),
                **{k: (e.get(k, {}) or {}).get("value") for k in (
                    "frontHitchOffsetX", "mountPosition", "implementOffsetY", "transportWidth",
                    "guidanceDeviceOffsetX", "guidanceDeviceOffsetY")},
            }
            for e in entities
        ]
    finally:
        await orion.close()

@router.get("/operations")
async def list_operations(request: Request, limit: int = 20, parcel_id: Optional[str] = None, auth: AuthContext = require_auth()):
    """List route operations (history) for the tenant from Orion-LD."""
    from app.services import operation_store
    tenant_id = auth.tenant_id
    settings = get_settings()
    orion = OrionClient(tenant_id, base_url=settings.context_broker_url,
                       context_url=settings.ngsi_ld_context)
    try:
        return await operation_store.list_operations(orion, tenant_id, parcel_id=parcel_id, limit=limit)
    except Exception as e:
        logger.error("Failed to list operations for tenant %s: %s", tenant_id, e)
        raise HTTPException(status_code=502, detail="Operation store unavailable")
    finally:
        await orion.close()


@router.get("/operations/{operation_id}/plan")
async def get_operation_plan(operation_id: str, auth: AuthContext = require_auth()):
    """The whole operation (route, swaths, gate, zones, VRA, parcel boundary) as a FeatureCollection."""
    from app.services.plan_export import plan_feature_collection
    from app.services.operation_store import _parcel_rel
    from app.services.parcel_constraints import _attr_value
    tenant_id = auth.tenant_id
    settings = get_settings()
    orion = OrionClient(tenant_id, base_url=settings.context_broker_url,
                        context_url=settings.ngsi_ld_context)
    try:
        try:
            entity = await orion.get_entity(operation_id)
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 404:
                logger.error("Failed to get operation %s: %s", operation_id, e)
                raise HTTPException(status_code=502, detail="Operation store unavailable")
            entity = None
        except Exception as e:
            logger.error("Failed to get operation %s: %s", operation_id, e)
            raise HTTPException(status_code=502, detail="Operation store unavailable")
        if not entity or str(entity.get("type", "")).rsplit("/", 1)[-1] != "AgriParcelOperation":
            raise PlanError("OPERATION_NOT_FOUND", "Operation not found", {"operation_id": operation_id})
        parcel_geometry = None
        parcel_unavailable = False
        parcel_id = _parcel_rel(entity)
        is_transit = _attr_value(entity, "operationType") == "transit"
        if parcel_id and not is_transit:
            try:
                parcel = await orion.get_entity(parcel_id)
                loc = ((parcel or {}).get("location") or {}).get("value")
                if isinstance(loc, dict) and loc.get("type") in ("Polygon", "MultiPolygon"):
                    parcel_geometry = loc
                else:
                    parcel_unavailable = True
            except Exception as e:
                parcel_unavailable = True
                logger.warning("Parcel boundary unavailable for plan %s: %s", operation_id, e)
    finally:
        await orion.close()
    return plan_feature_collection(entity, parcel_geometry=parcel_geometry,
                                   parcel_unavailable=parcel_unavailable)


@router.get("/operations/{operation_id}")
async def get_operation(request: Request, operation_id: str, auth: AuthContext = require_auth()):
    """Full operation detail incl. geometry and the inputs needed to re-run."""
    from app.services import operation_store
    tenant_id = auth.tenant_id
    settings = get_settings()
    orion = OrionClient(tenant_id, base_url=settings.context_broker_url,
                       context_url=settings.ngsi_ld_context)
    try:
        detail = await operation_store.get_operation(orion, operation_id, tenant_id)
    except Exception as e:
        logger.error("Failed to get operation %s: %s", operation_id, e)
        raise HTTPException(status_code=502, detail="Operation store unavailable")
    finally:
        await orion.close()
    if detail is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    return detail

VALID_COLLECTIONS = {"parcels", "equipment", "operations"}





def _build_sync_service(tenant_id: str) -> SyncService:
    settings = get_settings()
    orion = OrionClient(tenant_id=tenant_id, base_url=settings.context_broker_url,
                          context_url=settings.ngsi_ld_context)
    ts = TimescaleDBClient(dsn=settings.database_url)
    return SyncService(timescale=ts, orion=orion)


@router.get("/sync")
async def pull_changes(request: Request, collections: str = Query(..., description="Comma-separated collection names"),
    last_pulled_at: int = Query(..., description="Last sync timestamp epoch millis"),
    schema_version: int = Query(..., description="WatermelonDB schema version"),
        auth: AuthContext = require_auth()
):
    col_list = [c.strip() for c in collections.split(",") if c.strip()]
    invalid = set(col_list) - VALID_COLLECTIONS
    if invalid:
        raise HTTPException(status_code=400,
            detail={"error": {"code": "INVALID_COLLECTION",
                              "message": f"Unknown collection(s): {', '.join(sorted(invalid))}"}})
    tenant_id = auth.tenant_id
    sync_svc = _build_sync_service(tenant_id)
    try:
        result = await sync_svc.pull(collections=col_list, tenant_id=tenant_id,
                                      last_pulled_at=last_pulled_at,
                                      schema_version=schema_version)
    except ValueError as e:
        msg = str(e)
        code = "INVALID_SCHEMA" if "INVALID_SCHEMA" in msg else "INVALID_COLLECTION"
        raise HTTPException(status_code=400,
                            detail={"error": {"code": code, "message": msg}})
    return JSONResponse(content=result)


@router.post("/sync")
async def push_changes(request: Request, collections: str = Query(..., description="Comma-separated collection names"),
    auth: AuthContext = require_auth()
):
    col_list = [c.strip() for c in collections.split(",") if c.strip()]
    invalid = set(col_list) - VALID_COLLECTIONS
    if invalid:
        raise HTTPException(status_code=400,
            detail={"error": {"code": "INVALID_COLLECTION",
                              "message": f"Unknown collection(s): {', '.join(sorted(invalid))}"}})
    tenant_id = auth.tenant_id
    # Read raw body
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON body")
    if not body or "changes" not in body:
        raise HTTPException(status_code=400,
            detail={"error": {"code": "INVALID_BODY",
                              "message": "Missing 'changes' in request body"}})
    sync_svc = _build_sync_service(tenant_id)
    try:
        result = await sync_svc.push(collections=col_list, tenant_id=tenant_id,
                                      changes=body["changes"],
                                      last_pulled_at=body.get("last_pulled_at", 0))
    except ValueError as e:
        raise HTTPException(status_code=400,
            detail={"error": {"code": "INVALID_COLLECTION", "message": str(e)}})
    except PushRefusedError as e:
        raise HTTPException(status_code=400,
            detail={"error": {"code": "PUSH_REFUSED", "message": str(e)}})
    except SyncConflictError as e:
        raise HTTPException(status_code=409,
            detail={"error": {"code": "CONFLICT", "message": str(e),
                              "server_timestamp": e.server_timestamp}})
    return JSONResponse(content=result)


class PatternConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    heading_deg: Optional[float] = Field(default=None, ge=0, lt=360)
    width_m: float = Field(default=24, gt=0)
    overlap_pct: float = Field(default=0, ge=0, le=30)
    headland_passes: int = Field(default=1, ge=1, le=3)
    heading_objective: Literal["efficiency", "contour"] = "efficiency"
    turning_radius_m: Optional[float] = Field(default=None, gt=0)


class VRAClass(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_pct: float
    max_pct: float
    rate: float
    label: Optional[str] = Field(default=None, max_length=80)


class VRAConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    source: Literal["orion", "external"] = "orion"
    variable: str = Field(default="NDVI", max_length=40)
    classes: list[VRAClass] = Field(default_factory=list)
    unit: Literal["kg_ha", "l_ha"] = "kg_ha"
    product: str = Field(default="", max_length=80)
    invert: bool = False
    external_features: Optional[dict] = None
    # Zoning of the parcel to use (None = latest automatic) and, for zonings
    # without values (manual treatment zones), one rate per zone id.
    zoning_run_id: Optional[str] = Field(default=None, max_length=120)
    zone_rates: Optional[dict[str, float]] = Field(default=None, max_length=50)
    # Per-zone mode: rate for the part of the parcel outside every zone (required there).
    rest_rate: Optional[float] = Field(default=None, ge=0)
    # Optional display text per zone id, chosen by the client (the backend holds no
    # language text). It replaces the zone label in the prescription and its exports.
    # Keys that match no zone of the prescription are ignored.
    zone_labels: Optional[dict[str, Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=80)]]] = Field(default=None, max_length=50)

    @field_validator("zone_labels")
    @classmethod
    def zone_label_keys_are_ids(cls, value):
        if value is not None and any(not k or len(k) > 200 for k in value):
            raise ValueError("zone_labels keys must be zone ids of 1 to 200 characters")
        return value


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parcel_geometry: dict
    parcel_id: Optional[str] = None
    tractor_id: Optional[str] = None
    implement_id: Optional[str] = None
    pattern: Literal[
        "auto", "boustrophedon", "snake", "spiral", "headland-only",
        "ab-line", "ab-skip",
    ] = "auto"
    pattern_config: PatternConfigRequest = Field(default_factory=PatternConfigRequest)
    operation_type: str = "spraying"
    return_to_access: bool = False
    planned_start_at: Optional[datetime] = None  # ISO 8601 with offset; stored as UTC "...Z"
    planned_end_at: Optional[datetime] = None
    persist: bool = True
    vra: Optional[VRAConfig] = None

    @field_validator("planned_start_at", "planned_end_at")
    @classmethod
    def planned_dates_are_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("planned dates must carry a timezone offset (e.g. Z)")
        return value.astimezone(timezone.utc)


@router.post("/generate")
async def generate_routing_plan(request: Request, body: GenerateRequest, auth: AuthContext = require_auth()):
    """Unified route generation endpoint (Fields2Cover coverage engine)."""
    return await _generate_plan(body, auth)


# Async variant for callers behind a proxy timeout: POST starts, GET polls.
GENERATE_JOBS = JobStore()
# CPU-bound planner runs: two at a time across tenants; the rest stay "queued".
_GENERATE_SLOTS = asyncio.Semaphore(2)


@router.post("/generate/jobs", status_code=202)
async def start_generate_job(body: GenerateRequest, auth: AuthContext = require_auth()):
    try:
        job_id = GENERATE_JOBS.create(auth.tenant_id)
    except JobLimitError:
        raise PlanError("JOBS_LIMIT", "too many route generation jobs running for this tenant",
                        {"max_jobs": GENERATE_JOBS.max_per_tenant})
    task = asyncio.create_task(_run_generate_job(job_id, body, auth))
    _GENERATE_TASKS.add(task)
    task.add_done_callback(_GENERATE_TASKS.discard)
    return {"job_id": job_id, "status": "queued"}


@router.get("/generate/jobs/{job_id}")
async def get_generate_job(job_id: str, auth: AuthContext = require_auth()):
    job = GENERATE_JOBS.get(job_id, auth.tenant_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


_GENERATE_TASKS: set = set()


async def _run_generate_job(job_id: str, body: GenerateRequest, auth: AuthContext) -> None:
    async with _GENERATE_SLOTS:
        GENERATE_JOBS.set(job_id, {"status": "running"})
        started = time.monotonic()
        try:
            result = await _generate_plan(body, auth)
        except PlanError as exc:
            logger.info("generate job %s failed: code=%s tenant_id=%s", job_id, exc.code, auth.tenant_id)
            GENERATE_JOBS.set(job_id, {"status": "failed", "error": exc.to_body(),
                                       "http_status": exc.status})
            return
        except HTTPException as exc:
            logger.warning("generate job %s failed: http=%s tenant_id=%s", job_id, exc.status_code,
                           auth.tenant_id)
            GENERATE_JOBS.set(job_id, {
                "status": "failed", "http_status": exc.status_code,
                "error": {"code": "ENGINE_FAILURE", "detail": str(exc.detail), "params": {}}})
            return
        except Exception:
            logger.exception("generate job %s crashed: tenant_id=%s", job_id, auth.tenant_id)
            GENERATE_JOBS.set(job_id, {
                "status": "failed", "http_status": 500,
                "error": {"code": "ENGINE_FAILURE", "detail": "route generation failed", "params": {}}})
            return
        logger.info("generate job %s completed: tenant_id=%s elapsed=%.1fs", job_id, auth.tenant_id,
                    time.monotonic() - started)
        GENERATE_JOBS.set(job_id, {"status": "completed", "result": result})


async def _generate_plan(body: GenerateRequest, auth: AuthContext) -> dict:
    if body.parcel_geometry.get("type") != "Polygon":
        raise PlanError("INVALID_GEOMETRY", "parcel_geometry must be a GeoJSON Polygon")

    from shapely.geometry import shape
    from app.services.coverage.robot_model import build_robot
    from app.services.coverage.f2c_engine import CoverageConfig

    try:
        wgs84_poly = shape(body.parcel_geometry)
    except (ValueError, TypeError, KeyError) as exc:
        raise PlanError("INVALID_GEOMETRY", "parcel_geometry is not a valid polygon") from exc
    if not wgs84_poly.is_valid:
        wgs84_poly = wgs84_poly.buffer(0)
    if (not wgs84_poly.is_valid or wgs84_poly.is_empty or wgs84_poly.area == 0
            or wgs84_poly.geom_type != "Polygon"):
        raise PlanError("INVALID_GEOMETRY", "parcel_geometry is not a valid polygon")
    pc = body.pattern_config
    pattern = _PATTERN_ALIASES.get(body.pattern, body.pattern)

    tractor, implement = await _resolve_machine(body, auth)
    geom = machine_geometry(tractor, implement)
    machine = {k: v for k, v in (("implementWidth", geom.width), ("trackWidth", geom.track),
                                  ("minTurningRadius", geom.radius), ("steeringType", geom.steering))
               if v not in (None, "")}
    machine.setdefault("implementWidth", pc.width_m)
    robot = build_robot(
        machine,
        overlap_pct=pc.overlap_pct,
        turning_radius_override=pc.turning_radius_m,
        lag_m=geom.d,
        lateral_m=geom.e,
    )
    logger.info("generate: machine geometry d=%.2f e=%.2f width=%s radius=%s warnings=%s parcel_id=%s",
                geom.d, geom.e, geom.width, geom.radius, [w["code"] for w in geom.warnings], body.parcel_id)

    cfg = CoverageConfig(
        pattern=pattern,
        heading_deg=pc.heading_deg,
        headland_passes=pc.headland_passes,
        heading_objective=pc.heading_objective,
        return_to_access=body.return_to_access,
    )
    # Contour: resolve the heading from the terrain here; None lets the engine choose
    # and the reason is reported with the plan.
    contour_warning = None
    if pc.heading_objective == "contour" and pc.heading_deg is None:
        ch = await _resolve_contour_heading(wgs84_poly)
        cfg.heading_deg = ch.heading_deg
        contour_warning = ch.warning
        logger.info("generate: contour heading=%s slope_pct=%s warning=%s parcel_id=%s",
                    ch.heading_deg, ch.slope_pct, ch.warning, body.parcel_id)
    try:
        try:
            constraints = await _load_constraints_wgs84(body.parcel_id, auth.tenant_id)
        except PlanError:
            raise
        except ValueError as exc:
            # _zone_polygons: unreadable / malformed no-go zone on the parcel entity.
            logger.error("generate: invalid no-go zone configuration: parcel_id=%s error=%s",
                         body.parcel_id, exc)
            raise PlanError("INVALID_GEOMETRY",
                            f"parcel configuration has an invalid no-go zone: {body.parcel_id}") from exc
        access_wgs84 = constraints["access_point"]
        zones_wgs84 = constraints["zones"]

        parcel_utm, _crs, to_utm, to_wgs84 = project_polygon_to_utm(wgs84_poly)
        zones_utm = [shp_transform(to_utm, z) for z in zones_wgs84]
        access_utm = None
        if access_wgs84 is not None:
            access_utm = shp_transform(to_utm, Point(access_wgs84[0], access_wgs84[1]))
            validate_access_point(access_utm, parcel_utm, zones_utm, robot.cov_width / 2.0,
                                  to_wgs84=to_wgs84)

        # Fields2Cover is native code: run it in a child process, so a crash in the
        # engine fails this request only and never the server.
        settings = get_settings()
        plan = await run_ladder_isolated(
            LadderInput(parcel_utm=parcel_utm, zones_utm=zones_utm, robot=robot, cfg=cfg,
                        access_utm=access_utm, wgs84_poly=wgs84_poly),
            time_budget_s=settings.LADDER_TIME_BUDGET_S,
            hard_timeout_s=settings.ENGINE_HARD_TIMEOUT_S,
            log_level=settings.log_level,
            target=plan_with_fallbacks,
            tenant_id=auth.tenant_id, parcel_id=body.parcel_id)
        result = plan.to_route_result(to_wgs84, robot.cov_width)
        plan_dict = plan.as_api_dict(to_wgs84, robot.cov_width)
        # Side implement: where the tractor drives, and whether its wheels stay in.
        from app.services.coverage.plan import geojson_wgs84
        from app.services.coverage.tractor_track import tractor_track
        t_lines, t_warnings = tractor_track(plan.swaths, geom.e, (geom.track or 0.0) / 2.0,
                                            parcel_utm, zones_utm)
        # The implement's lateral offset (> 0 right of travel); the tractor runs on the other side.
        plan_dict["implement_lateral_m"] = geom.e
        plan_dict["tractor_swaths"] = ([geojson_wgs84(g, to_wgs84) if g is not None else None for g in t_lines]
                                       if t_lines else None)
        if contour_warning or geom.warnings or t_warnings:
            if plan_dict.get("validation") is None:
                plan_dict["validation"] = {"ok": True, "checks": [], "fallbacks_applied": [],
                                           "warnings": []}
        if contour_warning:
            plan_dict["validation"]["warnings"].append(
                {"code": contour_warning, "geometry": None, "params": {}})
        if geom.warnings:
            plan_dict["validation"]["warnings"].extend(
                {"code": w["code"], "geometry": None, "params": w["params"]} for w in geom.warnings)
        if t_warnings:
            plan_dict["validation"]["warnings"].extend(
                {"code": w.code, "geometry": geojson_wgs84(w.geometry, to_wgs84), "params": w.params}
                for w in t_warnings)
    except PlanError:
        raise
    except Exception as exc:
        logger.exception("generate: route generation failed (pattern=%s, parcel_id=%s)",
                         pattern, body.parcel_id)
        raise PlanError("ENGINE_FAILURE", "route generation failed", {}) from exc

    if body.vra and body.vra.enabled:
        prescription = await _build_vra_prescription(
            body.vra, parcel_id=body.parcel_id, tenant_id=auth.tenant_id,
            swaths_utm=plan.swaths, parcel_utm=parcel_utm, to_utm=to_utm, to_wgs=to_wgs84)
        plan_dict["prescription"] = prescription
        if plan_dict.get("validation") is None:
            plan_dict["validation"] = {"ok": True, "checks": [], "fallbacks_applied": [],
                                       "warnings": []}
        plan_dict["validation"]["warnings"].extend(
            {"code": w["code"], "geometry": None, "params": w["params"]}
            for w in prescription["warnings"])

    operation_id = None
    alert = None
    if body.persist and body.parcel_id:
        operation_id, alert = await _persist_operation(result, body, auth, None, plan_dict)
    persisted = operation_id is not None

    plan_id = None
    if operation_id is None:
        from app.services import operation_store
        entity = operation_store.build_operation_entity(
            op_id=operation_store.new_operation_id(auth.tenant_id), body=body, result=result,
            prescription_map=None, is_template=False, plan=plan_dict,
            planned_start_at=_iso_utc(body.planned_start_at), planned_end_at=_iso_utc(body.planned_end_at))
        entity_bytes = len(json.dumps(entity, separators=(",", ":")).encode("utf-8"))
        if entity_bytes <= operation_store.MAX_ENTITY_BYTES:
            plan_id = _store_plan(auth.tenant_id, operation_id, plan_dict, body, result, alert)
        if plan_id is None:
            # Saving would fail with PLAN_TOO_LARGE (or the store cannot hold it): do not keep it.
            logger.warning("generate: plan not stored, too large to save: tenant_id=%s entity_bytes=%d",
                           auth.tenant_id, entity_bytes)
            if plan_dict.get("validation") is None:
                plan_dict["validation"] = {"ok": True, "checks": [], "fallbacks_applied": [], "warnings": []}
            plan_dict["validation"]["warnings"].append(
                {"code": "PLAN_TOO_LARGE_TO_SAVE", "geometry": None,
                 "params": {"size_kb": round(entity_bytes / 1024)}})
    else:
        plan_id = _store_plan(auth.tenant_id, operation_id, plan_dict, body, result, alert)

    return {
        "success": True,
        "operation_id": operation_id,
        "persisted": persisted,
        "alert": alert,
        "plan": plan_dict,
        "plan_id": plan_id,
    }


def _store_plan(tenant_id: str, operation_id, plan_dict: dict, body: GenerateRequest, result,
                alert: Optional[str] = None) -> Optional[str]:
    return PLAN_STORE.put(tenant_id, {
        "operation_id": operation_id,
        "alert": alert,
        "plan_dict": plan_dict,
        # external_features can be MBs and is not needed to build the entity.
        "body": body.model_dump(exclude={"vra": {"external_features"}}),
        # Only what build_operation_entity reads; the route geometry is in plan_dict.
        "result": SimpleNamespace(swath_count=result.swath_count,
                                  total_distance_m=result.total_distance_m,
                                  metrics=result.metrics)})


async def _vra_zones(vra: VRAConfig, parcel_id, tenant_id: str):
    from app.services.vra.zones import load_zones, external_zones
    if vra.source == "external":
        feats = (vra.external_features or {}).get("features")
        if not feats:
            raise PlanError("INVALID_VRA", "external source needs external_features")
        return external_zones(feats)
    if not parcel_id:
        raise PlanError("INVALID_VRA", "orion source needs a parcel_id")
    return await load_zones(tenant_id, parcel_id, vra.zoning_run_id)


async def _rate_zones(vra: VRAConfig, parcel_id, tenant_id: str) -> list[dict]:
    """Zones of the chosen zoning as {id, label, rank, geometry} for per-zone rates."""
    from shapely.geometry import shape
    from nkz_platform_sdk.gis import group_zonings
    from app.services.vra.zones import load_zone_entities
    if vra.source != "orion":
        raise PlanError("INVALID_VRA", "per-zone rates need a zoning of the parcel")
    if not parcel_id:
        raise PlanError("INVALID_VRA", "orion source needs a parcel_id")
    entities = await load_zone_entities(tenant_id, parcel_id, vra.zoning_run_id)
    out = []
    for zoning in group_zonings(entities):
        for z in zoning.zones:
            try:
                geom = shape(z.geometry) if z.geometry else None
            except Exception:
                geom = None
            out.append({"id": z.id, "label": z.label, "rank": z.rank, "geometry": geom})
    return out


async def _build_vra_prescription(vra: VRAConfig, *, parcel_id, tenant_id: str, swaths_utm,
                                  parcel_utm, to_utm, to_wgs) -> dict:
    from app.services.vra.prescription import build_prescription, build_zone_rate_prescription
    if vra.zone_rates is not None:
        rate_zones = await _rate_zones(vra, parcel_id, tenant_id)
        return await run_in_threadpool(
            lambda: build_zone_rate_prescription(
                zones=rate_zones, zone_rates=vra.zone_rates, rest_rate=vra.rest_rate, unit=vra.unit,
                product=vra.product, swaths_utm=swaths_utm, parcel_utm=parcel_utm,
                to_utm=to_utm, to_wgs=to_wgs, zone_labels=vra.zone_labels))
    zones, _missing = await _vra_zones(vra, parcel_id, tenant_id)
    return await run_in_threadpool(
        lambda: build_prescription(
            zones=zones, classes=[c.model_dump(exclude={"label"}) for c in vra.classes],
            unit=vra.unit, product=vra.product, invert=vra.invert, swaths_utm=swaths_utm,
            parcel_utm=parcel_utm, to_utm=to_utm, to_wgs=to_wgs, zone_labels=vra.zone_labels))


async def _load_parcel_polygon(parcel_id: str, tenant_id: str):
    """WGS84 Polygon of an AgriParcel read from Orion."""
    from shapely.geometry import shape
    settings = get_settings()
    orion = OrionClient(tenant_id, base_url=settings.context_broker_url,
                        context_url=settings.ngsi_ld_context)
    try:
        entity = await orion.get_entity(parcel_id)
    finally:
        await orion.close()
    loc = ((entity or {}).get("location") or {}).get("value")
    try:
        poly = shape(loc)
    except Exception as exc:
        raise PlanError("INVALID_GEOMETRY", f"parcel geometry not found: {parcel_id}") from exc
    if poly.geom_type != "Polygon" or poly.is_empty:
        raise PlanError("INVALID_GEOMETRY", "parcel geometry must be a Polygon")
    return poly if poly.is_valid else poly.buffer(0)


class PrescriptionSwath(BaseModel):
    index: int
    kind: Literal["work", "headland"] = "work"
    geometry: dict


class PrescriptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parcel_id: str
    swaths: list[PrescriptionSwath]
    vra: VRAConfig


@router.post("/prescription")
async def compute_prescription(body: PrescriptionRequest, auth: AuthContext = require_auth()):
    """Stateless class-based prescription for the given swaths (nothing is persisted)."""
    from shapely.geometry import shape
    from app.services.coverage.plan import Swath
    poly = await _load_parcel_polygon(body.parcel_id, auth.tenant_id)
    parcel_utm, _crs, to_utm, to_wgs84 = project_polygon_to_utm(poly)
    swaths = []
    for s in body.swaths:
        try:
            line = shape(s.geometry)
        except Exception as exc:
            raise PlanError("INVALID_GEOMETRY", f"swath {s.index} geometry is not valid") from exc
        if line.geom_type != "LineString":
            raise PlanError("INVALID_GEOMETRY", f"swath {s.index} must be a LineString")
        swaths.append(Swath(index=s.index, kind=s.kind, geometry=shp_transform(to_utm, line)))
    prescription = await _build_vra_prescription(
        body.vra, parcel_id=body.parcel_id, tenant_id=auth.tenant_id, swaths_utm=swaths,
        parcel_utm=parcel_utm, to_utm=to_utm, to_wgs=to_wgs84)
    return {"prescription": prescription}


async def _resolve_machine(body: GenerateRequest, auth: AuthContext) -> tuple[dict | None, dict | None]:
    """Fetch the tractor and the implement (each None when not picked).

    A picked machine that does not exist fails the plan (never the request's default
    width for it); a machine picked in the other role fails with MACHINE_ROLE_MISMATCH.
    """
    async def one(machine_id: str | None) -> dict | None:
        if not machine_id:
            return None
        machine = await fetch_machine_kinematics(machine_id, auth.tenant_id)
        if not machine:
            raise PlanError("MACHINE_WIDTH_MISSING", f"machine not found: {machine_id}")
        return machine

    tractor, implement = await one(body.tractor_id), await one(body.implement_id)
    check_roles(tractor, implement, tractor_id=body.tractor_id, implement_id=body.implement_id)
    return tractor, implement


# Re-export from the shared service so existing monkeypatches on
# `routing._fetch_parcel_constraints` continue to work (Task 7 tests).
_fetch_parcel_constraints = fetch_parcel_constraints


async def _load_constraints_wgs84(parcel_id, tenant_id: str) -> dict:
    """Access point (lon, lat) and exclusion zones (WGS84 polygons) of a parcel."""
    if not parcel_id:
        return {"access_point": None, "zones": []}
    c = await _fetch_parcel_constraints(parcel_id, tenant_id)
    return {"access_point": c["access_point"], "zones": list(c["zones"])}


# At least one native cell of the coarsest source in use (Copernicus, 30 m).
CONTOUR_DEM_MARGIN_M = 30.0


async def _resolve_contour_heading(wgs84_poly):
    """Contour heading of the parcel from the terrain (ContourHeading)."""
    from app.services.coverage.contour import UNAVAILABLE, contour_heading
    # Margin beyond the parcel: a coarse source resampled to 10 m is clamped (flat) in
    # its outer half native cell, which would bias the plane on narrow parcels.
    min_lon, min_lat, max_lon, max_lat = wgs84_poly.bounds
    dlat = CONTOUR_DEM_MARGIN_M / 111320.0
    widest_lat = max(abs(min_lat), abs(max_lat))  # where a degree of longitude is shortest
    dlon = CONTOUR_DEM_MARGIN_M / (111320.0 * max(math.cos(math.radians(widest_lat)), 0.01))
    bbox = (min_lon - dlon, min_lat - dlat, max_lon + dlon, max_lat + dlat)
    grid = await build_dem_registry().fetch_best(bbox, resolution_m=10)
    if not grid:
        return UNAVAILABLE
    return await asyncio.to_thread(contour_heading, grid, wgs84_poly)


def _zones_from_orion(zones: list[dict], parcel_id: str, zone_ids: list[str] | None) -> list[dict]:
    matched = []
    for z in zones:
        ref = _relationship_target(z, "hasAgriParcel")
        if parcel_id not in ref:
            continue
        if zone_ids and z["id"] not in zone_ids:
            continue
        loc = z.get("location", {}).get("value", {})
        if loc:
            matched.append({
                "type": "Feature",
                "geometry": loc,
                "properties": {
                    "zone_id": z.get("zoneId", {}).get("value", z["id"]),
                    "zone_class": z.get("zoneClass", {}).get("value", ""),
                    "prescription_rate": float(z.get("prescriptionRate", {}).get("value", 1.0)),
                },
            })
    return matched


async def _persist_operation(result, body: GenerateRequest, auth: AuthContext,
                             prescription_map: dict | None, plan_dict: dict | None = None,
                             *, strict: bool = False) -> tuple[Optional[str], Optional[str]]:
    """Persist route as AgriParcelOperation in Orion-LD. Returns (operation URN, alert outcome).

    Orion failure: None (reported as persisted=false) unless strict, which raises
    PERSIST_FAILED.
    """
    from app.services import operation_store
    tenant_id = auth.tenant_id
    op_id = operation_store.new_operation_id(tenant_id)
    entity = operation_store.build_operation_entity(
        op_id=op_id, body=body, result=result,
        prescription_map=prescription_map, is_template=False, plan=plan_dict,
        planned_start_at=_iso_utc(body.planned_start_at), planned_end_at=_iso_utc(body.planned_end_at),
    )
    created = await _create_operation_entity(entity, op_id, tenant_id, strict=strict)
    if created is None:
        return None, None
    return created, await _send_alert(entity, tenant_id)


async def _send_alert(entity: dict, tenant_id: str) -> str:
    """Alert for a just-stored operation per the tenant setting: sent | skipped | failed."""
    from app.services.alerts import notify_operation
    settings = get_settings()
    return await notify_operation(
        lambda: OrionClient(tenant_id, base_url=settings.context_broker_url,
                            context_url=settings.ngsi_ld_context),
        tenant_id=tenant_id, module_id=settings.module_id,
        operation_id=entity["id"], operation_type=entity["operationType"]["value"],
        parcel_id=(entity.get("hasAgriParcel") or {}).get("object"))


async def _create_operation_entity(entity: dict, op_id: str, tenant_id: str, *,
                                   strict: bool) -> Optional[str]:
    from app.services import operation_store
    settings = get_settings()
    size = len(json.dumps(entity, separators=(",", ":")).encode("utf-8"))
    if size > operation_store.MAX_ENTITY_BYTES:
        raise PlanError("PLAN_TOO_LARGE", "operation is too large to store",
                        {"size_kb": round(size / 1024)})
    orion = OrionClient(tenant_id, base_url=settings.context_broker_url,
                       context_url=settings.ngsi_ld_context)
    try:
        await orion.create_entity(entity)
        return op_id
    except Exception as exc:
        logger.exception("Failed to persist operation: op_id=%s tenant_id=%s", op_id, tenant_id)
        if strict:
            raise PlanError("PERSIST_FAILED", "operation could not be stored") from exc
        # Reported to the client as persisted=false; the plan itself is still returned.
        return None
    finally:
        await orion.close()


class SavePlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["plan"]
    plan_id: str
    planned_start_at: Optional[datetime] = None
    planned_end_at: Optional[datetime] = None

    _utc = field_validator("planned_start_at", "planned_end_at")(
        GenerateRequest.planned_dates_are_utc.__func__)


class SaveTransitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["transit"]
    job_id: str
    alternative_id: str
    parcel_id: Optional[str] = None
    name: Optional[str] = None
    planned_start_at: Optional[datetime] = None
    planned_end_at: Optional[datetime] = None

    _utc = field_validator("planned_start_at", "planned_end_at")(
        GenerateRequest.planned_dates_are_utc.__func__)


SaveOperationRequest = Annotated[Union[SavePlanRequest, SaveTransitRequest],
                                 Field(discriminator="kind")]


@router.post("/operations")
async def save_operation(body: SaveOperationRequest, auth: AuthContext = require_auth()):
    """Persist a stored work plan or a computed A-B transit as an operation."""
    from app.api.pathfinding_router import JOBS
    from app.services import operation_store

    if body.kind == "plan":
        rec = PLAN_STORE.get(auth.tenant_id, body.plan_id)
        if rec is None:
            raise PlanError("PLAN_EXPIRED", "plan not found or expired; generate it again")
        async with _save_lock(("plan", auth.tenant_id, body.plan_id)):
            if rec.get("operation_id"):
                return {"success": True, "operation_id": rec["operation_id"], "persisted": True,
                        "alert": rec.get("alert")}
            stored = GenerateRequest(**rec["body"])
            if not stored.parcel_id:
                raise PlanError("PARCEL_REQUIRED", "a parcel is required to save an operation")
            update = {}
            if body.planned_start_at is not None:
                update["planned_start_at"] = body.planned_start_at
            if body.planned_end_at is not None:
                update["planned_end_at"] = body.planned_end_at
            gen = stored.model_copy(update=update)
            op_id, alert = await _persist_operation(rec["result"], gen, auth, None,
                                                    rec["plan_dict"], strict=True)
            rec["operation_id"] = op_id
            rec["alert"] = alert
        return {"success": True, "operation_id": op_id, "persisted": True, "alert": alert}

    if not body.parcel_id:
        raise PlanError("PARCEL_REQUIRED", "a destination parcel is required to save a transit")
    job = JOBS.get(body.job_id, auth.tenant_id)
    if job is None:
        raise PlanError("JOB_NOT_FOUND", "Job not found", {"job_id": body.job_id})
    if job.get("status") != "completed":
        raise PlanError("JOB_NOT_READY", "the transit calculation has not completed",
                        {"status": job.get("status")})
    alt = next((a for a in job.get("alternatives", []) if a.get("id") == body.alternative_id), None)
    if alt is None:
        raise PlanError("ALTERNATIVE_NOT_FOUND", "Alternative not found in job",
                        {"alternative_id": body.alternative_id})
    async with _save_lock(("transit", auth.tenant_id, body.job_id, body.alternative_id, body.parcel_id)):
        # Idempotent per destination parcel: saving the same route for another parcel is a new operation.
        saved = alt.setdefault("operation_ids", {})
        if saved.get(body.parcel_id):
            return {"success": True, "operation_id": saved[body.parcel_id], "persisted": True,
                    "alert": alt.get("alerts", {}).get(body.parcel_id)}
        await _require_parcel(body.parcel_id, auth.tenant_id)
        op_id = operation_store.new_operation_id(auth.tenant_id)
        entity = operation_store.build_transit_entity(
            op_id=op_id, parcel_id=body.parcel_id, name=body.name, alternative=alt,
            planned_start_at=_iso_utc(body.planned_start_at),
            planned_end_at=_iso_utc(body.planned_end_at),
            constraints_used=(job.get("report") or {}).get("constraints_used"))
        await _create_operation_entity(entity, op_id, auth.tenant_id, strict=True)
        saved[body.parcel_id] = op_id
        alert = await _send_alert(entity, auth.tenant_id)
        alt.setdefault("alerts", {})[body.parcel_id] = alert
    return {"success": True, "operation_id": op_id, "persisted": True, "alert": alert}


_SAVE_LOCKS: dict[tuple, list] = {}   # key -> [lock, holders and waiters]


@asynccontextmanager
async def _save_lock(key: tuple):
    """One save at a time per plan / transit, so a double click creates one entity.

    The entry is reference-counted: it is dropped only when nobody holds or awaits it, so a
    request arriving while another waits always meets the same lock.
    """
    entry = _SAVE_LOCKS.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _SAVE_LOCKS.pop(key, None)


async def _require_parcel(parcel_id: str, tenant_id: str) -> None:
    settings = get_settings()
    orion = OrionClient(tenant_id, base_url=settings.context_broker_url,
                        context_url=settings.ngsi_ld_context)
    try:
        entity = await orion.get_entity(parcel_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise PlanError("PARCEL_NOT_FOUND", "parcel not found", {"parcel_id": parcel_id}) from exc
        logger.exception("Parcel lookup failed: parcel_id=%s tenant_id=%s", parcel_id, tenant_id)
        raise PlanError("PERSIST_FAILED", "parcel could not be verified") from exc
    except Exception as exc:
        logger.exception("Parcel lookup failed: parcel_id=%s tenant_id=%s", parcel_id, tenant_id)
        raise PlanError("PERSIST_FAILED", "parcel could not be verified") from exc
    finally:
        await orion.close()
    if not entity:
        raise PlanError("PARCEL_NOT_FOUND", "parcel not found", {"parcel_id": parcel_id})


def _iso_utc(value: Optional[datetime]) -> Optional[str]:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value is not None else None


class ExternalZonesIngestRequest(BaseModel):
    format: str = Field(default="geojson", description="Supported: geojson, csv, shapefile, isoxml")
    content: str = Field(..., description="File contents; base64 for shapefile (zip) and isoxml")


@router.post("/zones/external/ingest")
async def ingest_external_zones(body: ExternalZonesIngestRequest, auth: AuthContext = require_auth()):
    fmt = (body.format or "geojson").strip().lower()
    if fmt not in {"geojson", "csv", "shapefile", "isoxml"}:
        raise HTTPException(status_code=400, detail="Unsupported format. Use geojson, csv, shapefile or isoxml.")
    warnings: list[str] = []
    if fmt in {"shapefile", "isoxml"}:
        from app.services.vra import external as ext
        data = ext.decode_content(body.content)
        raw, warnings = ext.parse_shapefile(data) if fmt == "shapefile" else ext.parse_isoxml(data)
        out = _normalize_external_zone_features(raw)
        for f in out:
            # a zone the file gives no value for must not get the normalizer's default rate
            if "value" not in f["properties"]:
                f["properties"].pop("prescription_rate", None)
    elif fmt == "geojson":
        try:
            parsed = json.loads(body.content)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid GeoJSON: {exc}") from exc
        features = parsed.get("features", []) if isinstance(parsed, dict) else []
        out = _normalize_external_zone_features(features)
    else:
        out = _parse_external_zones_csv(body.content)
    if not out:
        raise HTTPException(status_code=400, detail="No valid zone features found in external file.")
    from app.services.vra.zones import distribution, external_zones
    zones, missing = external_zones(out)
    return {
        "success": True,
        "data": {
            "count": len(out),
            "zones": out,
            "warnings": warnings,
            "distribution": distribution(zones, missing, source="external", variable="value"),
        },
    }


class ManualZoningRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parcel_id: str = Field(max_length=300)
    format: Literal["kml", "kmz", "geojson", "shapefile", "isoxml", "drawn"]
    content: str = Field(max_length=8 * 1024 * 1024)
    labels: dict[int, str] = Field(default_factory=dict)


async def _manual_preview(body: ManualZoningRequest, tenant_id: str) -> dict:
    from app.services.vra import manual_zonings as mz
    parcel = await _load_parcel_polygon(body.parcel_id, tenant_id)
    features, warnings = mz.parse(body.format, body.content)
    return mz.preview(features, parcel, warnings)


@router.post("/zonings/manual/preview")
async def preview_manual_zoning(body: ManualZoningRequest, auth: AuthContext = require_auth()):
    """Zones a file or drawing would create, and the features that would be left out."""
    return await _manual_preview(body, auth.tenant_id)


@router.post("/zonings/manual")
async def save_manual_zoning(body: ManualZoningRequest, auth: AuthContext = require_auth()):
    """Save the previewed zones as one new manual zoning of the parcel."""
    from app.services.vra import manual_zonings as mz
    pv = await _manual_preview(body, auth.tenant_id)
    if not pv["zones"]:
        raise PlanError("ZONES_FILE_INVALID", "no polygon inside the parcel",
                        {"rejected": len(pv["rejected"])})
    run_id, entities = mz.zone_entities(auth.tenant_id, body.parcel_id, pv["zones"], body.labels,
                                        mz.new_run_hex(), mz.utcnow())
    await mz.save(auth.tenant_id, body.parcel_id, entities)
    logger.info("manual zoning saved: tenant_id=%s parcel_id=%s run_id=%s zones=%d",
                auth.tenant_id, body.parcel_id, run_id, len(entities))
    return {"run_id": run_id, "zone_count": len(entities)}


@router.delete("/zonings/{parcel_id}/{run_id}")
async def delete_manual_zoning(parcel_id: str, run_id: str, auth: AuthContext = require_auth()):
    """Delete a manual zoning; automatic zonings are refused (409)."""
    from app.services.vra import manual_zonings as mz
    deleted = await mz.delete(auth.tenant_id, parcel_id, run_id)
    logger.info("manual zoning deleted: tenant_id=%s parcel_id=%s run_id=%s zones=%d",
                auth.tenant_id, parcel_id, run_id, deleted)
    return {"run_id": run_id, "deleted": deleted}


@router.get("/tiles")
async def get_offline_tiles(request: Request, parcel_id: str = Query(..., description="Parcel entity ID"),
    auth: AuthContext = require_auth()
):
    tenant_id = auth.tenant_id
    generator = PMTileGenerator()
    cached = generator.get_from_cache(tenant_id, parcel_id)
    if cached is not None:
        sha = hashlib.sha256(cached).hexdigest()
        return FastAPIResponse(
            content=cached,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{parcel_id}_basemap.pmtiles"',
                "X-File-Hash": f"sha256:{sha}",
                "X-Bounding-Box": "0,0,0,0",
                "Cache-Control": "public, max-age=86400",
            },
        )
    return JSONResponse(
        status_code=202,
        content={
            "message": "PMTiles generation started",
            "retry_after_seconds": 60,
        },
        headers={"Retry-After": "60"},
    )


# ── Zoning (AgriManagementZone via Orion-LD, generation via vegetation-prime proxy) ──


def _zone_area_ha(z: dict) -> float:
    """areaHa (vegetation) or area in m2 (manual zonings), else 0."""
    ha = (z.get("areaHa") or {}).get("value")
    if isinstance(ha, (int, float)) and not isinstance(ha, bool):
        return ha
    m2 = (z.get("area") or {}).get("value")
    if isinstance(m2, (int, float)) and not isinstance(m2, bool):
        return round(m2 / 10000.0, 4)
    return 0


@router.get("/zonings/{parcel_id}")
async def list_parcel_zonings(parcel_id: str, auth: AuthContext = require_auth()):
    """Every zoning of the parcel, most recent first; ``is_default`` marks the VRA default."""
    from nkz_platform_sdk.gis import default_zoning
    from app.services.vra.zones import list_zonings_with_levels
    zonings, levels = await list_zonings_with_levels(auth.tenant_id, parcel_id)
    default = default_zoning(zonings)
    ordered = lambda z: sorted(  # noqa: E731
        z.zones, key=lambda zr: (zr.rank is None, zr.rank or 0, zr.id))
    return {"zonings": [{
        "run_id": z.run_id, "method": z.method, "date": z.date, "zone_count": len(z.zones),
        "labels": [zr.label for zr in ordered(z)],
        "levels": [levels.get(zr.id) for zr in ordered(z)],
        "is_default": default is not None and z.run_id == default.run_id,
    } for z in zonings]}


@router.get("/zones/{parcel_id}")
async def get_parcel_zones(request: Request, parcel_id: str,
                           zoning_run_id: Optional[str] = Query(None, max_length=120),
                           auth: AuthContext = require_auth()):
    """Zones of one zoning of the parcel (default: the latest automatic zoning)."""
    from app.services.vra.zones import load_zone_entities, zone_level
    from nkz_platform_sdk.gis import group_zonings
    zones = await load_zone_entities(auth.tenant_id, parcel_id, zoning_run_id)
    refs = {zr.id: zr for zg in group_zonings(zones) for zr in zg.zones}

    matched = []
    for z in zones:
        ref = refs.get(z["id"])
        location = z.get("location", {}).get("value", {})
        matched.append({
            "id": z["id"],
            "zone_id": z.get("zoneId", {}).get("value", ""),
            "zone_class": z.get("zoneClass", {}).get("value", ""),
            "prescription_rate": z.get("prescriptionRate", {}).get("value", 1.0),
            "mean_value": z.get("meanValue", {}).get("value", 0),
            "area_ha": _zone_area_ha(z),
            "geometry": location,
            "label": ref.label if ref else None,
            "rank": ref.rank if ref else None,
            "level": zone_level(z),
        })
    return {"success": True, "data": {"parcel_id": parcel_id, "zones": matched, "count": len(matched)}}


@router.get("/zones/{parcel_id}/distribution")
async def zone_distribution(parcel_id: str, source: Literal["orion"] = "orion",
                            variable: str = Query("NDVI", max_length=40),
                            zoning_run_id: Optional[str] = Query(None, max_length=120),
                            auth: AuthContext = require_auth()):
    """Area-weighted value distribution of one zoning's zones (5 % steps)."""
    from app.services.vra.zones import (
        distribution, load_zone_entities, run_id_of, zones_from_entities)
    entities = await load_zone_entities(auth.tenant_id, parcel_id, zoning_run_id)
    zones, missing = zones_from_entities(entities)
    return {**distribution(zones, missing, source=source, variable=variable),
            "run_id": run_id_of(entities)}


@router.post("/zones/{parcel_id}/generate")
async def generate_vra_zones(request: Request, parcel_id: str, auth: AuthContext = require_auth()):
    """Trigger VRA zone generation via vegetation-prime backend (server-to-server proxy)."""
    tenant_id = auth.tenant_id
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON body")
    n_zones = body.get("n_zones", 8) if isinstance(body, dict) else None
    if isinstance(n_zones, bool) or not isinstance(n_zones, int) or not 2 <= n_zones <= 12:
        raise HTTPException(status_code=422, detail="n_zones must be an integer from 2 to 12")

    # vegetation-prime trusts the identity headers only with the platform signature
    # (HMAC over the forwarded bearer token and the tenant), so sign what is forwarded.
    fwd_headers = {"X-Tenant-ID": tenant_id}
    auth_header = request.headers.get("Authorization")
    if auth_header:
        fwd_headers["Authorization"] = auth_header
    elif request.cookies.get("nkz_token"):
        fwd_headers["Authorization"] = f"Bearer {request.cookies['nkz_token']}"
    user_id = request.headers.get("x-user-id")
    if user_id:
        fwd_headers["X-User-ID"] = user_id
    roles = request.headers.get("x-user-roles")
    if roles:
        fwd_headers["X-User-Roles"] = roles
    secret = os.getenv("HMAC_SECRET", "")
    if secret:
        token = fwd_headers.get("Authorization", "").removeprefix("Bearer ").strip()
        fwd_headers["X-Auth-Signature"] = generate_hmac_signature(secret, token, tenant_id)

    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.post(
                f"http://vegetation-prime-api-service:8000/api/vegetation/jobs/zoning/{parcel_id}",
                json={"n_zones": n_zones},
                headers=fwd_headers,
            )
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as e:
            logger.error("vegetation-prime zoning proxy failed: %s", e)
            raise HTTPException(status_code=502, detail="Zone generation service unavailable")


@router.get("/export/{operation_id}")
async def export_operation(request: Request, operation_id: str, format: str = Query("geojson", description="Export format: isoxml, geojson, gpx, shapefile"),
    auth: AuthContext = require_auth()
):
    from app.services.operation_store import _parcel_rel
    from app.services.parcel_constraints import _attr_value
    tenant_id = auth.tenant_id
    settings = get_settings()
    orion = OrionClient(
        tenant_id,
        base_url=settings.context_broker_url, context_url=settings.ngsi_ld_context
    )
    entity = await orion.get_entity(operation_id)
    await orion.close()
    if not entity:
        raise HTTPException(status_code=404, detail="Operation not found")
    location = entity.get("location", {}).get("value", {})
    if entity.get("operationType", {}).get("value") == "transit" and format in ("isoxml", "shapefile"):
        raise PlanError("EXPORT_NOT_SUPPORTED",
                        f"transit operations cannot be exported as {'ISOXML' if format == 'isoxml' else 'shapefile'}",
                        {"format": format})
    op_record = {
        "id": entity["id"],
        "name": entity.get("name", {}).get("value", ""),
        "operation_type": entity.get("operationType", {}).get("value", ""),
        "ab_line_geojson": json.dumps(location) if location else "{}",
        "implement_width": _attr_value(entity, "implementWidth"),
        "vra_enabled": entity.get("vraEnabled", {}).get("value", False),
        "prescription": _attr_value(entity, "prescription"),
    }
    swaths_fc = _attr_value(entity, "swaths")
    if isinstance(swaths_fc, dict) and swaths_fc.get("features"):
        op_record["swaths"] = swaths_fc["features"]
    if format == "isoxml":
        parcel_id = _parcel_rel(entity)
        if parcel_id:
            try:
                orion = OrionClient(tenant_id, base_url=settings.context_broker_url,
                                    context_url=settings.ngsi_ld_context)
                try:
                    parcel = await orion.get_entity(parcel_id)
                finally:
                    await orion.close()
                loc = ((parcel or {}).get("location") or {}).get("value")
                if isinstance(loc, dict):
                    op_record["parcel_geometry"] = loc
                pname = ((parcel or {}).get("name") or {}).get("value")
                if pname:
                    op_record["parcel_name"] = pname
            except Exception as e:
                logger.error("Parcel read failed for export: operation=%s tenant=%s error=%s",
                             operation_id, tenant_id, e)
                raise PlanError("PARCEL_READ_FAILED", "parcel could not be read for the export",
                                {"operation_id": operation_id}) from e
    exporter = RouteExporter()
    if format == "isoxml":
        content = exporter.to_isoxml(op_record)
        return FastAPIResponse(
            content=content,
            media_type="application/xml",
            headers={
                "Content-Disposition": f'attachment; filename="{operation_id.rsplit(":", 1)[-1]}.xml"'
            },
        )
    elif format == "shapefile":
        content = exporter.to_shapefile(op_record)
        return FastAPIResponse(
            content=content,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{operation_id.rsplit(":", 1)[-1]}-prescription.zip"'
            },
        )
    elif format == "gpx":
        content = exporter.to_gpx(op_record)
        return FastAPIResponse(
            content=content,
            media_type="application/gpx+xml",
            headers={
                "Content-Disposition": f'attachment; filename="{operation_id.rsplit(":", 1)[-1]}.gpx"'
            },
        )
    else:
        content = exporter.to_geojson(op_record)
        return FastAPIResponse(
            content=content,
            media_type="application/geo+json",
            headers={
                "Content-Disposition": f'attachment; filename="{operation_id.rsplit(":", 1)[-1]}.geojson"'
            },
        )


def _reject_unauthenticated_notify(headers) -> HTTPException | None:
    """Flag-gated auth for the Orion notification receiver (two-phase rollout).

    Accepts the token bound to this tenant and host (nkz_platform_sdk.notify_auth)
    and, until NKZ_NOTIFY_ACCEPT_MASTER is false, the master secret itself.
    """
    require = os.getenv("NOTIFY_REQUIRE_INTERNAL_SECRET", "").lower() in (
        "1", "true", "yes", "on"
    )
    if not require:
        return None
    if not verify_notification(
        headers,
        secret=os.getenv("INTERNAL_SERVICE_SECRET", ""),
        accept_master=accept_master_from_env(),
    ):
        return HTTPException(status_code=401, detail="missing or invalid notification credentials")
    return None


@router.post("/notify", status_code=204)
async def on_ngsild_notification(request: Request):
    """Receive NGSI-LD subscription notifications from Orion-LD.

    Called by Orion-LD when entities matching our subscriptions change.
    No JWT required — Orion-LD sends service-to-service notifications.

    Answers 204 with no body: Orion-LD looks for a capitalised "Content-Length:"
    with a case-sensitive strstr and only skips that check on a 204. uvicorn emits
    the header lower-cased, so any other success status is counted as a failed
    notification and deactivates the subscription after 3 consecutive hits.
    """
    reject = _reject_unauthenticated_notify(request.headers)
    if reject:
        raise reject

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON body")
    # Orion-LD conveys the tenant of a notification via NGSILD-Tenant
    # (verified in production: telemetry-worker attributes rows to real tenants
    # from this header alone). Fiware-Service is kept only as a legacy fallback.
    tenant_id = (request.headers.get("NGSILD-Tenant")
                 or request.headers.get("FIWARE-Service"))
    if not tenant_id:
        # Fail closed: an anonymous notification cannot be attributed to a
        # tenant, and a silent "default" would mix tenants in the sync tables.
        raise HTTPException(status_code=400, detail="Missing NGSILD-Tenant header")
    data = body.get("data", [])

    if not data:
        return None

    settings = get_settings()
    ts = TimescaleDBClient(dsn=settings.database_url)
    await ts.connect()
    count = 0
    try:
        for entity in data:
            etype = entity.get("type", "")
            eid = entity.get("id", "")
            if not eid:
                continue

            if etype == "AgriParcel":
                location = entity.get("location", {}).get("value", {})
                geojson_str = json.dumps(location) if location else "{}"
                coords_list = location.get("coordinates", [[[0, 0]]]) if location else [[[0, 0]]]
                centroid = coords_list[0][0] if coords_list and coords_list[0] else [0, 0]
                name = str(entity.get("name", {}).get("value", eid))
                area = float(entity.get("area", {}).get("value", 0))
                crop_type = str(entity.get("category", {}).get("value", ""))
                status_val = str(entity.get("cropStatus", {}).get("value", "active"))
                status = "active" if status_val in ("growing", "active") else "fallow"
                updated_at = int(time.time() * 1000)
                # Extract constraints; notification may be partial so values may be None.
                # The UPSERT uses COALESCE so None will not overwrite an existing value.
                access_point = entity.get("accessPoint", {}).get("value")
                exclusion_zones = entity.get("exclusionZones", {}).get("value")
                await ts.materialize_parcel(
                    remote_id=eid, tenant_id=tenant_id, name=name,
                    geojson=geojson_str, area=area, crop_type=crop_type,
                    status=status, centroid_lat=float(centroid[1]) if len(centroid) > 1 else 0,
                    centroid_lng=float(centroid[0]), updated_at=updated_at,
                    access_point=json.dumps(access_point) if access_point else None,
                    exclusion_zones=json.dumps(exclusion_zones) if exclusion_zones else None)
                count += 1

            elif etype == "ManufacturingMachine":
                name = str(entity.get("name", {}).get("value", eid))
                category_val = str(entity.get("category", {}).get("value", "tractor"))
                eq_type = "tractor" if category_val == "tractor" else "implement"
                width = float(entity.get("implementWidth", {}).get("value", 0) or 3.0)
                status = str(entity.get("status", {}).get("value", "available"))
                steering = str(entity.get("steeringType", {}).get("value", "ackermann"))
                axles = str(entity.get("steeringAxles", {}).get("value", "front"))
                updated_at = int(time.time() * 1000)
                await ts.materialize_equipment(
                    remote_id=eid, tenant_id=tenant_id, name=name,
                    equipment_type=eq_type, implement_width=max(width, 1.0),
                    status=status, steering_type=steering, steering_axles=axles,
                    track_width=float(entity.get("trackWidth", {}).get("value", 0)),
                    wheelbase=float(entity.get("wheelbase", {}).get("value", 0)),
                    gps_offset_x=float(entity.get("gpsOffsetX", {}).get("value", 0)),
                    gps_offset_y=float(entity.get("gpsOffsetY", {}).get("value", 0)),
                    gps_offset_z=float(entity.get("gpsOffsetZ", {}).get("value", 0)),
                    hitch_type=str(entity.get("hitchType", {}).get("value", "none")),
                    hitch_offset_x=float(entity.get("hitchOffsetX", {}).get("value", 0)),
                    implement_length=float(entity.get("implementLength", {}).get("value", 0)),
                    implement_offset_x=float(entity.get("implementOffsetX", {}).get("value", 0)),
                    updated_at=updated_at)
                count += 1

            elif etype == "AgriParcelOperation":
                status = str(entity.get("status", {}).get("value", "planned"))
                updated_at = int(time.time() * 1000)
                prescription_map = None
                pm_attr = entity.get("prescriptionMap", {})
                if pm_attr:
                    pm_value = pm_attr.get("value")
                    prescription_map = json.dumps(pm_value) if pm_value else None
                await ts.materialize_operation(
                    remote_id=eid, tenant_id=tenant_id,
                    parcel_id=(_relationship_target(entity, "hasAgriParcel")
                               or _relationship_target(entity, "refAgriParcel")),
                    equipment_id=None,
                    tractor_id=_relationship_target(entity, "usesTractor"),
                    implement_id=_relationship_target(entity, "usesImplement"),
                    operation_type=str(entity.get("operationType", {}).get("value", "")),
                    ab_line_geojson=json.dumps(entity.get("location", {}).get("value", {})),
                    implement_width=float(entity.get("implementWidth", {}).get("value", 24.0)),
                    status=status,
                    vra_enabled=bool(entity.get("vraEnabled", {}).get("value", False)),
                    prescription_map=prescription_map,
                    base_rate=float(entity.get("baseRate", {}).get("value", 0)) if entity.get("baseRate") else None,
                    rate_unit=str(entity.get("rateUnit", {}).get("value", "")) if entity.get("rateUnit") else None,
                    started_at=None, completed_at=None, updated_at=updated_at)
                count += 1
    finally:
        await ts.close()

    logger.info("Materialized %d entities for tenant %s from notification", count, tenant_id)
    return None
