"""
WatermelonDB-compatible sync protocol, read side (delta download).

Read-only: parcels and machines are written through the entity-manager API, and
operations through their own routes.
"""

import time

from app.services.timescale_client import TimescaleDBClient

VALID_COLLECTIONS = {"parcels", "equipment", "operations"}
SUPPORTED_SCHEMA_VERSIONS = {3, 4}


class SyncService:
    """Delta query over the TimescaleDB materialized sync tables."""

    def __init__(self, timescale: TimescaleDBClient):
        self._ts = timescale

    def _validate_collections(self, collections: list[str]):
        """Raise ValueError if any collection is not in VALID_COLLECTIONS."""
        invalid = set(collections) - VALID_COLLECTIONS
        if invalid:
            raise ValueError(f"INVALID_COLLECTION: {', '.join(sorted(invalid))}")

    def _validate_schema(self, schema_version: int):
        """Raise ValueError if the schema version is not supported."""
        if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError(
                f"INVALID_SCHEMA: version {schema_version} not supported. "
                f"Supported: {sorted(SUPPORTED_SCHEMA_VERSIONS)}"
            )

    async def pull(
        self,
        collections: list[str],
        tenant_id: str,
        last_pulled_at: int,
        schema_version: int,
    ) -> dict:
        """Return changes newer than *last_pulled_at* for each collection.

        Returns
            ``{"changes": {col: {created, updated, deleted}}, "timestamp": int}``
        """
        self._validate_collections(collections)
        self._validate_schema(schema_version)

        changes = {}
        for col in collections:
            changes[col] = await self._ts.get_changes(col, tenant_id, last_pulled_at)
        return {"changes": changes, "timestamp": int(time.time() * 1000)}
