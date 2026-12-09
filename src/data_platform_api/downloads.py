"""Validate bounded, byte-exact Parquet downloads before sending a response."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from collections.abc import Callable
from dataclasses import dataclass

from data_platform_api.catalogue import ApiError, Record

MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024
ArtifactReader = Callable[[Record], bytes]
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SIZE = re.compile(r"[0-9]{1,20}")


@dataclass(frozen=True, slots=True)
class VerifiedArtifact:
    """Immutable response payload and its verified SHA-256 identity."""

    payload: bytes
    sha256: str

    @property
    def content_digest(self) -> str:
        """RFC 9530 digest field for the exact response content."""
        encoded = base64.b64encode(bytes.fromhex(self.sha256)).decode("ascii")
        return f"sha-256=:{encoded}:"


def download_parquet(record: Record, reader: ArtifactReader) -> VerifiedArtifact:
    """Return only the bytes matching the pinned, unpartitioned catalogue entry."""
    if record.partition_set is not None or record.partition_column is not None:
        raise ApiError("PARTITIONED_DATASET")
    if _SIZE.fullmatch(record.size_bytes) is None:
        raise ApiError("ARTIFACT_UNAVAILABLE")
    expected_size = int(record.size_bytes)
    if expected_size > MAX_DOWNLOAD_BYTES:
        raise ApiError("ARTIFACT_LIMIT")
    if _SHA256.fullmatch(record.artifact_sha256) is None:
        raise ApiError("ARTIFACT_UNAVAILABLE")
    try:
        payload = reader(record)
    except Exception:
        # Never disclose SDK messages, cache paths or credentials.
        raise ApiError("ARTIFACT_UNAVAILABLE") from None
    if not isinstance(payload, bytes):
        raise ApiError("ARTIFACT_UNAVAILABLE")
    if len(payload) > MAX_DOWNLOAD_BYTES:
        raise ApiError("ARTIFACT_LIMIT")
    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if len(payload) != expected_size or not hmac.compare_digest(
        actual_sha256, record.artifact_sha256
    ):
        raise ApiError("ARTIFACT_UNAVAILABLE")
    if len(payload) < 12 or payload[:4] != b"PAR1" or payload[-4:] != b"PAR1":
        raise ApiError("ARTIFACT_UNAVAILABLE")
    return VerifiedArtifact(payload=payload, sha256=actual_sha256)
