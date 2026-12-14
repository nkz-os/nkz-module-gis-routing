# backend/app/services/operation_store.py
"""Orion-LD AgriParcelOperation store: reads/writes + pure shape mappers.

Operations (route history) and templates are the same NGSI-LD entity type,
distinguished by the `isTemplate` Property. The desktop reads these directly
from Orion (the source of truth); the mobile sync mirror is unrelated.
"""
from __future__ import annotations

import calendar
import json
import time
import uuid
from typing import Optional

from shapely.geometry import mapping

from app.services.context_aliases import names_of
from app.services.vra.prescription import persistable_prescription
from nkz_platform_sdk.orion import OrionClient


# ----- pure helpers ---------------------------------------------------------

# Orion-LD rejects bodies over 1 MiB (413); stay well under it.
MAX_ENTITY_BYTES = 900 * 1024


def _prop(entity: dict, name: str, default=None):
    node = entity.get(name)
    if isinstance(node, dict) and "value" in node:
        return node["value"]
    return default


def _rel(entity: dict, name: str) -> Optional[str]:
    for key in names_of(name):
        node = entity.get(key)
        if isinstance(node, dict) and node.get("object"):
            return node.get("object")
    return None


def _parcel_rel(entity: dict) -> Optional[str]:
    """Parcel relationship: SDM name first, legacy refAgriParcel fallback.

    Platform convention for the ref<Type> → has<Type> migration window:
    reads must check both names so pre-migration entities keep resolving.
    """
    return _rel(entity, "hasAgriParcel") or _rel(entity, "refAgriParcel")


