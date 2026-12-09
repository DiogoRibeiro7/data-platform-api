# data-platform-api

Private REST and GraphQL serving application over the verified data-platform-access SDK.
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

## Scope

Read-only offline metadata from access v0.3.0. No data downloads, remote providers,
mutations, subscriptions, deployment or write credentials. The GraphQL endpoint
accepts one bounded query without fragments, directives or introspection. Both
transports share validation, metadata mapping, paging and stable errors; REST uses
snake_case and GraphQL camelCase. SDK calls run on worker threads with request-local
memoization and a new SDK client per request. Metadata is one authorization scope.

The result cap does not bound the SDK's full local catalogue scan. Before deployment,
commit a reviewed dependency lock, add real nonempty verified catalogue tests,
complete execution/concurrency limits and per-dataset authorization as needed, and
configure authenticated hosting. No cloud provider is selected. This private
repository is not yet pinned by the control plane.
