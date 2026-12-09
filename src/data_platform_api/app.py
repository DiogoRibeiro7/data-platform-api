"""FastAPI application factory with one shared catalogue service."""

import hmac
import os
import re
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from graphql import GraphQLError
from pydantic import BaseModel, ConfigDict, ValidationError

from data_platform_api.canonical import CanonicalArchive
from data_platform_api.catalogue import ApiError, CatalogueSession, Page, Record, SourceFactory
from data_platform_api.downloads import ArtifactReader, download_parquet
from data_platform_api.graphql_api import GraphQLContext, schema, validate_query
from data_platform_api.sdk import OfflineCatalogue, read_offline_artifact

MAX_BODY = 16 * 1024
MAX_RESPONSE = 4 * 1024 * 1024
HTTP_STATUS = {
    "INVALID_ARGUMENT": 400,
    "NOT_FOUND": 404,
    "INVALID_CURSOR": 400,
    "CATALOGUE_UNAVAILABLE": 503,
    "CATALOGUE_LIMIT": 503,
    "ARTIFACT_UNAVAILABLE": 503,
    "ARTIFACT_LIMIT": 413,
    "PARTITIONED_DATASET": 409,
    "RECORD_LIMIT": 413,
    "UNSUPPORTED_COLUMN_TYPE": 400,
}


class GraphQLRequest(BaseModel):
    """A single standard JSON query envelope."""

    model_config = ConfigDict(extra="forbid", strict=True)
    query: str
    variables: dict[str, Any] | None = None
    operationName: str | None = None


def _error(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"errors": [{"message": message, "extensions": {"code": code}}]}, status_code=status
    )


def _execute(
    body: GraphQLRequest, session: CatalogueSession, artifact_reader: ArtifactReader
) -> JSONResponse:
    try:
        validate_query(body.query)
    except (GraphQLError, RecursionError):
        return _error("INVALID_QUERY", "Unsupported or invalid query.", 400)
    result = schema.execute_sync(
        body.query,
        variable_values=body.variables,
        operation_name=body.operationName,
        context_value=GraphQLContext(catalogue=session, artifact_reader=artifact_reader),
    )
    payload: dict[str, Any] = {"data": result.data}
    if result.errors:
        errors = []
        for error in result.errors:
            code = (error.extensions or {}).get("code")
            if isinstance(code, str) and code in HTTP_STATUS:
                errors.append({"message": str(ApiError(code)), "extensions": {"code": code}})
            else:
                errors.append({
                    "message": "Query could not be completed.",
                    "extensions": {"code": "GRAPHQL_ERROR"},
                })
        payload["errors"] = errors
    response = JSONResponse(payload)
    if len(response.body) > MAX_RESPONSE:
        return _error("RESPONSE_LIMIT", "Response limit exceeded.", 413)
    return response


def create_app(
    source_factory: SourceFactory | None = None,
    *,
    token: str | None = None,
    artifact_reader: ArtifactReader | None = None,
) -> FastAPI:
    """Build the read-only service; reject absent credentials or invalid configuration."""
    configured = os.environ.get("DPL_API_TOKEN", "") if token is None else token
    if re.fullmatch(r"[A-Za-z0-9_-]{32,}", configured) is None:
        raise ValueError("DPL_API_TOKEN must contain at least 32 URL-safe characters.")
    secret = configured.encode("ascii")
    cursor_key = hmac.digest(secret, b"data-platform-api/cursor/v1", "sha256")

    # Explicitly injected adapters are used by tests and trusted application composition.
    # Otherwise only the operator can opt into canonical access.
    factory: SourceFactory
    reader: ArtifactReader
    if source_factory is None and artifact_reader is None:
        mode = os.environ.get("DPL_API_MODE", "offline")
        if mode == "canonical":
            canonical = CanonicalArchive.from_env(os.environ)
            factory = canonical.source
            reader = canonical.read
        elif mode == "offline":
            factory = OfflineCatalogue
            reader = read_offline_artifact
        else:
            raise ValueError("DPL_API_MODE must be offline or canonical.")
    else:
        factory = OfflineCatalogue if source_factory is None else source_factory
        reader = read_offline_artifact if artifact_reader is None else artifact_reader

    app = FastAPI(
        title="Data Platform API", version="0.1.0", docs_url=None,
        redoc_url=None, openapi_url=None,
    )

    # Do not instantiate the source until an authenticated operation needs it.
    def session(
        authorization: Annotated[str | None, Header()] = None,
    ) -> CatalogueSession:
        if not hmac.compare_digest(b"Bearer " + secret, (authorization or "").encode("utf-8")):
            raise HTTPException(
                status_code=401,
                detail={"code": "UNAUTHORIZED"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        return CatalogueSession(factory, cursor_key)

    @app.exception_handler(ApiError)
    async def public_error(_request: Request, error: ApiError) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": error.code, "message": str(error)}},
            status_code=HTTP_STATUS[error.code],
        )

    @app.get("/health/live")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/datasets")
    def datasets(
        current: Annotated[CatalogueSession, Depends(session)],
        q: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> Page:
        return current.page(query=q, first=limit, after=cursor)

    @app.get("/v1/datasets/{dataset_id}/versions")
    def versions(
        dataset_id: str,
        current: Annotated[CatalogueSession, Depends(session)],
        limit: int = 20,
        cursor: str | None = None,
    ) -> Page:
        return current.page(dataset_id=dataset_id, first=limit, after=cursor)

    @app.get("/v1/datasets/{dataset_id}/versions/{version}")
    def dataset(
        dataset_id: str,
        version: str,
        current: Annotated[CatalogueSession, Depends(session)],
    ) -> Record:
        return current.get(dataset_id, version)

    @app.get("/v1/datasets/{dataset_id}/versions/{version}/download")
    def download(
        dataset_id: str,
        version: str,
        current: Annotated[CatalogueSession, Depends(session)],
    ) -> Response:
        """Serve the exact verified Parquet artifact, never a filesystem path."""
        record = current.get(dataset_id, version)
        artifact = download_parquet(record, reader)
        return Response(
            content=artifact.payload,
            media_type="application/vnd.apache.parquet",
            headers={
                "Content-Disposition": f'attachment; filename="{artifact.sha256}.parquet"',
                "Content-Digest": artifact.content_digest,
                "ETag": f'"{artifact.sha256}"',
                "X-DPL-Catalogue-SHA256": record.version,
                "X-DPL-Artifact-SHA256": artifact.sha256,
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Accept-Ranges": "none",
            },
        )

    @app.post("/graphql")
    async def graphql(
        request: Request, current: Annotated[CatalogueSession, Depends(session)]
    ) -> JSONResponse:
        media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if media_type != "application/json":
            raise HTTPException(status_code=415, detail={"code": "UNSUPPORTED_MEDIA_TYPE"})
        buffer = bytearray()
        async for chunk in request.stream():
            if len(buffer) + len(chunk) > MAX_BODY:
                raise HTTPException(status_code=413, detail={"code": "REQUEST_LIMIT"})
            buffer.extend(chunk)
        try:
            body = GraphQLRequest.model_validate_json(bytes(buffer))
        except ValidationError:
            raise HTTPException(status_code=400, detail={"code": "INVALID_REQUEST"}) from None
        # The SDK is synchronous: do not block the ASGI event loop.
        return await run_in_threadpool(_execute, body, current, reader)

    return app
