from nkz_platform_sdk.auth import require_auth, AuthContext
from nkz_platform_sdk.orion import OrionClient
import logging
import httpx
from fastapi import APIRouter, HTTPException, BackgroundTasks, Request
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, NoReturn
from app.services.timescale_client import TimescaleDBClient
from app.services.coverage_service import CoverageService
from app.services.active_operation_service import (
    find_in_progress_operations,
    find_other_active_operation_id,
    _property_str,
    summarize_active,
)
from app.config import get_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/operations", tags=["operations"])


def _resolve_tenant_id(request: Request) -> Optional[str]:
    return (
        getattr(request.state, "tenant_id", None)
        or request.headers.get("x-tenant-id")
        or request.headers.get("ngsild-tenant")
        or request.headers.get("fiware-service")
    )

# The id goes into the broker's URL.
_OPERATION_ID = r"^urn:ngsi-ld:AgriParcelOperation:[A-Za-z0-9:._-]+$"


# The status is never taken from the request: the route decides it. Older clients still send one.
class SessionStartRequest(BaseModel):
    operation_id: str = Field(..., pattern=_OPERATION_ID, description="URN of the AgriParcelOperation in Orion-LD")
    start_date: str = Field(..., description="ISO 8601 Start DateTime of the operation")

class SessionCloseRequest(BaseModel):
    operation_id: str = Field(..., pattern=_OPERATION_ID, description="URN of the AgriParcelOperation in Orion-LD")
    end_date: str = Field(..., description="ISO 8601 End DateTime of the operation")


def _refuse(status_code: int, code: str, message: str, **extra) -> NoReturn:
    raise HTTPException(status_code=status_code, detail={"error": {"code": code, "message": message, **extra}})


async def _current_status(tenant_id: str, operation_id: str) -> str:
    """The stored status of an operation. Never assumed: not reading it refuses the change."""
    settings = get_settings()
    orion = OrionClient(tenant_id, base_url=settings.context_broker_url, context_url=settings.ngsi_ld_context)
    try:
        entity = await orion.get_entity(operation_id)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (400, 404):
            _refuse(404, "OPERATION_NOT_FOUND", "Operation not found")
        logger.error("Failed to read operation %s tenant=%s: %s", operation_id, tenant_id, e)
        _refuse(502, "OPERATION_STORE_UNAVAILABLE", "Operation store unavailable")
    except httpx.HTTPError as e:
        logger.error("Failed to read operation %s tenant=%s: %s", operation_id, tenant_id, e)
        _refuse(502, "OPERATION_STORE_UNAVAILABLE", "Operation store unavailable")
    finally:
        await orion.close()
    if str(entity.get("type") or "").rsplit("/", 1)[-1] != "AgriParcelOperation":
        _refuse(404, "OPERATION_NOT_FOUND", "Operation not found")
    return _property_str(entity, "status").strip().lower()

