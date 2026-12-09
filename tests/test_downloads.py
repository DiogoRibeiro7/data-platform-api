"""HTTP download contract: authentication, immutable pins, integrity and limits."""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from data_platform_api.app import create_app
from data_platform_api.catalogue import Record
from data_platform_api.downloads import MAX_DOWNLOAD_BYTES

TOKEN = "a" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
VERSION = "1" * 64
DATASET = "example.observations"
URL = f"/v1/datasets/{DATASET}/versions/{VERSION}/download"
# Synthetic envelope; the SDK integration test exercises actual Parquet data.
PAYLOAD = b"PAR1syntheticPAR1"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


def make_record(**updates: str | None) -> Record:
    """Construct a deterministic catalogue record."""
    row = Record(
        dataset_id=DATASET,
        version=VERSION,
        artifact_sha256=DIGEST,
        rows="2",
        size_bytes=str(len(PAYLOAD)),
        layer="silver",
        description="Synthetic observations",
        columns=("year", "value"),
        sources=("example",),
    )
    return row.model_copy(update=updates)


@dataclass
class Fixture:
    """Record source and bounded artifact reader with call counters."""

    record: Record
    payload: bytes = PAYLOAD
    discovered: int = 0
    reads: int = 0
    fail: bool = False

    def discover(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        """Resolve a synthetic dataset."""
        self.discovered += 1
        return (self.record,) if dataset_id in (None, self.record.dataset_id) else ()

    def read(self, record: Record) -> bytes:
        """Read the selected artifact, or simulate a provider failure."""
        assert record == self.record
        self.reads += 1
        if self.fail:
            raise OSError("private-cache-path")
        return self.payload

    def client(self) -> TestClient:
        """Construct an authenticated API fixture."""
        return TestClient(create_app(lambda: self, token=TOKEN, artifact_reader=self.read))


def test_exact_bytes_and_headers() -> None:
    fixture = Fixture(make_record())
    response = fixture.client().get(URL, headers=AUTH)
    assert response.status_code == 200
    assert response.content == PAYLOAD
    assert response.headers["content-type"] == "application/vnd.apache.parquet"
    assert response.headers["content-length"] == str(len(PAYLOAD))
    assert response.headers["etag"] == f'"{DIGEST}"'
    assert response.headers["x-dpl-artifact-sha256"] == DIGEST
    assert response.headers["x-dpl-catalogue-sha256"] == VERSION
    assert response.headers["cache-control"] == "private, no-store"
    expected = base64.b64encode(bytes.fromhex(DIGEST)).decode("ascii")
    assert response.headers["content-digest"] == f"sha-256=:{expected}:"
    assert fixture.reads == 1


def test_unauthorized_never_reads() -> None:
    fixture = Fixture(make_record())
    assert fixture.client().get(URL).status_code == 401
    assert fixture.discovered == fixture.reads == 0


@pytest.mark.parametrize(("version", "status"), [("latest", 400), ("9" * 64, 404)])
def test_bad_version(version: str, status: int) -> None:
    fixture = Fixture(make_record())
    response = fixture.client().get(URL.replace(VERSION, version), headers=AUTH)
    assert response.status_code == status
    assert fixture.reads == 0


def test_size_limit_precedes_read() -> None:
    fixture = Fixture(make_record(size_bytes=str(MAX_DOWNLOAD_BYTES + 1)))
    response = fixture.client().get(URL, headers=AUTH)
    assert response.status_code == 413
    assert fixture.reads == 0


def test_partitioned_refused_before_read() -> None:
    fixture = Fixture(make_record(partition_set="2" * 64, partition_column="year"))
    response = fixture.client().get(URL, headers=AUTH)
    assert response.status_code == 409
    assert fixture.reads == 0


@pytest.mark.parametrize("payload", [b"", b"PAR1synthetiCPAR1", PAYLOAD + b"x"])
def test_corrupt_bytes_fail_closed(payload: bytes) -> None:
    fixture = Fixture(make_record(), payload)
    response = fixture.client().get(URL, headers=AUTH)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ARTIFACT_UNAVAILABLE"
    assert "content-disposition" not in response.headers


def test_failed_read_is_sanitized() -> None:
    fixture = Fixture(make_record(), fail=True)
    response = fixture.client().get(URL, headers=AUTH)
    assert response.status_code == 503
    assert "private-cache-path" not in response.text


def test_range_request_returns_full_verified_artifact() -> None:
    fixture = Fixture(make_record())
    response = fixture.client().get(URL, headers={**AUTH, "Range": "bytes=0-3"})
    assert response.status_code == 200
    assert response.content == PAYLOAD
    assert response.headers["accept-ranges"] == "none"
