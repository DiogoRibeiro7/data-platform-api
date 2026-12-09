"""Offline adapter over the pinned access SDK."""

from __future__ import annotations

import os
from pathlib import Path

from data_platform_access.client import DataClient, DatasetVersion
from data_platform_access.policy import Policy

from data_platform_api.catalogue import ApiError, Record
from data_platform_api.downloads import MAX_DOWNLOAD_BYTES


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


def _offline_client() -> DataClient:
    """Only allow cache-directory settings, not remote providers."""
    names = (
        "DATA_PLATFORM_CACHE_DIR",
        "DATA_PLATFORM_RAW_CACHE",
        "DATA_PLATFORM_CURATED_CACHE",
    )
    settings = {name: os.environ[name] for name in names if name in os.environ}
    return DataClient.from_env(settings, policy="offline")


class OfflineCatalogue:
    """One SDK client per request; only cache-directory settings are passed in."""

    def __init__(self) -> None:
        self._client = _offline_client()

    def discover(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        """Delegate search, listing and version discovery to the SDK."""
        if dataset_id is not None:
            found = self._client.versions(dataset_id, policy="offline")
        elif query is not None:
            found = self._client.search(query, policy="offline")
        else:
            found = self._client.list(policy="offline")
        return tuple(_record(item) for item in found)


def read_offline_artifact(record: Record) -> bytes:
    """Resolve the verified SDK path and copy at most the allowed number of bytes.

    The service re-verifies the returned immutable bytes before any HTTP response.
    """
    result = _offline_client().load(record.dataset_id, version=record.version, output="path")
    if len(result.records) != 1 or not isinstance(result.value, Path):
        raise ApiError("ARTIFACT_UNAVAILABLE")
    metadata = result.records[0]
    if (
        metadata.dataset_id != record.dataset_id
        or metadata.catalog_sha256 != record.version
        or metadata.artifact_sha256 != record.artifact_sha256
        or metadata.size_bytes != int(record.size_bytes)
        or metadata.policy is not Policy.OFFLINE
        or not metadata.from_cache
        or metadata.verified is not True
        or metadata.content_sha256 is not None
    ):
        raise ApiError("ARTIFACT_UNAVAILABLE")
    with result.value.open("rb") as stream:
        return stream.read(MAX_DOWNLOAD_BYTES + 1)
