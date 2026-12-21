"""The read-only MCP adapter, run against the real API application in-process."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx2
import pytest

pytest.importorskip("mcp")

from mcp import Client
from mcp.types import CallToolResult

from data_platform_api import app as app_module
from data_platform_api import catalogue, downloads, records
from data_platform_api.app import create_app
from data_platform_api.catalogue import Record
from data_platform_api.mcp_server import (
    MAX_ARTIFACT_BYTES,
    MAX_COLUMNS,
    MAX_JSON_BYTES,
    MAX_PAGE,
    MAX_RECORDS,
    ApiClient,
    ConfigurationError,
    Settings,
    build_server,
    main,
)

TOKEN = "t" * 40
WRONG = "w" * 40
VERSION = "1" * 64
OTHER = "2" * 64
PARTITION_SET = "4" * 64
DATASET = "example.observations"
TOOLS = {
    "search_datasets",
    "list_dataset_versions",
    "get_dataset_version",
    "query_records",
    "inspect_provenance",
}


def parquet() -> bytes:
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    table = pa.table({
        "year": pa.array([2020, 2021, 2022], type=pa.int64()),
        "value": pa.array([1.5, None, -2.25], type=pa.float64()),
        "country": pa.array(["PRT", "ESP", None], type=pa.string()),
        "nested": pa.array([[1], [2], None], type=pa.list_(pa.int64())),
    })
    output = io.BytesIO()
    pq.write_table(table, output)
    return output.getvalue()


def record(
    dataset_id: str, version: str, payload: bytes, *, partitioned: bool = False
) -> Record:
    return Record(
        dataset_id=dataset_id,
        version=version,
        artifact_sha256=hashlib.sha256(payload).hexdigest(),
        rows="3",
        size_bytes=str(len(payload)),
        layer="silver",
        description=f"Synthetic {dataset_id}",
        columns=("year", "value", "country", "nested"),
        sources=("registry.example",),
        partition_set=PARTITION_SET if partitioned else None,
        partition_column="year" if partitioned else None,
    )


@dataclass
class Catalogue:
    """An injected verified catalogue and artifact reader, counting reads."""

    payload: bytes = field(default_factory=parquet)
    discoveries: int = 0

    def __post_init__(self) -> None:
        self.records = (
            record(DATASET, VERSION, self.payload),
            record(DATASET, OTHER, self.payload),
            record("example.partitioned", VERSION, self.payload, partitioned=True),
        )

    def discover(self, query: str | None, dataset_id: str | None) -> tuple[Record, ...]:
        self.discoveries += 1
        return tuple(
            row
            for row in self.records
            if (dataset_id is None or row.dataset_id == dataset_id)
            and (query is None or query in row.dataset_id)
        )

    def read(self, row: Record) -> bytes:
        return self.payload


class Counting(httpx2.AsyncBaseTransport):
    """Pass requests to the app in-process and remember them."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self.inner = inner
        self.requests: list[httpx2.Request] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return await self.inner.handle_async_request(request)


@pytest.fixture
def source() -> Catalogue:
    return Catalogue()


@pytest.fixture
def transport(source: Catalogue) -> Counting:
    app = create_app(lambda: source, token=TOKEN, artifact_reader=source.read)
    return Counting(httpx2.ASGITransport(app=app))


def adapter(transport: httpx2.AsyncBaseTransport, token: str = TOKEN) -> ApiClient:
    return ApiClient(Settings(base_url="http://127.0.0.1:8000", token=token), transport)


def call(api: ApiClient, tool: str, **arguments: Any) -> CallToolResult:
    async def run() -> CallToolResult:
        async with Client(build_server(api)) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(run())


