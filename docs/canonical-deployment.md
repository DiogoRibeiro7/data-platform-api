# Canonical archive deployment

The default API remains offline. Canonical mode is an explicit operator decision, not
a request parameter. It serves only a small, approved list of exact dataset/version
pins through the existing access SDK. It does not expose a general provider query
interface or enumerate remote objects.

## Configuration

| Setting | Requirement |
| --- | --- |
| DPL_API_MODE | canonical |
| DPL_API_ARCHIVE | r2 (Cloudflare) or local (integration testing) |
| DPL_API_PINS | JSON array of 1–16 distinct dataset_id/version objects |
| DATA_PLATFORM_CACHE_DIR | Absolute dedicated cache directory inside the runtime |
| DPL_CURATED_BUCKET | Canonical R2 curated bucket |
| DPL_CURATED_ENDPOINT | Standard HTTPS R2 endpoint, or set R2_ACCOUNT_ID |
| R2_ACCOUNT_ID | Optional account ID, deriving the standard endpoint |
| DPL_CURATED_READ_ACCESS_KEY_ID | Dedicated read-only credential, secret injection |
| DPL_CURATED_READ_SECRET_ACCESS_KEY | Dedicated read-only credential, secret injection |
| DPL_API_TOKEN | Random URL-safe API bearer token, secret injection |
| DPL_API_LOCAL_ARCHIVE | Existing absolute archive directory, only in local mode |

Select pins from the accepted catalogues, not a mutable latest pointer. Example
configuration structure (the placeholder must be replaced with a real SHA-256):

```json
[
  {
    "dataset_id": "synthetic.observations",
    "version": "<full lowercase catalogue SHA-256>"
  }
]
```

All credentials are injected at runtime by the operator. Do not copy the publisher
pair into reader settings: the credential itself must be restricted to read-only
access to the curated bucket. The API forwards only the explicit reader settings
to the SDK and requires least-privilege access. The SDK performs endpoint and
credential validation before opening its R2 client.

The archive is immutable; only the cache is writable. Use a dedicated cache with a
single API worker and no external writer. Cache entries are verified and never
silently repaired or replaced. The SDK limits cache storage to 128 MiB of managed
entries and limits individual Parquet artifacts to 8 MiB. No automatic eviction is
implemented. Existing entries count towards the cache budget. The lock serializes
operations within one process, not across replicas. Use a separately bounded disk or
volume and monitor it: the SDK budget is not an operating-system disk quota.

Metadata discovery calls describe() for the approved pins. Search matches their
exposed metadata. A missing or corrupt approved catalogue fails closed. Each cache
miss reads only the named canonical object; no remote listing, alternate provider
or implicit version substitution is allowed. Only unpartitioned v1/v2 catalogue
pins are supported in canonical mode.

## Local Docker trial

Prepare an empty, dedicated writable cache and inject the settings above into the
operator environment. Set DPL_API_CACHE_DIR to the host cache path; Compose maps it
to /data/cache. The container's non-root UID 10001 must be able to write there.
The base Compose file still mounts its cache read-only for offline operation.

```bash
docker compose -f compose.yaml -f compose.canonical.yaml up --build -d
```

The service is published on loopback only. Test liveness, authenticated catalogue
discovery and a pinned download; verify the downloaded SHA-256 independently.
Stop the service with the same Compose files and the down subcommand. Do not share
a rendered Compose configuration containing secrets. A development-only unlocked
build still requires an explicit DPL_API_ALLOW_UNLOCKED=1 setting.

## Hosted deployment gates

The private data-platform control plane will own provider configuration, secrets,
approved pins, rollout and resource limits. A serverless container runtime such as
Cloud Run is a candidate, but this change creates no cloud resources and makes no
deployment request.

Before enabling a hosted endpoint, require:

- reviewed Poetry lock and an immutable base image; successful CI and container smoke tests;
- immutable private image publication and an approved tag/digest in the control plane;
- dedicated read-only R2 credentials, verified approved catalogue and artifact pins;
- TLS and authenticated ingress; separate identity and authorization review;
- one worker per instance, a dedicated bounded cache, and explicit memory, CPU,
  maximum instance, concurrency, timeout and spending controls;
- an authenticated staging smoke test using only approved pins, checking both
  transports, integrity, cache misses and failure handling;
- documented rollback to the preceding image digest and pin inventory.

The local process lock does not coordinate multiple hosted instances. Each instance
would need an isolated cache; a hosted ephemeral cache can be lost when an instance
stops, so cold requests may repeat archive reads. The connector currently owns
network timeouts/retries; a true wall-clock deadline, cancellation and quota gate
still require integration work before production exposure.