async def patch_orion_operation(operation_id: str, payload: dict, tenant_id: str):
    """
    Background task to async fetch/patch the Context Broker.
    """
    settings = get_settings()
    orion_url = f"{settings.context_broker_url}/ngsi-ld/v1/entities/{operation_id}/attrs"
    headers = {
        "Content-Type": "application/json",
        "Link": f'<{settings.ngsi_ld_context}>; rel="http://www.w3.org/ns/json-ld#context"; type="application/ld+json"',
        "NGSILD-Tenant": tenant_id,
        "FIWARE-Service": tenant_id,
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.patch(orion_url, json=payload, headers=headers, timeout=10.0)
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            logger.error("Failed to patch Orion %s: %s", operation_id, e.response.text)
        except Exception as e:
            logger.error("Error contacting Context Broker: %s", e)

@router.post("/session/close")
async def close_operation_session(request: Request, session_req: SessionCloseRequest, background_tasks: BackgroundTasks, auth: AuthContext = require_auth()):
    """
    Closes an AgriParcelOperation session.
    Updates metadata in Orion-LD (status = ended, endDate).
    Does NOT write geometric tracks to Orion-LD to avoid Context Broker overload.
    """
    tenant_id = auth.tenant_id
    if not tenant_id or tenant_id == "default":
        raise HTTPException(
            status_code=404,
            detail={"error": {"code": "TENANT_NOT_FOUND",
                              "message": "Tenant not found or token missing tenant_id claim"}})

    current = await _current_status(tenant_id, session_req.operation_id)
    if current == "ended":  # a repeated request: the first one may have lost its answer
        return {"success": True, "message": f"Operation {session_req.operation_id} is already closed."}
    if current != "in_progress":
        _refuse(422, "OPERATION_NOT_IN_PROGRESS", "Only an operation in progress can be closed.", status=current)

    # Create strict NGSI-LD Property patching payload for standard entity
    orion_payload = {
        "status": {
            "type": "Property",
            "value": "ended"
        },
        "endDate": {
            "type": "Property",
            "value": {"@type": "DateTime", "@value": session_req.end_date}
        }
    }
    
    # We offload the actual HTTP request to a background task so the device 
    # receives an immediate '200 OK' response acknowledging the session end.
    background_tasks.add_task(patch_orion_operation, session_req.operation_id, orion_payload, tenant_id)
    
    return {
        "success": True, 
        "message": f"Operation {session_req.operation_id} marked for closure."
    }

@router.post("/session/start")
async def start_operation_session(request: Request, session_req: SessionStartRequest, background_tasks: BackgroundTasks, auth: AuthContext = require_auth()):
    """
    Starts an AgriParcelOperation session.
    Updates metadata in Orion-LD (status = in_progress, startDate).
    """
    tenant_id = auth.tenant_id
    if not tenant_id or tenant_id == "default":
        raise HTTPException(
            status_code=404,
            detail={"error": {"code": "TENANT_NOT_FOUND",
                              "message": "Tenant not found or token missing tenant_id claim"}})

    # A phone works from its own copy, which may be old: what is stored decides. Not 409, which
    # clients show as "another operation is running".
    current = await _current_status(tenant_id, session_req.operation_id)
    if current == "in_progress":  # a repeated request: keep the first start
        return {"success": True, "message": f"Operation {session_req.operation_id} is already started."}
    if current != "planned":
        _refuse(422, "OPERATION_NOT_PLANNED", "Only a planned operation can be started.", status=current)

    conflict_id = await find_other_active_operation_id(tenant_id, session_req.operation_id)
    if conflict_id:
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "code": "ACTIVE_OPERATION_CONFLICT",
                    "message": "Another operation is already in progress for this tenant.",
                    "active_operation_id": conflict_id,
                }
            },
        )

    orion_payload = {
        "status": {
            "type": "Property",
            "value": "in_progress"
        },
        "startDate": {
            "type": "Property",
            "value": {"@type": "DateTime", "@value": session_req.start_date}
        }
    }
    background_tasks.add_task(patch_orion_operation, session_req.operation_id, orion_payload, tenant_id)

    return {
        "success": True,
        "message": f"Operation {session_req.operation_id} marked as started."
    }

@router.get("/active")
async def get_active_operation(request: Request, auth: AuthContext = require_auth()) -> Dict[str, Any]:
    """
    Returns the current in-progress AgriParcelOperation for this tenant (Orion-LD), if any.
    """
    tenant_id = auth.tenant_id
    if not tenant_id or tenant_id == "default":
        raise HTTPException(
            status_code=404,
            detail={"error": {"code": "TENANT_NOT_FOUND",
                              "message": "Tenant not found or token missing tenant_id claim"}})

    active_list = await find_in_progress_operations(tenant_id)
    if not active_list:
        return {"success": True, "data": {"operation": None}}

    # If multiple (data inconsistency), surface the first and log.
    if len(active_list) > 1:
        logger.warning(
            "Multiple in_progress AgriParcelOperation for tenant %s (count=%s)",
            tenant_id,
            len(active_list),
        )
    return {"success": True, "data": {"operation": summarize_active(active_list[0])}}

@router.get("/coverage/{operation_id}")
async def get_operation_coverage(request: Request, operation_id: str, auth: AuthContext = require_auth()) -> Dict[str, Any]:
    """
    Retrieves the actual executed track (MultiLineString) for a given operation.
    Queries telemetry_events via CoverageService/PostGIS.
    Returns a GeoJSON Feature that the MapLibre frontend can render immediately.
    """
    tenant_id = auth.tenant_id
    if not tenant_id or tenant_id == "default":
        raise HTTPException(
            status_code=404,
            detail={"error": {"code": "TENANT_NOT_FOUND",
                              "message": "Tenant not found or token missing tenant_id claim"}})
    settings = get_settings()
    ts = TimescaleDBClient(dsn=settings.database_url)
    svc = CoverageService(timescale=ts)
    geojson_multiline = await svc.get_operation_coverage(operation_id, tenant_id)

    if not geojson_multiline:
        raise HTTPException(
            status_code=404,
            detail="No telemetry coverage found for this operation.",
        )

    return {
        "success": True,
        "data": {
            "type": "Feature",
            "geometry": geojson_multiline,
            "properties": {
                "operation_id": operation_id,
                "layer_type": "actual_coverage",
            },
        },
    }
