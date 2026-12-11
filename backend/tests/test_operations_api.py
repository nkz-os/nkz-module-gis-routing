from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import operations
from app.main import create_app


def _tenant_dispatch(_tenant_id: str):
    async def dispatch(self, request, call_next):
        request.state.tenant_id = _tenant_id
        request.state.user_id = "test-user"
        return await call_next(request)

    return dispatch


OP = "urn:ngsi-ld:AgriParcelOperation:tenant-a:op-1"


@pytest.fixture
def session(monkeypatch):
    """POST start/close against one stored operation; `writes` is what reached the broker."""
    state = SimpleNamespace(
        entity={"id": OP, "type": "AgriParcelOperation", "status": {"type": "Property", "value": "planned"}},
        error=None, other=None, writes=[], tenants=[])

    class Orion:
        def __init__(self, tenant_id, **_kw):
            state.tenants.append(tenant_id)

        async def get_entity(self, _id):
            if state.error:
                raise state.error
            return state.entity

        async def close(self):
            pass

    async def patch(operation_id, payload, tenant_id):
        state.writes.append((operation_id, payload, tenant_id))

    async def other(*_a, **_kw):
        return state.other

    monkeypatch.setattr(operations, "OrionClient", Orion)
    monkeypatch.setattr(operations, "patch_orion_operation", patch)
    monkeypatch.setattr(operations, "find_other_active_operation_id", other)
    client = TestClient(create_app())
    when = {"start": {"start_date": "2026-05-06T14:00:00Z"}, "close": {"end_date": "2026-05-06T16:00:00Z"}}

    def post(action, **extra):
        return client.post(f"/api/routing/operations/session/{action}",
                           json={"operation_id": OP, **when[action], **extra})

    def status(value):
        state.entity["status"]["value"] = value

    state.post, state.status = post, status
    return state


@pytest.mark.parametrize("action,before,after", [("start", "planned", "in_progress"), ("close", "in_progress", "ended")])
def test_a_session_moves_the_operation_one_step(session, action, before, after):
    session.status(before)
    # The status the client sends is not the one written.
    assert session.post(action, status="completed").status_code == 200
    [(operation_id, payload, tenant_id)] = session.writes
    assert (operation_id, payload["status"]["value"], tenant_id) == (OP, after, "tenant-a")
    assert session.tenants == ["tenant-a"]


@pytest.mark.parametrize("action,status", [
    *(("start", s) for s in ("completed", "ended", "cancelled", "incomplete", "needs_review", "issued", "")),
    *(("close", s) for s in ("completed", "planned", "cancelled", "incomplete", "needs_review", "issued", ""))])
def test_an_operation_in_another_state_is_left_alone(session, action, status):
    session.status(status)
    r = session.post(action)
    assert r.status_code == 422
    assert r.json()["detail"]["error"]["status"] == status
    assert session.writes == []


@pytest.mark.parametrize("action,status", [("start", "in_progress"), ("close", "ended")])
def test_a_repeated_request_answers_the_same_and_writes_nothing(session, action, status):
    session.status(status)
    assert session.post(action).json()["success"] is True
    assert session.writes == []


@pytest.mark.parametrize("action", ["start", "close"])
def test_only_an_operation(session, action):
    session.entity = {"id": OP, "type": "AgriParcel", "status": {"type": "Property", "value": "planned"}}
    assert session.post(action).status_code == 404
    assert session.writes == []


@pytest.mark.parametrize("action", ["start", "close"])
@pytest.mark.parametrize("bad", ["urn:ngsi-ld:AgriParcel:tenant-a:p1", "../" + OP, OP + "/../x", OP + "?a=b", OP + "#x",
                                 OP + "%2F", OP + "\n", ""])
def test_the_id_is_an_operation_id_and_nothing_else(session, action, bad):
    assert session.post(action, operation_id=bad).status_code == 422
    assert session.tenants == [] and session.writes == []


