"""Exercise the actual SDK, local verified cache and HTTP Parquet download."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
from data_platform_access.client import DataClient
from data_platform_connectors.object_storage.local import LocalBlobStore
from data_platform_lakehouse.archive.catalogue import Candidate, canonical, publish_catalogue
from fastapi.testclient import TestClient

from data_platform_api.app import create_app

DATASET = "synthetic.observations"
TOKEN = "a" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
REGISTRY = "DiogoRibeiro7/data"


def sha256(data: bytes) -> str:
    """Hash exact bytes."""
    return hashlib.sha256(data).hexdigest()


def publish_fixture(root: Path) -> tuple[str, bytes]:
    """Build the same generic Silver manifest shape as the control plane's smoke test."""
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    rows = pa.table({
        "year": pa.array([2020, 2021], type=pa.int64()),
        "value": pa.array([1.5, None], type=pa.float64()),
    })
    path = root / "synthetic.parquet"
    pq.write_table(rows, path)
    parquet = path.read_bytes()
    source = b"year,value\n2020,1.5\n2021,\n"
    commit = "a" * 40
    digest = sha256(parquet)
    table: dict[str, Any] = {
        "dataset_id": DATASET,
        "layer": "silver",
        "model_version": 1,
        "format": "csv",
        "columns": [
            {"name": "year", "type": "BIGINT", "nullable": False},
            {"name": "value", "type": "DOUBLE", "nullable": True},
        ],
        "grain": ["year"],
        "rows": 2,
        "sources": [{
            "dataset_id": "synthetic",
            "path": "datasets/synthetic/observations.csv",
            "sha256": sha256(source),
            "size_bytes": len(source),
        }],
        "parquet_sha256": digest,
        "size_bytes": len(parquet),
        "artifact": f"parquet/{digest}.parquet",
    }
    receipt: dict[str, Any] = {
        "schema_version": 1,
        "family": "generic-silver",
        "registry": {"repository": REGISTRY, "commit": commit},
        "inventory_sha256": sha256(b"synthetic inventory"),
        "catalog_sha256": sha256(b"synthetic registry catalogue"),
        "recipe_sha256": sha256(b"synthetic recipe"),
        "engine_version": "synthetic",
        "tables": [table],
    }
    manifest = {**receipt, "schema_version": 2, "vintage_sha256": sha256(canonical(receipt))}
    manifest["sources"] = [{
        "dataset_id": "synthetic",
        "registry_commit": commit,
        "title": "Synthetic observations",
        "description": "Two synthetic rows in the API integration test",
        "source": {
            "publisher": "API integration test",
            "url": "https://example.invalid/synthetic",
            "snapshot": "synthetic",
        },
        "license_name": "CC0 1.0",
        "license_url": "https://creativecommons.org/publicdomain/zero/1.0/",
        "redistribution": "allowed",
        "metadata_url": (
            f"https://github.com/{REGISTRY}/blob/{commit}/datasets/synthetic/metadata.yaml"
        ),
    }]
    report = publish_catalogue(
        LocalBlobStore(root / "archive"), manifest, (Candidate(table, path),)
    )
    return str(report["catalog_sha256"]), parquet


