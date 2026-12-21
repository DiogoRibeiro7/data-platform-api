# data-platform-api

REST and GraphQL serving application over the verified data-platform-access SDK.
Deployment settings and credentials remain in the private control plane.

## Run locally

Python 3.11–3.14 and Poetry 2.x.

```bash
poetry install
poetry run ruff check .
poetry run mypy src tests
poetry run pytest
```

Set DPL_API_TOKEN to a randomly generated URL-safe secret of at least 32 characters
in the environment. Optionally set DATA_PLATFORM_CACHE_DIR to the existing verified
SDK cache. Never commit secrets.

```bash
poetry run uvicorn data_platform_api.app:create_app --factory --host 127.0.0.1 --port 8000
```

All catalogue operations require Authorization: Bearer <token>. GET /health/live
does not read the catalogue.

| REST | GraphQL |
| --- | --- |
| GET /v1/datasets?q=...&limit=20 | datasets(query: ..., first: 20) |
| GET /v1/datasets/{dataset_id}/versions | datasetVersions(datasetId: ...) |
| GET /v1/datasets/{dataset_id}/versions/{version} | dataset(datasetId: ..., version: ...) |
| GET /v1/datasets/{dataset_id}/versions/{version}/download | Not exposed through GraphQL |

POST /graphql accepts a JSON query envelope with query, variables and operationName.

```graphql
query Catalogue {
  datasets(first: 20) {
    nodes {
      datasetId
      version
      artifactSha256
      rows
      columns
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
```

Use cursor (REST) or after (GraphQL) to continue a page. Cursors are signed and tied
to the discovery scope and content; changed snapshots are rejected. Rows and byte
counts are decimal strings in both interfaces to preserve precision beyond GraphQL
Int and JavaScript's safe integer range.

## Verified Parquet downloads

The download endpoint returns the original cached Parquet bytes, not a re-encoded table.
Use a full catalogue SHA-256 from the catalogue response. The bearer token is required.
The server checks the catalogue's declared size before reading the artifact, with a fixed
8 MiB per-download limit. It resolves the SDK's verified path, checks the retrieval metadata,
then reads a bounded immutable byte buffer and verifies its size and SHA-256 again before
sending anything. The response includes a strong ETag, RFC 9530 Content-Digest and explicit
catalogue/artifact SHA-256 headers. It is not cacheable and does not support byte ranges.
A client should verify the downloaded file against the expected artifact SHA-256 from its pin.

A missing or corrupt cached artifact returns 503; an oversized artifact returns 413;
a partitioned table returns 409. Unknown versions return 404, malformed versions 400.
No alternate provider or version is attempted. Partition-aware downloads and v4 placement
catalogue discovery remain deferred. The full response is buffered by design; this is not
unbounded streaming and does not support bulk files above the limit.

## Bounded GraphQL record queries

Use an explicit dataset ID, catalogue SHA-256, column projection and row page:

```graphql
query Preview($version: String!) {
  datasetRecords(
    datasetId: "synthetic.observations"
    version: $version
    columns: ["year", "value"]
    first: 20
    offset: 0
  ) {
    version
    artifactSha256
    columns { name dataType }
    records
    totalRows
    nextOffset
  }
}
```

Each record is an array in the requested column order. Non-null scalar values are
strings, interpreted using the corresponding Arrow data type; null remains null.
This preserves large integers and decimals and permits round-trip floating-point
strings, including inf and nan. Supported columns: boolean, integer, floating-point,
decimal, string and date. Binary, timestamp and nested columns are refused explicitly.
Pagination uses the original pinned Parquet row order; pass nextOffset to continue.

The endpoint allows one record query per GraphQL operation. It verifies the original
artifact and enforces the existing 8 MiB compressed size limit, a 100,000-row scan
limit, at most 32 MiB declared uncompressed column-chunk data, 256 row groups,
128 physical columns, 16 projected columns, 100 returned rows, 4 KiB per cell and
256 KiB serialized record values. These are conservative application limits, not a
hard operating-system memory or execution-time guarantee. Oversized datasets or
projections fail closed, rather than silently truncating data. No arbitrary SQL,
filters, joins, client-selected providers, partitioned datasets or latest-version fallback
are accepted. Use the access SDK and SQL engines for larger analytical workloads.

