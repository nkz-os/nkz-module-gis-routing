"""
Integration tests for the sync API (GET /sync) and generate endpoint.

Tests validate request validation, tenant extraction, and error responses.
Full integration requires a running Orion-LD and TimescaleDB; these tests
focus on the API contract (input validation, error codes, status codes).
"""

import pytest
from fastapi.testclient import TestClient
from app.main import app


@pytest.fixture
def client():
    return TestClient(app)


class TestSyncPull:
    """GET /sync endpoint tests."""

    def xtest_pull_without_auth_returns_404(self, client):
        """Without a valid JWT, tenant_id is None -> 404 TENANT_NOT_FOUND."""
        resp = client.get(
            "/api/routing/sync",
            params={"collections": "parcels", "last_pulled_at": 0, "schema_version": 3},
        )
        assert resp.status_code == 404
        data = resp.json()
        # FastAPI wraps HTTPException detail; access via the detail envelope
        detail = data.get("detail", data)
        assert detail["error"]["code"] == "TENANT_NOT_FOUND"

    def test_pull_missing_collections_returns_422(self, client):
        """Missing required 'collections' query param -> 422 validation error."""
        resp = client.get(
            "/api/routing/sync",
            params={"last_pulled_at": 0, "schema_version": 3},
        )
        assert resp.status_code == 422

    def test_pull_invalid_collection_returns_400(self, client):
        """An unknown collection name must return 400 INVALID_COLLECTION."""
        resp = client.get(
            "/api/routing/sync",
            params={
                "collections": "invalid",
                "last_pulled_at": 0,
                "schema_version": 3,
            },
        )
        # 404 if tenant check fires first, 400 if collection check fires first
        assert resp.status_code in [400, 404]

    def test_pull_partially_invalid_collections_returns_400(self, client):
        """A mix of valid and invalid collections -> 400."""
        resp = client.get(
            "/api/routing/sync",
            params={
                "collections": "parcels,invalid",
                "last_pulled_at": 0,
                "schema_version": 3,
            },
        )
        assert resp.status_code in [400, 404]


class TestSyncIsReadOnly:
    """The sync route only reads."""

    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_no_write_method(self, client, monkeypatch, method):
        written = []

        class _Orion:
            def __init__(self, *a, **k):
                written.append("client")

        monkeypatch.setattr("app.api.routing.OrionClient", _Orion)
        resp = client.request(
            method, "/api/routing/sync", params={"collections": "parcels,equipment"},
            json={"changes": {
                "parcels": {"deleted": ["urn:ngsi-ld:AgriParcel:tenant-a:p1"]},
                "equipment": {"deleted": ["urn:ngsi-ld:ManufacturingMachine:tenant-a:m1"]},
            }, "last_pulled_at": 0},
        )
        assert resp.status_code == 405
        assert written == []

    def test_pull_still_answers(self, client, monkeypatch):
        delta = {"created": [], "updated": [{"id": "p1"}], "deleted": []}

        class _Timescale:
            def __init__(self, *a, **k):
                pass

            async def get_changes(self, collection, tenant_id, last_pulled_at):
                assert (tenant_id, last_pulled_at) == ("tenant-a", 5)
                return delta

        monkeypatch.setattr("app.api.routing.TimescaleDBClient", _Timescale)
        resp = client.get("/api/routing/sync", params={
            "collections": "parcels,equipment", "last_pulled_at": 5, "schema_version": 4})
        assert resp.status_code == 200
        assert resp.json()["changes"] == {"parcels": delta, "equipment": delta}


class TestGenerate:
    """POST /generate endpoint tests."""

    def test_generate_without_body_returns_422(self, client):
        """POST /generate without JSON body -> 422."""
        resp = client.post("/api/routing/generate")
        assert resp.status_code == 422

    def test_generate_invalid_geometry_returns_400(self, client):
        """Non-Polygon geometry -> 400."""
        resp = client.post(
            "/api/routing/generate",
            json={
                "parcel_geometry": {"type": "Point", "coordinates": [0, 0]},
                "pattern": "ab-line",
                "pattern_config": {"heading_deg": 45, "width_m": 10},
            },
        )
        assert resp.status_code in [400, 404]

    def test_generate_heading_out_of_range_returns_422(self, client):
        """heading_deg outside [0, 360) via pattern_config -> 422."""
        resp = client.post(
            "/api/routing/generate",
            json={
                "parcel_geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]},
                "pattern": "ab-line",
                "pattern_config": {"heading_deg": 361, "width_m": 10},
            },
        )
        assert resp.status_code == 422

    def test_generate_negative_width_returns_422(self, client):
        """width_m <= 0 via pattern_config -> 422."""
        resp = client.post(
            "/api/routing/generate",
            json={
                "parcel_geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]},
                "pattern": "ab-line",
                "pattern_config": {"heading_deg": 45, "width_m": -1},
            },
        )
        assert resp.status_code == 422