def test_sdk_download_and_corruption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    version, parquet = publish_fixture(tmp_path)
    cache = tmp_path / "cache"
    client = DataClient.from_env(
        {
            "DATA_PLATFORM_CACHE_DIR": str(cache),
            "DATA_PLATFORM_ARCHIVE": "local",
            "DATA_PLATFORM_ARCHIVE_ROOT": str(tmp_path / "archive"),
        },
        policy="canonical",
    )
    # Populate the verified cache using a local archive, without external services.
    result = client.load(DATASET, version=version, output="path")
    path = result.value
    assert isinstance(path, Path)
    assert path.read_bytes() == parquet

    monkeypatch.setenv("DPL_API_MODE", "offline")
    monkeypatch.setenv("DATA_PLATFORM_CACHE_DIR", str(cache))
    monkeypatch.delenv("DATA_PLATFORM_RAW_CACHE", raising=False)
    monkeypatch.delenv("DATA_PLATFORM_CURATED_CACHE", raising=False)
    # The API must ignore operator environment settings that could select remote providers.
    monkeypatch.setenv("DATA_PLATFORM_ARCHIVE", "r2")
    monkeypatch.setenv("DATA_PLATFORM_POLICY", "canonical")
    http = TestClient(create_app(token=TOKEN))
    url = f"/v1/datasets/{DATASET}/versions/{version}/download"
    discovery = http.get("/v1/datasets", headers=AUTH)
    assert discovery.status_code == 200
    assert discovery.json()["nodes"][0]["artifact_sha256"] == sha256(parquet)
    response = http.get(url, headers=AUTH)
    assert response.status_code == 200
    assert response.content == parquet
    pq = import_module("pyarrow.parquet")
    assert pq.read_table(io.BytesIO(response.content)).to_pylist() == [
        {"year": 2020, "value": 1.5},
        {"year": 2021, "value": None},
    ]
    # Query the same verified bytes through the real GraphQL adapter.
    query = (
        'query ($version: String!) { datasetRecords(datasetId: "synthetic.observations", '
        'version: $version, columns: ["value", "year"], first: 2) '
        '{ records artifactSha256 nextOffset } }'
    )
    graph = http.post(
        "/graphql", json={"query": query, "variables": {"version": version}}, headers=AUTH
    )
    assert graph.status_code == 200
    assert graph.json()["data"]["datasetRecords"] == {
        "records": [["1.5", "2020"], [None, "2021"]],
        "artifactSha256": sha256(parquet),
        "nextOffset": None,
    }
    path.write_bytes(b"corrupt")
    failed = http.get(url, headers=AUTH)
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "ARTIFACT_UNAVAILABLE"
    assert path.read_bytes() == b"corrupt"
    assert str(path) not in failed.text
    path.unlink()
    assert http.get(url, headers=AUTH).status_code == 503


def test_canonical_mode_reads_only_approved_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    version, parquet = publish_fixture(tmp_path)
    cache = tmp_path / "api-cache"

    def forbid_discovery(*args: object, **kwargs: object) -> None:
        raise AssertionError("Canonical API must not list or search the remote archive.")

    for name in ("list", "search", "versions"):
        monkeypatch.setattr(DataClient, name, forbid_discovery)

    monkeypatch.setenv("DPL_API_MODE", "canonical")
    monkeypatch.setenv("DPL_API_ARCHIVE", "local")
    monkeypatch.setenv("DPL_API_LOCAL_ARCHIVE", str(tmp_path / "archive"))
    monkeypatch.setenv("DPL_API_PINS", json.dumps([{"dataset_id": DATASET, "version": version}]))
    monkeypatch.setenv("DATA_PLATFORM_CACHE_DIR", str(cache))
    http = TestClient(create_app(token=TOKEN))
    assert http.get("/health/live").status_code == 200
    assert http.get("/v1/datasets").status_code == 401
    assert not cache.exists()

    unknown = "/v1/datasets/unapproved.table/versions/" + version + "/download"
    assert http.get(unknown, headers=AUTH).status_code == 404
    assert not cache.exists()

    page = http.get("/v1/datasets", params={"q": "synthetic year"}, headers=AUTH)
    assert page.status_code == 200
    records = page.json()["nodes"]
    assert len(records) == 1
    assert records[0]["version"] == version
    assert records[0]["artifact_sha256"] == sha256(parquet)
    assert records[0]["columns"] == ["year", "value"]
    assert records[0]["sources"] == ["synthetic"]

    # Metadata discovery must fetch only the approved catalogue, not the artifact.
    artifact = cache / "curated" / "parquet" / "v1" / f"{sha256(parquet)}.parquet"
    assert not artifact.exists()
    url = f"/v1/datasets/{DATASET}/versions/{version}/download"
    assert http.get(url.replace(version, "9" * 64), headers=AUTH).status_code == 404
    assert not artifact.exists()
    download = http.get(url, headers=AUTH)
    assert download.status_code == 200
    assert download.content == parquet
    assert artifact.read_bytes() == parquet

    # Cache hits must keep working without the archive. Corruption must fail closed.
    shutil.rmtree(tmp_path / "archive")
    assert http.get(url, headers=AUTH).content == parquet
    artifact.write_bytes(b"corrupt")
    failed = http.get(url, headers=AUTH)
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "ARTIFACT_UNAVAILABLE"
    assert artifact.read_bytes() == b"corrupt"