def ok(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content
    assert isinstance(result.structured_content, dict)
    return result.structured_content


def error(result: CallToolResult) -> str:
    assert result.is_error
    text = "".join(getattr(item, "text", "") for item in result.content)
    assert TOKEN not in text and WRONG not in text
    # The SDK puts "Error executing tool <name>: " before the adapter's own message.
    return re.sub(r"^Error executing tool \w+: ", "", text)


def test_tools_are_read_only_and_advertise_the_api_limits(transport: Counting) -> None:
    async def run() -> list[Any]:
        async with Client(build_server(adapter(transport))) as client:
            return list((await client.list_tools()).tools)

    tools = {tool.name: tool for tool in asyncio.run(run())}
    assert set(tools) == TOOLS
    for tool in tools.values():
        hints = tool.annotations
        assert hints is not None
        assert hints.read_only_hint is True
        assert hints.destructive_hint is False
        assert hints.open_world_hint is False
    schema = tools["query_records"].input_schema["properties"]
    assert schema["columns"]["maxItems"] == MAX_COLUMNS
    assert schema["limit"]["maximum"] == MAX_RECORDS
    assert tools["search_datasets"].input_schema["properties"]["limit"]["maximum"] == MAX_PAGE
    # The adapter's limits are the API's own.
    assert MAX_PAGE == catalogue.MAX_PAGE
    assert (MAX_RECORDS, MAX_COLUMNS) == (records.MAX_RECORDS, records.MAX_COLUMNS)
    assert MAX_ARTIFACT_BYTES == downloads.MAX_DOWNLOAD_BYTES
    assert MAX_JSON_BYTES == app_module.MAX_RESPONSE
    assert transport.requests == []


def test_search_pages_through_every_version(transport: Counting) -> None:
    api = adapter(transport)
    first = ok(call(api, "search_datasets", limit=2))
    assert [(d["dataset_id"], d["version"]) for d in first["datasets"]] == [
        (DATASET, VERSION),
        (DATASET, OTHER),
    ]
    assert first["next_cursor"]
    rest = ok(call(api, "search_datasets", limit=2, cursor=first["next_cursor"]))
    assert [d["dataset_id"] for d in rest["datasets"]] == ["example.partitioned"]
    assert rest["next_cursor"] is None
    found = ok(call(api, "search_datasets", query="partitioned"))
    assert [d["partition_set"] for d in found["datasets"]] == [PARTITION_SET]
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in transport.requests)


def test_versions_and_metadata(transport: Counting, source: Catalogue) -> None:
    api = adapter(transport)
    versions = ok(call(api, "list_dataset_versions", dataset_id=DATASET))
    assert [d["version"] for d in versions["datasets"]] == [VERSION, OTHER]
    described = ok(call(api, "get_dataset_version", dataset_id=DATASET, version=VERSION))
    assert described["artifact_sha256"] == hashlib.sha256(source.payload).hexdigest()
    assert described["columns"] == ["year", "value", "country", "nested"]
    assert described["sources"] == ["registry.example"]
    missing = call(api, "get_dataset_version", dataset_id=DATASET, version="3" * 64)
    assert error(missing) == "NOT_FOUND: Dataset version not found."


def test_records_are_bounded_pages_in_file_order(transport: Counting) -> None:
    api = adapter(transport)
    arguments = {"dataset_id": DATASET, "version": VERSION, "columns": ["country", "value"]}
    first = ok(call(api, "query_records", limit=2, **arguments))
    assert first["columns"] == [
        {"name": "country", "data_type": "string"},
        {"name": "value", "data_type": "double"},
    ]
    assert first["records"] == [["PRT", "1.5"], ["ESP", None]]
    assert (first["total_rows"], first["next_offset"]) == (3, 2)
    second = ok(call(api, "query_records", limit=2, offset=2, **arguments))
    assert second["records"] == [[None, "-2.25"]]
    assert second["next_offset"] is None
    nested = call(api, "query_records", dataset_id=DATASET, version=VERSION, columns=["nested"])
    assert error(nested).startswith("UNSUPPORTED_COLUMN_TYPE: ")
    partitioned = call(
        api, "query_records", dataset_id="example.partitioned", version=VERSION, columns=["year"]
    )
    assert error(partitioned).startswith("PARTITIONED_DATASET: ")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get_dataset_version", {"dataset_id": "../health", "version": VERSION}),
        ("get_dataset_version", {"dataset_id": DATASET, "version": "latest"}),
        ("list_dataset_versions", {"dataset_id": DATASET, "limit": MAX_PAGE + 1}),
        ("search_datasets", {"query": ""}),
        (
            "query_records",
            {
                "dataset_id": DATASET,
                "version": VERSION,
                "columns": [f"c{i}" for i in range(MAX_COLUMNS + 1)],
            },
        ),
        (
            "query_records",
            {"dataset_id": DATASET, "version": VERSION, "columns": ["year"], "limit": 101},
        ),
        ("query_records", {"dataset_id": DATASET, "version": VERSION, "columns": []}),
    ],
)
def test_bad_arguments_never_reach_the_api(
    transport: Counting, tool: str, arguments: dict[str, Any]
) -> None:
    error(call(adapter(transport), tool, **arguments))
    assert transport.requests == []


