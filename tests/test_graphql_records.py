"""Exercise GraphQL record queries against real, in-memory Parquet artifacts."""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from decimal import Decimal
from importlib import import_module

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from data_platform_api.app import create_app
from data_platform_api.catalogue import Record
from data_platform_api.records import MAX_SCAN_ROWS

TOKEN = "a" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
VERSION = "1" * 64
DATASET = "example.observations"
QUERY = """
query Records($version: String!, $columns: [String!]!, $first: Int!, $offset: Int!) {
  datasetRecords(
    datasetId: "example.observations", version: $version,
    columns: $columns, first: $first, offset: $offset
  ) {
    datasetId version artifactSha256 columns { name dataType }
    records totalRows nextOffset
  }
}
"""


@dataclass
class Fixture:
    """Track every metadata and artifact read."""

    record: Record
    payload: bytes
    discoveries: int = 0
    reads: int = 0

    def discover(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        """Resolve the synthetic dataset."""
        self.discoveries += 1
        return (self.record,) if dataset_id in (None, DATASET) else ()

    def read(self, record: Record) -> bytes:
        """Return the requested pinned artifact."""
        assert record == self.record
        self.reads += 1
        return self.payload

    def client(self) -> TestClient:
        """Build the HTTP app with injectable catalogue and artifact reader."""
        return TestClient(create_app(lambda: self, token=TOKEN, artifact_reader=self.read))


@pytest.fixture
def fixture() -> Fixture:
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    table = pa.table({
        "year": pa.array([2020, 2021, 2022], type=pa.int64()),
        "value": pa.array([9007199254740993, None, -9007199254740993], type=pa.int64()),
        "ratio": pa.array([Decimal("1.2345"), None, Decimal("9.0000")], type=pa.decimal128(8, 4)),
        "flag": pa.array([True, False, None], type=pa.bool_()),
        "nested": pa.array([[1], [2], None], type=pa.list_(pa.int64())),
    })
    output = io.BytesIO()
    pq.write_table(table, output, row_group_size=1)
    payload = output.getvalue()
    record = Record(
        dataset_id=DATASET,
        version=VERSION,
        artifact_sha256=hashlib.sha256(payload).hexdigest(),
        rows="3",
        size_bytes=str(len(payload)),
        layer="silver",
        description="Synthetic precision fixture",
        columns=("year", "value", "ratio", "flag", "nested"),
        sources=("example",),
    )
    return Fixture(record, payload)


def records(
    fixture: Fixture,
    *,
    columns: list[str] | None = None,
    first: int = 2,
    offset: int = 0,
    version: str = VERSION,
    authenticated: bool = True,
) -> Response:
    """Submit a parameterized GraphQL request."""
    response = fixture.client().post(
        "/graphql",
        json={
            "query": QUERY,
            "variables": {
                "version": version,
                "columns": ["value", "year"] if columns is None else columns,
                "first": first,
                "offset": offset,
            },
        },
        headers=AUTH if authenticated else {},
    )
    assert isinstance(response, Response)
    return response


def test_order_precision_and_pagination(fixture: Fixture) -> None:
    first = records(fixture)
    assert first.status_code == 200
    assert "errors" not in first.json()
    page = first.json()["data"]["datasetRecords"]
    assert page["datasetId"] == DATASET
    assert page["version"] == VERSION
    assert page["artifactSha256"] == fixture.record.artifact_sha256
    assert page["columns"] == [
        {"name": "value", "dataType": "int64"},
        {"name": "year", "dataType": "int64"},
    ]
    assert page["records"] == [["9007199254740993", "2020"], [None, "2021"]]
    assert page["totalRows"] == 3
    assert page["nextOffset"] == 2
    second = records(fixture, offset=page["nextOffset"]).json()["data"]["datasetRecords"]
    assert second["records"] == [["-9007199254740993", "2022"]]
    assert second["nextOffset"] is None
    empty = records(fixture, offset=3).json()["data"]["datasetRecords"]
    assert empty["records"] == []
    assert empty["nextOffset"] is None


def test_decimal_boolean_and_null(fixture: Fixture) -> None:
    result = records(fixture, columns=["ratio", "flag"], first=3)
    assert result.json()["data"]["datasetRecords"]["records"] == [
        ["1.2345", "true"],
        [None, "false"],
        ["9.0000", None],
    ]


def test_authentication_precedes_all_reads(fixture: Fixture) -> None:
    assert records(fixture, authenticated=False).status_code == 401
    assert fixture.discoveries == fixture.reads == 0


@pytest.mark.parametrize("columns", [[], ["unknown"], ["year", "year"]])
def test_bad_projection(fixture: Fixture, columns: list[str]) -> None:
    result = records(fixture, columns=columns).json()
    assert result["errors"][0]["extensions"]["code"] == "INVALID_ARGUMENT"
    assert fixture.reads == 0


@pytest.mark.parametrize(("first", "offset"), [(0, 0), (101, 0), (1, -1), (1, 4)])
def test_bad_page(fixture: Fixture, first: int, offset: int) -> None:
    result = records(fixture, first=first, offset=offset).json()
    assert result["errors"][0]["extensions"]["code"] == "INVALID_ARGUMENT"
    assert fixture.reads == 0


def test_reject_large_scan_before_read(fixture: Fixture) -> None:
    fixture.record = fixture.record.model_copy(update={"rows": str(MAX_SCAN_ROWS + 1)})
    result = records(fixture).json()
    assert result["errors"][0]["extensions"]["code"] == "RECORD_LIMIT"
    assert fixture.reads == 0


def test_unsupported_type(fixture: Fixture) -> None:
    result = records(fixture, columns=["nested"]).json()
    assert result["errors"][0]["extensions"]["code"] == "UNSUPPORTED_COLUMN_TYPE"


def test_reject_unpinned_version(fixture: Fixture) -> None:
    result = records(fixture, version="latest").json()
    assert result["errors"][0]["extensions"]["code"] == "INVALID_ARGUMENT"
    assert fixture.reads == 0


def test_corrupt_bytes(fixture: Fixture) -> None:
    fixture.payload += b"corrupt"
    result = records(fixture).json()
    assert result["errors"][0]["extensions"]["code"] == "ARTIFACT_UNAVAILABLE"
    assert result["data"] is None


def test_catalogue_row_count_mismatch(fixture: Fixture) -> None:
    fixture.record = fixture.record.model_copy(update={"rows": "4"})
    result = records(fixture).json()
    assert result["errors"][0]["extensions"]["code"] == "ARTIFACT_UNAVAILABLE"


def test_one_record_field_per_operation(fixture: Fixture) -> None:
    field = (
        f'datasetRecords(datasetId: "{DATASET}", version: "{VERSION}", '
        'columns: ["year"]) { records }'
    )
    result = fixture.client().post(
        "/graphql", json={"query": "{ a: " + field + " b: " + field + " }"}, headers=AUTH
    )
    assert result.status_code == 400
    assert fixture.discoveries == fixture.reads == 0