## Read-only MCP adapter

An optional Model Context Protocol server lets an agent read the catalogue through this
API. It is an HTTP client of a running API: it holds the API's URL and bearer token, and
never the SDK cache, storage credentials or provider settings. Install the `mcp` extra
and run it over stdio:

```bash
poetry sync --extras mcp
poetry run data-platform-mcp        # or: python -m data_platform_api.mcp_server
```

| Setting | Meaning |
| --- | --- |
| `DPL_API_URL` | The API's root URL; default `http://127.0.0.1:8000`. Plain http is accepted only for this machine; anything else must be https, with no credentials, path or query. |
| `DPL_API_TOKEN` | The API's bearer token. |
| `DPL_API_ENV_FILE` | Instead of `DPL_API_TOKEN`: a dotenv file from which only `DPL_API_TOKEN` is read, so the token stays out of the MCP client's configuration. |

```json
{
  "mcpServers": {
    "data-platform": {
      "command": "data-platform-mcp",
      "env": { "DPL_API_ENV_FILE": "/path/to/.env.api" }
    }
  }
}
```

| Tool | API call | Returns |
| --- | --- | --- |
| `search_datasets` | `GET /v1/datasets` | Dataset versions matching the words, or all; pages of up to 100 |
| `list_dataset_versions` | `GET /v1/datasets/{id}/versions` | Every immutable version of one dataset |
| `get_dataset_version` | `GET /v1/datasets/{id}/versions/{version}` | Rows, size, columns, layer and sources of one version |
| `query_records` | `datasetRecords` (GraphQL) | Up to 100 rows and 16 columns of one version, in file order |
| `inspect_provenance` | the version, then its download | Sources and identities, and whether the served file matches them |

Every tool is annotated read-only and makes one API call (`inspect_provenance` makes
two). Inputs carry the API's own limits and are checked before any request; the API
still enforces them. `inspect_provenance` hashes the downloaded file against the
version's artifact SHA-256, size, identity headers and `Content-Digest`, then discards it:
no tool returns file bytes. Errors carry only the API's public code and message. There
is no SQL, filter, write, latest-version fallback or pipeline status.

## Docker (local deployment)

The image runs the REST and GraphQL interfaces together in a single non-root ASGI
worker. It listens on the container's PORT (8080 by default) and exposes a liveness
probe at /health/live. Docker Compose publishes the port on host loopback only
(default 8000), mounts the existing verified SDK cache read-only and applies CPU,
memory, process and privilege limits. The container does not download upstream data
or require provider credentials. It can start with an empty cache.

Builds use the committed Poetry lock and digest-pinned base images. For example, in PowerShell:

```powershell
$env:DPL_API_CACHE_DIR = "C:\path\to\verified-cache"
$env:DPL_API_TOKEN = (python -c "import secrets; print(secrets.token_urlsafe(32))")
docker compose up --build -d
curl.exe http://127.0.0.1:8000/health/live
curl.exe -H "Authorization: Bearer $env:DPL_API_TOKEN" http://127.0.0.1:8000/v1/datasets
docker compose down
```

The cache directory must already exist and contain the SDK's raw/ and curated/
layout if populated. On Linux, ensure UID/GID 10001 can read and traverse the
mounted cache without granting broader access to sensitive datasets. The token is
injected at runtime; do not put it in a Dockerfile, image, committed environment
file or shared Compose configuration output.

The opt-in Docker smoke test builds the image and exercises liveness, authenticated
REST and GraphQL, and unauthorized access with external networking disabled. It
runs on GitHub-hosted runners only. Do not attach private self-hosted runners to
this public repository.

