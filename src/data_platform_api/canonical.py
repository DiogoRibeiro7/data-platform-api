"""Opt-in canonical archive access for an operator-approved, bounded pin inventory."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from threading import Lock

from data_platform_access.cache import CacheConfig
from data_platform_access.client import ArchiveLocation, DataClient
from data_platform_access.policy import Policy
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from data_platform_api.catalogue import ApiError, Record
from data_platform_api.downloads import MAX_DOWNLOAD_BYTES

MAX_PINS = 16
MAX_PIN_CONFIG_BYTES = 16 * 1024
MAX_CACHE_BYTES = 128 * 1024 * 1024
_DATASET = r"^[a-z0-9][a-z0-9-]*\.[a-z][a-z0-9_]*$"
_SHA256 = r"^[0-9a-f]{64}$"
_R2_FIELDS = (
    "DPL_CURATED_BUCKET",
    "DPL_CURATED_ENDPOINT",
    "R2_ACCOUNT_ID",
    "DPL_CURATED_READ_ACCESS_KEY_ID",
    "DPL_CURATED_READ_SECRET_ACCESS_KEY",
)


class Pin(BaseModel):
    """One explicitly approved dataset and exact catalogue identity."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    dataset_id: str = Field(max_length=256, pattern=_DATASET)
    version: str = Field(min_length=64, max_length=64, pattern=_SHA256)