def _iso_to_epoch_s(node) -> Optional[int]:
    """Convert a NGSI-LD DateTime value ({"@value": "YYYY-MM-DDTHH:MM:SSZ"}) to epoch seconds."""
    if isinstance(node, dict):
        node = node.get("@value")
    if not isinstance(node, str):
        return None
    try:
        return calendar.timegm(time.strptime(node, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return None


def is_template_entity(entity: dict) -> bool:
    return _prop(entity, "isTemplate", False) is True


def operation_to_row(entity: dict) -> dict:
    """Lightweight history row: metadata + honest metrics, NO geometry."""
    return {
        "id": entity.get("id"),
        "parcel_id": _parcel_rel(entity),
        "operation_type": _prop(entity, "operationType"),
        "status": _prop(entity, "status"),
        "swath_count": _prop(entity, "swathCount"),
        "field_efficiency": _prop(entity, "fieldEfficiency"),
        "worked_distance_m": _prop(entity, "workedDistance"),
        "non_working_distance_m": _prop(entity, "nonWorkingDistance"),
        "covered_area_ha": _prop(entity, "coveredAreaHa"),
        "total_distance_m": _prop(entity, "totalDistanceM"),
        "date_created": _prop(entity, "dateCreated"),
    }


def operation_to_detail(entity: dict) -> dict:
    """Full detail incl. geometry + the inputs needed to re-run."""
    row = operation_to_row(entity)
    row["route"] = _prop(entity, "location")
    row["generation_config"] = _prop(entity, "generationConfig")
    row["vra_config"] = _prop(entity, "vraConfig")
    row["prescription_map"] = _prop(entity, "prescriptionMap")
    row["prescription"] = _prop(entity, "prescription")
    row["tractor_id"] = _rel(entity, "usesTractor")
    row["implement_id"] = _rel(entity, "usesImplement")
    row["source_operation_id"] = _rel(entity, "derivedFrom")
    return row


# ----- entity builders -------------------------------------------------------

def _now_iso() -> dict:
    return {"@type": "DateTime", "@value": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def new_operation_id(tenant_id: str) -> str:
    return f"urn:ngsi-ld:AgriParcelOperation:{tenant_id}:{uuid.uuid4().hex[:8]}"


def _planned_iso(epoch_s: float) -> dict:
    return {"@type": "DateTime",
            "@value": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch_s))}


def _planned_value(given: Optional[str], default_epoch_s: float) -> dict:
    if given:
        return {"@type": "DateTime", "@value": given}
    return _planned_iso(default_epoch_s)


def _parse_iso(value: Optional[str]) -> Optional[int]:
    return _iso_to_epoch_s(value) if value else None


def resolve_planned(planned_start_at: Optional[str], planned_end_at: Optional[str]) -> tuple[dict, dict]:
    """plannedStartAt/EndAt values: start defaults to now, end to start + 1 day.

    End before start -> INVALID_DATES.
    """
    from app.services.coverage.errors import PlanError
    start = _parse_iso(planned_start_at)
    if start is None:
        start = int(time.time())
    end = _parse_iso(planned_end_at)
    if end is None:
        end = start + 86400
    if end < start:
        raise PlanError("INVALID_DATES", "planned end is before planned start")
    return _planned_iso(start), _planned_iso(end)


def build_operation_entity(*, op_id, body, result, prescription_map, is_template=False,
                           plan: Optional[dict] = None,
                           planned_start_at: Optional[str] = None,
                           planned_end_at: Optional[str] = None) -> dict:
    """Build an AgriParcelOperation NGSI-LD entity from a generation result."""
    pc = body.pattern_config
    metrics = getattr(result, "metrics", {}) or {}
    location = plan["route"] if plan is not None else mapping(result.geometry)
    generation_config = {
        "pattern": body.pattern,
        "heading_deg": pc.heading_deg,
        "width_m": pc.width_m,
        "overlap_pct": pc.overlap_pct,
        "headland_passes": pc.headland_passes,
        "heading_objective": pc.heading_objective,
        "turning_radius_m": pc.turning_radius_m,
    }
    if plan is not None:
        generation_config["pattern_used"] = plan.get("pattern")
        generation_config["curve_type"] = plan.get("curve_type")
        generation_config["return_to_access"] = body.return_to_access
    entity = {
        "id": op_id,
        "type": "AgriParcelOperation",
        "name": {"type": "Property", "value": body.operation_type},
        "operationType": {"type": "Property", "value": body.operation_type},
        "status": {"type": "Property", "value": "planned"},
        "location": {"type": "GeoProperty", "value": location},
        "swathCount": {"type": "Property", "value": result.swath_count},
        "totalDistanceM": {"type": "Property", "value": result.total_distance_m},
        "fieldEfficiency": {"type": "Property", "value": metrics.get("field_efficiency")},
        "workedDistance": {"type": "Property", "value": metrics.get("worked_distance_m")},
        "nonWorkingDistance": {"type": "Property", "value": metrics.get("non_working_distance_m")},
        "coveredAreaHa": {"type": "Property", "value": metrics.get("covered_area_ha")},
        "isTemplate": {"type": "Property", "value": is_template},
        "dateCreated": {"type": "Property", "value": _now_iso()},
        "generationConfig": {"type": "Property", "value": generation_config},
        # Machine parameters the exports need, saved with the operation (never guessed later).
        "implementWidth": {"type": "Property", "value": pc.width_m, "unitCode": "MTR"},
        "turningRadius": {"type": "Property", "value": pc.turning_radius_m, "unitCode": "MTR"},
        "hasAgriParcel": {"type": "Relationship", "object": body.parcel_id},
    }
    start, end = resolve_planned(planned_start_at, planned_end_at)
    entity["plannedStartAt"] = {"type": "Property", "value": start}
    entity["plannedEndAt"] = {"type": "Property", "value": end}
    if plan is not None:
        if plan.get("access_point") is not None:
            entity["accessPoint"] = {"type": "GeoProperty", "value": plan["access_point"]}
        if plan.get("access_path") is not None:
            entity["accessPath"] = {"type": "GeoProperty", "value": plan["access_path"]}
        if plan.get("return_path") is not None:
            entity["returnPath"] = {"type": "GeoProperty", "value": plan["return_path"]}
        entity["exclusionZones"] = {"type": "Property", "value": {
            "type": "FeatureCollection",
            "features": (plan.get("exclusion_zones") or {}).get("features", [])}}
        entity["swaths"] = {"type": "Property", "value": {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "geometry": s["geometry"],
                          "properties": {"index": s["index"], "kind": s["kind"]}}
                         for s in plan.get("swaths", [])]}}
        if plan.get("working_area") is not None:
            entity["workingArea"] = {"type": "GeoProperty", "value": plan["working_area"]}
        if plan.get("validation") is not None:
            entity["validation"] = {"type": "Property", "value": plan["validation"]}
        if plan.get("exit_point") is not None:
            entity["exitPoint"] = {"type": "GeoProperty", "value": plan["exit_point"]}
        entity["planVersion"] = {"type": "Property", "value": 1}
        entity["headlandPasses"] = {"type": "Property", "value": plan.get("headland_passes")}
    if body.tractor_id:
        entity["usesTractor"] = {"type": "Relationship", "object": body.tractor_id}
    if body.implement_id:
        entity["usesImplement"] = {"type": "Relationship", "object": body.implement_id}
    if body.vra is not None:
        entity["vraConfig"] = {"type": "Property", "value": body.vra.model_dump(exclude_none=True, exclude={"external_features"})}
    if plan is not None and plan.get("prescription") is not None:
        entity["prescription"] = {"type": "Property",
                                  "value": persistable_prescription(plan["prescription"])}
    if prescription_map:
        entity["prescriptionMap"] = {"type": "Property", "value": prescription_map}
    # Orion rejects a Property/GeoProperty whose value is null.
    return {k: v for k, v in entity.items()
            if k in ("id", "type") or not (isinstance(v, dict) and "value" in v and v["value"] is None)}


