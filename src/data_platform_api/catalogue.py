"""Shared catalogue contracts, validation and pagination."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable
from typing import Protocol

from pydantic import BaseModel, ConfigDict

MESSAGES = {
    "INVALID_ARGUMENT": "Invalid catalogue argument.",
    "NOT_FOUND": "Dataset version not found.",
    "INVALID_CURSOR": "Invalid or stale continuation cursor.",
    "CATALOGUE_UNAVAILABLE": "Verified catalogue unavailable.",
    "CATALOGUE_LIMIT": "Catalogue exceeds the configured result limit.",
    "ARTIFACT_UNAVAILABLE": "Verified dataset artifact unavailable.",
    "ARTIFACT_LIMIT": "Dataset artifact exceeds the download size limit.",
    "PARTITIONED_DATASET": "Partitioned datasets require partition-aware access.",
    "RECORD_LIMIT": "Record query exceeds the configured scan or result limit.",
    "UNSUPPORTED_COLUMN_TYPE": "Selected column type is not supported by record queries.",
}
MAX_PAGE = 100
MAX_SNAPSHOT_RECORDS = 5000
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_DATASET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}")


class ApiError(Exception):
    """Stable public error without provider details."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(MESSAGES[code])


class Record(BaseModel):
    """Allowlisted discovery metadata."""

    model_config = ConfigDict(frozen=True)
    dataset_id: str
    version: str
    artifact_sha256: str
    rows: str
    size_bytes: str
    layer: str
    description: str
    columns: tuple[str, ...]
    sources: tuple[str, ...]
    partition_set: str | None = None
    partition_column: str | None = None


class PageInfo(BaseModel):
    has_next_page: bool
    end_cursor: str | None


class Page(BaseModel):
    nodes: tuple[Record, ...]
    page_info: PageInfo


class CatalogueSource(Protocol):
    """Request-local verified metadata source."""

    def discover(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        """Return discovery results for the supplied scope."""
        ...


SourceFactory = Callable[[], CatalogueSource]


def _digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _validate_dataset(dataset_id: str) -> None:
    if _DATASET.fullmatch(dataset_id) is None:
        raise ApiError("INVALID_ARGUMENT")


class CatalogueSession:
    """Share one source and cache each discovery scope within an authenticated request."""

    def __init__(self, factory: SourceFactory, cursor_key: bytes) -> None:
        self._factory = factory
        self._source: CatalogueSource | None = None
        self._key = cursor_key
        self._snapshots: dict[tuple[str | None, str | None], tuple[Record, ...]] = {}

    def _snapshot(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        scope = (query, dataset_id)
        if scope not in self._snapshots:
            try:
                if self._source is None:
                    self._source = self._factory()
                found = self._source.discover(query, dataset_id)
            except Exception:
                # Do not expose the original exception or filesystem information.
                raise ApiError("CATALOGUE_UNAVAILABLE") from None
            if len(found) > MAX_SNAPSHOT_RECORDS:
                raise ApiError("CATALOGUE_LIMIT")
            records = tuple(sorted(found, key=lambda row: (row.dataset_id, row.version)))
            size = sum(len(row.model_dump_json().encode("utf-8")) for row in records)
            if size > MAX_SNAPSHOT_BYTES:
                raise ApiError("CATALOGUE_LIMIT")
            self._snapshots[scope] = records
        return self._snapshots[scope]

    def _signature(self, payload: str) -> str:
        return hmac.new(self._key, payload.encode("ascii"), hashlib.sha256).hexdigest()

    def _offset(self, cursor: str | None, identity: str) -> int:
        if cursor is None:
            return 0
        match = re.fullmatch(r"([0-9a-f]{64})\.([0-9]{1,5})\.([0-9a-f]{64})", cursor)
        if match is None:
            raise ApiError("INVALID_CURSOR")
        snapshot, offset, signature = match.groups()
        if snapshot != identity or not hmac.compare_digest(
            signature, self._signature(f"{snapshot}.{offset}")
        ):
            raise ApiError("INVALID_CURSOR")
        return int(offset)

    def page(
        self,
        *,
        query: str | None = None,
        dataset_id: str | None = None,
        first: int = 20,
        after: str | None = None,
    ) -> Page:
        """Return a bounded page with a snapshot-bound continuation cursor."""
        if not 1 <= first <= MAX_PAGE:
            raise ApiError("INVALID_ARGUMENT")
        if query is not None:
            query = query.strip()
            if not query or len(query) > 256 or not query.isprintable():
                raise ApiError("INVALID_ARGUMENT")
        if dataset_id is not None:
            _validate_dataset(dataset_id)
        if query is not None and dataset_id is not None:
            raise ApiError("INVALID_ARGUMENT")
        records = self._snapshot(query, dataset_id)
        identity = _digest([query, dataset_id, [row.model_dump(mode="json") for row in records]])
        offset = self._offset(after, identity)
        if offset > len(records):
            raise ApiError("INVALID_CURSOR")
        end = min(offset + first, len(records))
        more = end < len(records)
        payload = f"{identity}.{end}"
        return Page(
            nodes=records[offset:end],
            page_info=PageInfo(
                has_next_page=more,
                end_cursor=f"{payload}.{self._signature(payload)}" if more else None,
            ),
        )

    def get(self, dataset_id: str, version: str) -> Record:
        """Resolve an exact full catalogue SHA-256, with no version fallback."""
        _validate_dataset(dataset_id)
        if _DIGEST.fullmatch(version) is None:
            raise ApiError("INVALID_ARGUMENT")
        for record in self._snapshot(None, dataset_id):
            if record.dataset_id == dataset_id and record.version == version:
                return record
        raise ApiError("NOT_FOUND")
