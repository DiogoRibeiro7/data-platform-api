"""Bounded projections over verified Parquet artifacts, without arbitrary SQL."""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from importlib import import_module

from data_platform_api.catalogue import ApiError, Record
from data_platform_api.downloads import ArtifactReader, download_parquet

MAX_RECORDS = 100
MAX_COLUMNS = 16
MAX_SCAN_ROWS = 100_000
MAX_SCAN_BYTES = 32 * 1024 * 1024
MAX_ROW_GROUPS = 256
MAX_PHYSICAL_COLUMNS = 128
MAX_CELL_BYTES = 4096
MAX_PAGE_BYTES = 256 * 1024
_COUNT = re.compile(r"[0-9]{1,20}")


@dataclass(frozen=True, slots=True)
class Column:
    """A selected column and its Arrow type."""

    name: str
    data_type: str


@dataclass(frozen=True, slots=True)
class RecordPage:
    """A deterministic slice in physical Parquet row order with its immutable identity."""

    dataset_id: str
    version: str
    artifact_sha256: str
    columns: tuple[Column, ...]
    rows: tuple[tuple[str | None, ...], ...]
    total_rows: int
    next_offset: int | None


def _cell(value: object) -> str | None:
    """Preserve scalar precision without GraphQL Int or JSON number coercion."""
    if value is None:
        return None
    if isinstance(value, bool):
        result = "true" if value else "false"
    elif isinstance(value, str | int | float | Decimal):
        result = str(value)
    elif isinstance(value, date):
        result = value.isoformat()
    else:
        raise ApiError("UNSUPPORTED_COLUMN_TYPE")
    if len(result.encode("utf-8")) > MAX_CELL_BYTES:
        raise ApiError("RECORD_LIMIT")
    return result


def _validate(
    record: Record, columns: tuple[str, ...], first: int, offset: int
) -> int:
    if (
        not 1 <= first <= MAX_RECORDS
        or not 0 <= offset <= MAX_SCAN_ROWS
        or not 1 <= len(columns) <= MAX_COLUMNS
        or len(set(columns)) != len(columns)
        or any(not name or len(name) > 256 or name not in record.columns for name in columns)
    ):
        raise ApiError("INVALID_ARGUMENT")
    if _COUNT.fullmatch(record.rows) is None:
        raise ApiError("ARTIFACT_UNAVAILABLE")
    count = int(record.rows)
    if count > MAX_SCAN_ROWS:
        raise ApiError("RECORD_LIMIT")
    if offset > count:
        raise ApiError("INVALID_ARGUMENT")
    return count


def _read_page(
    payload: bytes,
    record: Record,
    columns: tuple[str, ...],
    first: int,
    offset: int,
    count: int,
) -> RecordPage:
    # Arrow is provided by the access SDK. Load it only for record queries.
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    reader = pq.ParquetFile(io.BytesIO(payload))
    metadata = reader.metadata
    if metadata.num_rows != count:
        raise ApiError("ARTIFACT_UNAVAILABLE")
    if metadata.num_row_groups > MAX_ROW_GROUPS or metadata.num_columns > MAX_PHYSICAL_COLUMNS:
        raise ApiError("RECORD_LIMIT")

    # Check declared uncompressed sizes before decoding any row group. This is a
    # conservative bound on a verified artifact, not an OS-level memory guarantee.
    total_bytes = 0
    for index in range(metadata.num_row_groups):
        group = metadata.row_group(index)
        for column_index in range(group.num_columns):
            size = group.column(column_index).total_uncompressed_size
            if size < 0:
                raise ApiError("ARTIFACT_UNAVAILABLE")
            total_bytes += size
            if total_bytes > MAX_SCAN_BYTES:
                raise ApiError("RECORD_LIMIT")

    schema = reader.schema_arrow
    if len(schema.names) != len(set(schema.names)):
        raise ApiError("ARTIFACT_UNAVAILABLE")
    descriptors = []
    for name in columns:
        if name not in schema.names:
            raise ApiError("ARTIFACT_UNAVAILABLE")
        kind = schema.field(name).type
        # Flat primitive values only. Nested, binary and timestamp values need
        # separate explicitly specified encodings.
        if not (
            pa.types.is_boolean(kind)
            or pa.types.is_integer(kind)
            or pa.types.is_floating(kind)
            or pa.types.is_decimal(kind)
            or pa.types.is_string(kind)
            or pa.types.is_large_string(kind)
            or pa.types.is_date(kind)
        ):
            raise ApiError("UNSUPPORTED_COLUMN_TYPE")
        descriptors.append(Column(name=name, data_type=str(kind)))

    rows: list[tuple[str | None, ...]] = []
    end = min(offset + first, count)
    position = 0
    if end > offset:
        for batch in reader.iter_batches(
            batch_size=256, columns=list(columns), use_threads=False
        ):
            if set(batch.schema.names) != set(columns):
                raise ApiError("ARTIFACT_UNAVAILABLE")
            batch_end = position + batch.num_rows
            if batch_end > offset:
                begin = max(offset - position, 0)
                stop = min(end - position, batch.num_rows)
                selected = batch.slice(begin, stop - begin)
                for row in selected.to_pylist():
                    rows.append(tuple(_cell(row[name]) for name in columns))
            position = batch_end
            if position >= end:
                break
    if len(rows) != end - offset:
        raise ApiError("ARTIFACT_UNAVAILABLE")
    if len(json.dumps(rows, ensure_ascii=True).encode("ascii")) > MAX_PAGE_BYTES:
        raise ApiError("RECORD_LIMIT")
    return RecordPage(
        dataset_id=record.dataset_id,
        version=record.version,
        artifact_sha256=record.artifact_sha256,
        columns=tuple(descriptors),
        rows=tuple(rows),
        total_rows=count,
        next_offset=end if end < count else None,
    )


def query_records(
    record: Record,
    artifact_reader: ArtifactReader,
    *,
    columns: tuple[str, ...],
    first: int = 20,
    offset: int = 0,
) -> RecordPage:
    """Verify a pinned artifact, then return an explicitly bounded projection."""
    if record.partition_set is not None or record.partition_column is not None:
        raise ApiError("PARTITIONED_DATASET")
    count = _validate(record, columns, first, offset)
    artifact = download_parquet(record, artifact_reader)
    try:
        return _read_page(artifact.payload, record, columns, first, offset, count)
    except ApiError:
        raise
    except Exception:
        # Arrow can include data, filesystem or other internals in error messages.
        raise ApiError("ARTIFACT_UNAVAILABLE") from None
