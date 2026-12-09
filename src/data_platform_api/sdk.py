"""Offline adapter over the pinned access SDK."""

from __future__ import annotations

import os

from data_platform_access.client import DataClient, DatasetVersion

from data_platform_api.catalogue import Record


def _record(item: DatasetVersion) -> Record:
    """Map only approved metadata fields, never the underlying entry."""
    return Record(
        dataset_id=item.dataset_id,
        version=item.version,
        artifact_sha256=item.artifact_sha256,
        rows=str(item.rows),
        size_bytes=str(item.size_bytes),
        layer=item.layer,
        description=item.description,
        columns=item.columns,
        sources=item.sources,
        partition_set=item.partition_set,
        partition_column=item.partition_column,
    )


class OfflineCatalogue:
    """One SDK client per request; only cache-directory settings are passed in."""

    def __init__(self) -> None:
        names = (
            "DATA_PLATFORM_CACHE_DIR",
            "DATA_PLATFORM_RAW_CACHE",
            "DATA_PLATFORM_CURATED_CACHE",
        )
        settings = {name: os.environ[name] for name in names if name in os.environ}
        self._client = DataClient.from_env(settings, policy="offline")

    def discover(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        """Delegate search, listing and version discovery to the SDK."""
        if dataset_id is not None:
            found = self._client.versions(dataset_id, policy="offline")
        elif query is not None:
            found = self._client.search(query, policy="offline")
        else:
            found = self._client.list(policy="offline")
        return tuple(_record(item) for item in found)