class _Column(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str


class _Source(BaseModel):
    model_config = ConfigDict(strict=True)
    dataset_id: str


class _Description(BaseModel):
    """Allowlisted SDK description fields; no provider URLs or internal paths."""

    model_config = ConfigDict(strict=True)
    dataset_id: str
    catalog_sha256: str = Field(pattern=_SHA256)
    parquet_sha256: str = Field(pattern=_SHA256)
    size_bytes: int = Field(ge=0)
    rows: int = Field(ge=0)
    layer: str
    description: str
    columns: list[_Column]
    sources: list[_Source]

    def record(self, pin: Pin) -> Record:
        """Map verified metadata only if its identity agrees with the configured pin."""
        if (self.dataset_id, self.catalog_sha256) != (pin.dataset_id, pin.version):
            raise ApiError("CATALOGUE_UNAVAILABLE")
        return Record(
            dataset_id=self.dataset_id,
            version=self.catalog_sha256,
            artifact_sha256=self.parquet_sha256,
            rows=str(self.rows),
            size_bytes=str(self.size_bytes),
            layer=self.layer,
            description=self.description,
            columns=tuple(column.name for column in self.columns),
            sources=tuple(sorted({source.dataset_id for source in self.sources})),
        )


def _pins(raw: str) -> tuple[Pin, ...]:
    """Parse a small JSON allowlist, refusing duplicates and incomplete identities."""
    if len(raw.encode("utf-8")) > MAX_PIN_CONFIG_BYTES:
        raise ValueError("DPL_API_PINS exceeds the configured size limit.")
    try:
        values = TypeAdapter(list[Pin]).validate_json(raw)
    except ValidationError:
        raise ValueError("DPL_API_PINS must contain valid dataset/version pins.") from None
    if not 1 <= len(values) <= MAX_PINS:
        raise ValueError("DPL_API_PINS must contain between 1 and 16 pins.")
    keys = {(value.dataset_id, value.version) for value in values}
    if len(keys) != len(values):
        raise ValueError("DPL_API_PINS contains duplicate pins.")
    return tuple(sorted(values, key=lambda pin: (pin.dataset_id, pin.version)))


def _r2_location(environ: Mapping[str, str]) -> ArchiveLocation:
    """Pass only the dedicated reader role; never pass publisher or legacy credentials."""
    settings = {name: environ[name] for name in _R2_FIELDS if environ.get(name)}
    required = (
        "DPL_CURATED_BUCKET",
        "DPL_CURATED_READ_ACCESS_KEY_ID",
        "DPL_CURATED_READ_SECRET_ACCESS_KEY",
    )
    if any(not settings.get(name, "").strip() for name in required) or not (
        settings.get("DPL_CURATED_ENDPOINT") or settings.get("R2_ACCOUNT_ID")
    ):
        raise ValueError("Canonical R2 access requires the curated reader role and location.")
    # Validate the endpoint shape before any SDK operation; the connector also validates it.
    endpoint = settings.get("DPL_CURATED_ENDPOINT")
    if endpoint and re.fullmatch(
        r"https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com/?", endpoint
    ) is None:
        raise ValueError("DPL_CURATED_ENDPOINT must be a Cloudflare R2 HTTPS endpoint.")
    account = settings.get("R2_ACCOUNT_ID")
    if account and re.fullmatch(r"[0-9a-f]{32}", account) is None:
        raise ValueError("R2_ACCOUNT_ID is invalid.")
    return ArchiveLocation.r2(settings=settings)


class CanonicalArchive:
    """Read exactly approved pins, using the SDK's cache-first canonical policy.

    One instance per app shares a lock to serialize archive and cache operations.
    A second simultaneous operation fails closed instead of queuing unbounded work.
    Deploy with a dedicated cache and one worker; the lock is not cross-process.
    """

    def __init__(
        self, pins: tuple[Pin, ...], cache: CacheConfig, archive: ArchiveLocation
    ) -> None:
        self._pins = pins
        self._keys = frozenset((pin.dataset_id, pin.version) for pin in pins)
        self._cache = cache
        self._archive = archive
        self._lock = Lock()

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> CanonicalArchive:
        """Construct configuration without contacting the archive."""
        pins = _pins(environ.get("DPL_API_PINS", ""))
        path = Path(environ.get("DATA_PLATFORM_CACHE_DIR", ""))
        if not path.is_absolute():
            raise ValueError("Canonical mode requires an absolute DATA_PLATFORM_CACHE_DIR.")
        cache = replace(
            CacheConfig.from_env({"DATA_PLATFORM_CACHE_DIR": str(path)}),
            max_artifact_bytes=MAX_DOWNLOAD_BYTES,
            max_total_bytes=MAX_CACHE_BYTES,
        )
        kind = environ.get("DPL_API_ARCHIVE", "")
        if kind == "r2":
            archive = _r2_location(environ)
        elif kind == "local":
            root = Path(environ.get("DPL_API_LOCAL_ARCHIVE", ""))
            if not root.is_absolute() or not root.is_dir():
                raise ValueError("Canonical local archive must be an existing absolute directory.")
            if root.resolve().is_relative_to(path.resolve()) or path.resolve().is_relative_to(
                root.resolve()
            ):
                raise ValueError("Canonical cache and local archive must be separate directories.")
            archive = ArchiveLocation.local(root)
        else:
            raise ValueError("DPL_API_ARCHIVE must be local or r2 in canonical mode.")
        return cls(pins, cache, archive)

    def source(self) -> CanonicalArchive:
        """Return the shared, serialized catalogue adapter."""
        return self

    def _client(self) -> DataClient:
        """Create an isolated SDK client without routing or alternate providers."""
        return DataClient(
            cache=self._cache,
            archive=self._archive,
            policy=Policy.CANONICAL,
            require_least_privilege=True,
        )

    def discover(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        """Resolve only configured pins, never enumerate the remote catalogue namespace."""
        pins = tuple(
            pin for pin in self._pins if dataset_id is None or pin.dataset_id == dataset_id
        )
        if not pins:
            return ()
        if not self._lock.acquire(blocking=False):
            raise ApiError("CATALOGUE_UNAVAILABLE")
        try:
            client = self._client()
            records = tuple(
                _Description.model_validate(
                    client.describe(pin.dataset_id, version=pin.version)
                ).record(pin)
                for pin in pins
            )
            if query is None:
                return records
            terms = query.casefold().split()
            # Match only exposed metadata, never hidden provider settings or paths.
            return tuple(
                record
                for record in records
                if all(
                    term in json.dumps(record.model_dump(), ensure_ascii=False).casefold()
                    for term in terms
                )
            )
        except Exception:
            raise ApiError("CATALOGUE_UNAVAILABLE") from None
        finally:
            self._lock.release()

    def read(self, record: Record) -> bytes:
        """Fetch the exact approved artifact, verifying the SDK evidence before copying bytes."""
        if (record.dataset_id, record.version) not in self._keys:
            raise ApiError("ARTIFACT_UNAVAILABLE")
        if record.partition_set is not None or record.partition_column is not None:
            raise ApiError("ARTIFACT_UNAVAILABLE")
        if re.fullmatch(r"[0-9]{1,20}", record.size_bytes) is None:
            raise ApiError("ARTIFACT_UNAVAILABLE")
        expected_size = int(record.size_bytes)
        if expected_size > MAX_DOWNLOAD_BYTES:
            raise ApiError("ARTIFACT_UNAVAILABLE")
        if not self._lock.acquire(blocking=False):
            raise ApiError("ARTIFACT_UNAVAILABLE")
        try:
            result = self._client().load(record.dataset_id, version=record.version, output="path")
            if len(result.records) != 1 or not isinstance(result.value, Path):
                raise ApiError("ARTIFACT_UNAVAILABLE")
            meta = result.records[0]
            if (
                meta.dataset_id != record.dataset_id
                or meta.catalog_sha256 != record.version
                or meta.artifact_sha256 != record.artifact_sha256
                or meta.size_bytes != expected_size
                or meta.policy is not Policy.CANONICAL
                or meta.role != "canonical"
                or meta.verified is not True
                or meta.content_sha256 is not None
                or (
                    not meta.from_cache
                    and self._archive.kind == "r2"
                    and meta.least_privilege is not True
                )
            ):
                raise ApiError("ARTIFACT_UNAVAILABLE")
            with result.value.open("rb") as stream:
                # The shared download service re-hashes these immutable bytes before use.
                return stream.read(expected_size + 1)
        except Exception:
            raise ApiError("ARTIFACT_UNAVAILABLE") from None
        finally:
            self._lock.release()
