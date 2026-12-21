"""HTTP-level parity, authentication and policy tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from data_platform_api.app import create_app
from data_platform_api.catalogue import Record

TOKEN = "a" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
VERSION = "1" * 64
OTHER = "2" * 64


def record(dataset_id: str, version: str = VERSION) -> Record:
    return Record(
        dataset_id=dataset_id,
        version=version,
        artifact_sha256="3" * 64,
        rows="5000000000",
        size_bytes="8000000000",
        layer="silver",
        description="Synthetic annual observations",
        columns=("year", "value"),
        sources=("example",),
    )


@dataclass
class Source:
    records: tuple[Record, ...]
    calls: int = 0
    broken: bool = False

    def discover(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        self.calls += 1
        if self.broken:
            raise RuntimeError("private-storage-path")
        return tuple(
            row for row in self.records
            if (dataset_id is None or row.dataset_id == dataset_id)
            and (query is None or query in row.dataset_id)
        )


@pytest.fixture
def source() -> Source:
    return Source((record("example.b"), record("example.a", OTHER), record("example.a")))


@pytest.fixture
def client(source: Source) -> TestClient:
    return TestClient(create_app(lambda: source, token=TOKEN))


def gql(client: TestClient, query: str, **variables: Any) -> Response:
    response = client.post("/graphql", json={"query": query, "variables": variables}, headers=AUTH)
    # Some TestClient versions expose post() as Any; narrow at the test boundary.
    assert isinstance(response, Response)
    return response


def test_authentication(client: TestClient, source: Source) -> None:
    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/v1/datasets").status_code == 401
    result = client.post("/graphql", json={"query": "{ datasets { nodes { version } } }"})
    assert result.status_code == 401
    assert source.calls == 0


def test_parity_and_selection(client: TestClient) -> None:
    rest = client.get("/v1/datasets", params={"q": "example.a", "limit": 1}, headers=AUTH)
    graph = gql(
        client,
        '{ datasets(query: "example.a", first: 1) '
        '{ nodes { datasetId version rows } pageInfo { endCursor hasNextPage } } }',
    )
    assert rest.status_code == graph.status_code == 200
    page = rest.json()
    expected = page["nodes"][0]
    data = graph.json()["data"]["datasets"]
    assert data["nodes"] == [{
        "datasetId": expected["dataset_id"],
        "version": expected["version"],
        "rows": expected["rows"],
    }]
    assert data["pageInfo"]["endCursor"] == page["page_info"]["end_cursor"]
    assert data["pageInfo"]["hasNextPage"]
    second = client.get(
        "/v1/datasets",
        params={"q": "example.a", "limit": 1, "cursor": page["page_info"]["end_cursor"]},
        headers=AUTH,
    )
    assert second.json()["nodes"][0]["version"] == OTHER


def test_changed_snapshot(client: TestClient, source: Source) -> None:
    cursor = client.get("/v1/datasets?limit=1", headers=AUTH).json()["page_info"]["end_cursor"]
    response = client.get("/v1/datasets", params={"q": "example.a", "cursor": cursor}, headers=AUTH)
    assert response.status_code == 400
    source.records += (record("example.c"),)
    assert client.get("/v1/datasets", params={"cursor": cursor}, headers=AUTH).status_code == 400


def test_pinned_versions(client: TestClient) -> None:
    url = "/v1/datasets/example.a/versions/"
    assert client.get(url + VERSION, headers=AUTH).json()["version"] == VERSION
    assert client.get(url + "latest", headers=AUTH).status_code == 400
    assert client.get(url + "9" * 64, headers=AUTH).status_code == 404
    graph = gql(
        client,
        'query ($version: String!) { dataset(datasetId: "example.a", version: $version) '
        '{ version } }',
        version=VERSION,
    )
    assert graph.json()["data"]["dataset"] == {"version": VERSION}


def test_memoization(client: TestClient, source: Source) -> None:
    graph = gql(client, "{ a: datasets { nodes { version } } b: datasets { nodes { rows } } }")
    assert graph.status_code == 200
    assert "errors" not in graph.json()
    assert source.calls == 1


@pytest.mark.parametrize("query", [
    "mutation { anything }",
    "{ __schema { types { name } } }",
    "{ datasets { nodes { ...F } } } fragment F on Dataset { version }",
    "{ a: datasets { nodes { version } } b: datasets { nodes { version } } "
    "c: datasets { nodes { version } } d: datasets { nodes { version } } "
    "e: datasets { nodes { version } } }",
])
def test_query_envelope(client: TestClient, source: Source, query: str) -> None:
    assert gql(client, query).status_code == 400
    assert source.calls == 0


def test_sanitized_errors(client: TestClient, source: Source) -> None:
    source.broken = True
    rest = client.get("/v1/datasets", headers=AUTH)
    graph = gql(client, "{ datasets { nodes { version } } }")
    assert rest.status_code == 503
    assert "private-storage-path" not in rest.text + graph.text
    assert graph.json()["errors"][0]["extensions"]["code"] == "CATALOGUE_UNAVAILABLE"


def test_empty_sdk_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_PLATFORM_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("DATA_PLATFORM_RAW_CACHE", raising=False)
    monkeypatch.delenv("DATA_PLATFORM_CURATED_CACHE", raising=False)
    monkeypatch.setenv("DATA_PLATFORM_POLICY", "canonical")
    monkeypatch.setenv("DATA_PLATFORM_ARCHIVE", "r2")
    client = TestClient(create_app(token=TOKEN))
    assert client.get("/v1/datasets", headers=AUTH).json()["nodes"] == []
    graph = gql(client, "{ datasets { nodes { version } } }")
    assert graph.json()["data"]["datasets"]["nodes"] == []


def test_missing_token() -> None:
    with pytest.raises(ValueError, match="DPL_API_TOKEN"):
        create_app(token="short")