def test_a_rejected_token_is_reported_without_it(transport: Counting) -> None:
    result = call(adapter(transport, WRONG), "search_datasets")
    assert error(result).startswith("UNAUTHORIZED: ")


def test_provenance_checks_the_served_file(transport: Counting, source: Catalogue) -> None:
    api = adapter(transport)
    result = call(api, "inspect_provenance", dataset_id=DATASET, version=VERSION)
    found = ok(result)
    assert found["verified"] is True
    assert found["computed_sha256"] == found["artifact_sha256"]
    assert found["downloaded_bytes"] == len(source.payload)
    assert found["sources"] == ["registry.example"]
    assert found["check"].startswith("Checked: ")
    # The file is hashed, never returned.
    assert source.payload[:64].hex() not in json.dumps(found)
    assert all(getattr(item, "type", "text") == "text" for item in result.content)


def test_provenance_of_a_partitioned_version_is_not_checked(transport: Counting) -> None:
    found = ok(
        call(adapter(transport), "inspect_provenance", dataset_id="example.partitioned",
             version=VERSION)
    )
    assert found["verified"] is None
    assert found["check"].startswith("Not checked: PARTITIONED_DATASET")
    assert found["computed_sha256"] is None


def test_provenance_detects_a_file_that_does_not_match(source: Catalogue) -> None:
    described = source.records[0].model_dump(mode="json")

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/download"):
            return httpx2.Response(
                200,
                content=b"not the pinned file",
                headers={
                    "X-DPL-Artifact-SHA256": described["artifact_sha256"],
                    "X-DPL-Catalogue-SHA256": VERSION,
                },
            )
        return httpx2.Response(200, json=described)

    found = ok(
        call(adapter(httpx2.MockTransport(handler)), "inspect_provenance", dataset_id=DATASET,
             version=VERSION)
    )
    assert found["verified"] is False
    assert "artifact_sha256" in found["check"] and "Content-Digest" in found["check"]


def test_unavailable_and_oversized_answers() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    down = call(adapter(httpx2.MockTransport(refuse)), "search_datasets")
    assert error(down).startswith("API_UNAVAILABLE: ")

    def huge(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b" " * (MAX_JSON_BYTES + 1))

    oversized = call(adapter(httpx2.MockTransport(huge)), "search_datasets")
    assert error(oversized).startswith("RESPONSE_LIMIT: ")

    def garbled(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"nodes": "not a list"})

    drifted = call(adapter(httpx2.MockTransport(garbled)), "search_datasets")
    assert error(drifted).startswith("API_ERROR: ")


def test_settings_from_the_environment(tmp_path: Path) -> None:
    settings = Settings.from_env({"DPL_API_TOKEN": TOKEN})
    assert settings.base_url == "http://127.0.0.1:8000"
    assert TOKEN not in repr(settings)
    env_file = tmp_path / ".env.api"
    env_file.write_text(
        f"OTHER_SECRET=ignored\nexport DPL_API_TOKEN='{TOKEN}'\n", encoding="utf-8"
    )
    from_file = Settings.from_env(
        {"DPL_API_ENV_FILE": str(env_file), "DPL_API_URL": "https://api.example.org/"}
    )
    assert (from_file.token, from_file.base_url) == (TOKEN, "https://api.example.org")
    assert Settings.from_env({"DPL_API_TOKEN": TOKEN, "DPL_API_URL": "http://[::1]:9000"})


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"DPL_API_TOKEN": "short"},
        {"DPL_API_ENV_FILE": "missing.env"},
        {"DPL_API_TOKEN": TOKEN, "DPL_API_URL": "http://api.example.org"},
        {"DPL_API_TOKEN": TOKEN, "DPL_API_URL": "https://user:pass@api.example.org"},
        {"DPL_API_TOKEN": TOKEN, "DPL_API_URL": "https://api.example.org/v1"},
        {"DPL_API_TOKEN": TOKEN, "DPL_API_URL": "ftp://127.0.0.1"},
        {"DPL_API_TOKEN": TOKEN, "DPL_API_URL": "http://127.0.0.1:99999"},
    ],
)
def test_unsafe_or_missing_settings_are_refused(environ: dict[str, str]) -> None:
    with pytest.raises(ConfigurationError) as raised:
        Settings.from_env(environ)
    assert TOKEN not in str(raised.value)


def test_main_reports_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DPL_API_TOKEN", raising=False)
    monkeypatch.delenv("DPL_API_ENV_FILE", raising=False)
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("data-platform-mcp: Set DPL_API_TOKEN")