def build_transit_entity(*, op_id: str, parcel_id: str, name: Optional[str], alternative: dict,
                         planned_start_at: Optional[str] = None,
                         planned_end_at: Optional[str] = None,
                         constraints_used: Optional[dict] = None) -> dict:
    """AgriParcelOperation for a computed A-B transit (destination parcel required).

    ASSUMPTION: operationType "transit" is outside the SDM enum, like the module's
    other operation types.
    """
    start, end = resolve_planned(planned_start_at, planned_end_at)
    entity = {
        "id": op_id,
        "type": "AgriParcelOperation",
        "name": {"type": "Property",
                 "value": name or f"transit - {alternative.get('label') or alternative['id']}"},
        "operationType": {"type": "Property", "value": "transit"},
        "status": {"type": "Property", "value": "planned"},
        "location": {"type": "GeoProperty", "value": alternative["geometry"]},
        "elevationProfile": {"type": "Property", "value": alternative.get("elevation_profile") or []},
        "transitMetrics": {"type": "Property", "value": {
            "distance_m": alternative.get("distance_m"),
            "cumulative_climb_m": alternative.get("cumulative_climb_m"),
            "max_slope_deg_found": alternative.get("max_slope_deg_found"),
            "max_cross_slope_deg_found": alternative.get("max_cross_slope_deg_found")}},
        "totalDistanceM": {"type": "Property", "value": alternative.get("distance_m")},
        "isTemplate": {"type": "Property", "value": False},
        "dateCreated": {"type": "Property", "value": _now_iso()},
        "hasAgriParcel": {"type": "Relationship", "object": parcel_id},
        "plannedStartAt": {"type": "Property", "value": start},
        "plannedEndAt": {"type": "Property", "value": end},
    }
    # Cross slope along the route (one value per elevationProfile point) and where it peaks,
    # kept with the saved transit and returned by the plan export. Older routes carry neither.
    if alternative.get("cross_slope_profile") is not None:
        entity["crossSlopeProfile"] = {"type": "Property", "value": alternative["cross_slope_profile"]}
    if alternative.get("max_cross_slope_at") is not None:
        entity["maxCrossSlopeAt"] = {"type": "Property", "value": alternative["max_cross_slope_at"]}
    if constraints_used:
        # What the route had to respect: {parcels, gated, zones} seen when it was computed.
        entity["constraintsUsed"] = {"type": "Property", "value": dict(constraints_used)}
    return entity


def build_template_entity(*, op_id, parcel_id, name, pattern_type, pattern_config,
                          route_geojson, vra_prescription_map,
                          equipment_tractor_id, equipment_implement_id,
                          source_operation_id) -> dict:
    """Build an isTemplate=true AgriParcelOperation from the frontend save body."""
    entity = {
        "id": op_id,
        "type": "AgriParcelOperation",
        "name": {"type": "Property", "value": name},
        "patternType": {"type": "Property", "value": pattern_type},
        "status": {"type": "Property", "value": "planned"},
        "isTemplate": {"type": "Property", "value": True},
        "dateCreated": {"type": "Property", "value": _now_iso()},
        "generationConfig": {"type": "Property", "value": pattern_config},
        "location": {"type": "GeoProperty", "value": json.loads(route_geojson)},
        "hasAgriParcel": {"type": "Relationship", "object": parcel_id},
    }
    if vra_prescription_map:
        entity["prescriptionMap"] = {"type": "Property", "value": vra_prescription_map}
    if equipment_tractor_id:
        entity["usesTractor"] = {"type": "Relationship", "object": equipment_tractor_id}
    if equipment_implement_id:
        entity["usesImplement"] = {"type": "Relationship", "object": equipment_implement_id}
    if source_operation_id:
        entity["derivedFrom"] = {"type": "Relationship", "object": source_operation_id}
    return entity


def template_to_dict(entity: dict) -> dict:
    """Map an isTemplate entity back to the legacy field_patterns dict shape."""
    loc = _prop(entity, "location")
    return {
        "id": entity.get("id"),
        "parcel_id": _parcel_rel(entity),
        "name": _prop(entity, "name"),
        "pattern_type": _prop(entity, "patternType"),
        "pattern_config": _prop(entity, "generationConfig"),
        "route_geojson": json.dumps(loc) if loc is not None else None,
        "vra_prescription_map": _prop(entity, "prescriptionMap"),
        "equipment_tractor_id": _rel(entity, "usesTractor"),
        "equipment_implement_id": _rel(entity, "usesImplement"),
        "source_operation_id": _rel(entity, "derivedFrom"),
        "created_at": _iso_to_epoch_s(_prop(entity, "dateCreated")),
    }


# ----- async store readers ---------------------------------------------------

def _matches_parcel(entity: dict, parcel_id: Optional[str]) -> bool:
    if not parcel_id:
        return True
    return _parcel_rel(entity) == parcel_id


async def list_operations(orion: OrionClient, tenant_id: str,
                          parcel_id: Optional[str] = None, limit: int = 20) -> list[dict]:
    entities = await orion.query_entities("AgriParcelOperation")
    rows = [operation_to_row(e) for e in entities
            if not is_template_entity(e) and _matches_parcel(e, parcel_id)]
    return rows[:limit]


async def list_templates(orion: OrionClient, tenant_id: str, parcel_id: str) -> list[dict]:
    entities = await orion.query_entities("AgriParcelOperation")
    return [template_to_dict(e) for e in entities
            if is_template_entity(e) and _matches_parcel(e, parcel_id)]


async def get_operation(orion: OrionClient, operation_id: str, tenant_id: str) -> Optional[dict]:
    entity = await orion.get_entity(operation_id)
    return operation_to_detail(entity) if entity else None