def _broker_error(code):
    request = httpx.Request("GET", "http://broker")
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(code, request=request))


@pytest.mark.parametrize("action", ["start", "close"])
@pytest.mark.parametrize("error,code", [(_broker_error(404), 404), (_broker_error(400), 404), (_broker_error(503), 502),
                                        (httpx.ConnectError("down"), 502)])
def test_an_operation_that_cannot_be_read_is_not_changed(session, action, error, code):
    session.error = error
    assert session.post(action).status_code == code
    assert session.writes == []


def test_start_operation_session_conflict(session):
    session.other = "urn:ngsi-ld:AgriParcelOperation:tenant-a:existing-active"
    r = session.post("start")
    assert r.status_code == 409
    assert r.json()["detail"]["error"]["code"] == "ACTIVE_OPERATION_CONFLICT"
    assert session.writes == []


async def _empty_in_progress(*_args, **_kwargs):
    return []


def test_get_active_operation_none(monkeypatch):
    monkeypatch.setattr(
        "app.api.operations.find_in_progress_operations",
        _empty_in_progress,
    )
    client = TestClient(create_app())

    response = client.get("/api/routing/operations/active")

    assert response.status_code == 200
    assert response.json()["data"]["operation"] is None


async def _one_in_progress(*_args, **_kwargs):
    return [
        {
            "id": "urn:ngsi-ld:AgriParcelOperation:tenant-a:op-active",
            "type": "AgriParcelOperation",
            "status": {"type": "Property", "value": "in_progress"},
            "operationType": {"type": "Property", "value": "spraying"},
            "hasAgriParcel": {"type": "Relationship", "object": "urn:ngsi-ld:AgriParcel:tenant-a:p1"},
            "startDate": {
                "type": "Property",
                "value": {"@type": "DateTime", "@value": "2026-05-06T10:00:00Z"},
            },
            "name": {"type": "Property", "value": "Test op"},
        }
    ]


def test_get_active_operation_ok(monkeypatch):
    monkeypatch.setattr(
        "app.api.operations.find_in_progress_operations",
        _one_in_progress,
    )
    client = TestClient(create_app())

    response = client.get("/api/routing/operations/active")

    assert response.status_code == 200
    op = response.json()["data"]["operation"]
    assert op["id"].endswith("op-active")
    assert op["status"] == "in_progress"
    assert "p1" in op["parcel_id"]


def test_get_operation_coverage_not_found(monkeypatch):

    async def fake_get_coverage(self, operation_id: str, tenant_id: str):
        assert operation_id == "urn:ngsi-ld:AgriParcelOperation:tenant-a:op-2"
        assert tenant_id == "tenant-a"
        return None

    monkeypatch.setattr(
        "app.services.coverage_service.CoverageService.get_operation_coverage",
        fake_get_coverage,
    )

    client = TestClient(create_app())
    response = client.get(
        "/api/routing/operations/coverage/urn%3Angsi-ld%3AAgriParcelOperation%3Atenant-a%3Aop-2"
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "No telemetry coverage found for this operation."


def test_get_operation_coverage_ok(monkeypatch):

    async def fake_get_coverage(self, operation_id: str, tenant_id: str):
        assert operation_id == "urn:ngsi-ld:AgriParcelOperation:tenant-a:op-3"
        assert tenant_id == "tenant-a"
        return {
            "type": "LineString",
            "coordinates": [[-1.0, 42.0], [-1.0005, 42.0005]],
        }

    monkeypatch.setattr(
        "app.services.coverage_service.CoverageService.get_operation_coverage",
        fake_get_coverage,
    )

    client = TestClient(create_app())
    response = client.get(
        "/api/routing/operations/coverage/urn%3Angsi-ld%3AAgriParcelOperation%3Atenant-a%3Aop-3"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["properties"]["layer_type"] == "actual_coverage"
    assert payload["data"]["geometry"]["type"] == "LineString"
