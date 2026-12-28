"""
Tests for SyncService -- WatermelonDB-compatible sync protocol.

Covers pull (delta download) and collection/schema validation.
"""

import pytest
from unittest.mock import AsyncMock

from app.services.sync_service import SyncService


@pytest.fixture
def sync_svc():
    """SyncService fixture with a mocked TimescaleDB client."""
    ts = AsyncMock()
    ts.get_changes.return_value = {"created": [], "updated": [], "deleted": []}
    return SyncService(timescale=ts)


class TestSyncServicePull:
    """Pull operation tests."""

    @pytest.mark.asyncio
    async def test_pull_initial_sync_returns_all_collections(self, sync_svc):
        """pull() with last_pulled_at=0 must return all 3 collections."""
        result = await sync_svc.pull(
            ["parcels", "equipment", "operations"], "test", 0, 3
        )
        assert "changes" in result
        assert "timestamp" in result
        assert result["timestamp"] > 0
        for col in ["parcels", "equipment", "operations"]:
            assert col in result["changes"]

    @pytest.mark.asyncio
    async def test_pull_invalid_collection_raises(self, sync_svc):
        """An unknown collection name must raise ValueError."""
        with pytest.raises(ValueError, match="INVALID_COLLECTION"):
            await sync_svc.pull(["invalid"], "test", 0, 3)

    @pytest.mark.asyncio
    async def test_pull_unsupported_schema_raises(self, sync_svc):
        """An unsupported schema version must raise ValueError."""
        with pytest.raises(ValueError, match="INVALID_SCHEMA"):
            await sync_svc.pull(["parcels"], "test", 0, 99)