This is a local deployment baseline, not a hosted production release. Explicit
hosted identity/TLS configuration, a verified cache provisioning strategy and
resource-control validation remain required.
The current offline cache mount cannot simply be replaced by an ephemeral hosted
filesystem. No cloud resource, schedule or paid infrastructure is created by these files.

## Canonical archive (opt-in)

The default remains offline. An operator can enable canonical mode with a bounded
allowlist of exact dataset/catalogue pins and a dedicated read-only R2 credential.
REST and GraphQL then fetch verified cache misses through the same access SDK,
without remote catalogue enumeration or provider fallback. Use a dedicated writable
cache; the offline Compose configuration remains read-only. See
[canonical deployment](docs/canonical-deployment.md) for configuration, the optional
Compose override and hosted release gates.

## Release validation

Use the manual **Prepare API release candidate** workflow from main to generate the
Poetry lock when absent, resolve the Docker base image digest and validate the resulting
candidate. Enable the optional create_review_branch input to push a new branch
containing only the validated lock and Dockerfile. The workflow never opens a PR,
merges main, publishes an image or provisions a service. Review the branch and its
workflow evidence before merging. Diagnostics are uploaded when the runner starts
and the validation command produces a log.

The workflow uses a GitHub-hosted Linux runner. Alternatively, run the same
validation on a trusted local machine with
Python 3.13, Poetry 2.5.1, Git, and Docker (including Buildx):

```bash
python tools/release_candidate.py
```

Start from a clean checkout. The command generates a lock only when one is absent,
keeps an existing digest pin, verifies dependencies, runs lint, strict typing,
tests and package building, builds the locked Docker image and exercises it with
networking disabled. No image is pushed. A failed command stops the process; any
generated local files remain for inspection and must not be committed as validated.
Successful validation permits review of poetry.lock and Dockerfile, not deployment.
Deployment operators must record the reviewed commit and recheck its SDK pins. Docker base image pinning does not freeze operating-system package
repositories or establish byte-for-byte image reproducibility.

## Image publication

The manual **Publish API image** workflow on main revalidates the committed lock,
runs all quality checks, builds a linux/amd64 image, and smoke-tests that exact
image with external networking disabled before authenticating to GitHub Container
Registry (GHCR). Select the explicit publish input to authorize publication.

The workflow publishes a unique commit/run tag and records the immutable
repository@sha256 digest in its summary and api-image-receipt.json artifact.
Deployments must use the recorded digest rather than a mutable tag. It includes
application code and dependencies only, not a dataset, deployment configuration,
or runtime credential. Package visibility and pull permissions are managed
separately by the owner. Publication does not create a hosting service.

## CI runners

All workflows use GitHub-hosted runners. Never register or grant access to private
self-hosted runners in this public repository; a pull request can modify workflow
files. Repository runner access must be checked separately.

## Scope

Read-only metadata, bounded downloads, GraphQL record queries and an optional MCP
adapter over them, from access v0.5.0
(with lakehouse v0.5.0, under PolyForm Noncommercial 1.0.0).
Offline by default; canonical archive reads are opt-in. No mutations, subscriptions,
hosted deployment or write credentials. The GraphQL endpoint
accepts one bounded query without fragments, directives or introspection. Both
transports share validation, metadata mapping, paging and stable errors; REST uses
snake_case and GraphQL camelCase. SDK calls run on worker threads with request-local
memoization and a new SDK client per request. Metadata is one authorization scope.

The result cap does not bound the SDK's full local catalogue scan. Before deployment,
confirm the locked image passes CI, complete execution/concurrency limits and
per-dataset authorization as needed, and configure authenticated hosting. No
cloud provider is selected here.

## License

[PolyForm Noncommercial License 1.0.0](LICENSE), since 2026-12-10. Any noncommercial use is
permitted, including personal research and use by educational, public research and government
institutions. Commercial use needs a separate licence from the copyright holder
([DiogoRibeiro7](https://github.com/DiogoRibeiro7)).

Everything published here before 2026-12-10 remains available under the MIT License.
