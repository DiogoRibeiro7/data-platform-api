"""Typed GraphQL schema and restricted first-slice query envelope."""

from __future__ import annotations

import strawberry
from graphql import (
    FieldNode,
    GraphQLError,
    OperationDefinitionNode,
    OperationType,
    SelectionSetNode,
    parse,
)
from strawberry.types import Info

from data_platform_api.catalogue import ApiError, CatalogueSession, Page, Record


def validate_query(query: str) -> None:
    """Bound syntax complexity before executing any resolvers."""
    document = parse(query, max_tokens=512)
    if len(document.definitions) != 1:
        raise GraphQLError("Exactly one query operation is required.")
    operation = document.definitions[0]
    if not isinstance(operation, OperationDefinitionNode) or (
        operation.operation != OperationType.QUERY or operation.directives
    ):
        raise GraphQLError("Only query operations are supported.")
    if len(operation.selection_set.selections) > 4:
        raise GraphQLError("Too many root fields.")
    fields = aliases = 0

    def visit(selection: SelectionSetNode, depth: int) -> None:
        nonlocal fields, aliases
        if depth > 5:
            raise GraphQLError("Query depth exceeded.")
        for node in selection.selections:
            if not isinstance(node, FieldNode) or node.directives:
                raise GraphQLError("Fragments and directives are not supported.")
            if node.name.value.startswith("__"):
                raise GraphQLError("Introspection is disabled.")
            fields += 1
            aliases += int(node.alias is not None)
            if fields > 40 or aliases > 8:
                raise GraphQLError("Query complexity exceeded.")
            if node.selection_set is not None:
                visit(node.selection_set, depth + 1)

    visit(operation.selection_set, 1)


@strawberry.type
class Dataset:
    dataset_id: str
    version: str
    artifact_sha256: str
    rows: str
    size_bytes: str
    layer: str
    description: str
    columns: list[str]
    sources: list[str]
    partition_set: str | None
    partition_column: str | None

    @classmethod
    def from_record(cls, record: Record) -> Dataset:
        return cls(
            dataset_id=record.dataset_id,
            version=record.version,
            artifact_sha256=record.artifact_sha256,
            rows=record.rows,
            size_bytes=record.size_bytes,
            layer=record.layer,
            description=record.description,
            columns=list(record.columns),
            sources=list(record.sources),
            partition_set=record.partition_set,
            partition_column=record.partition_column,
        )


@strawberry.type
class PageInfo:
    has_next_page: bool
    end_cursor: str | None


@strawberry.type
class DatasetPage:
    nodes: list[Dataset]
    page_info: PageInfo

    @classmethod
    def from_page(cls, page: Page) -> DatasetPage:
        return cls(
            nodes=[Dataset.from_record(item) for item in page.nodes],
            page_info=PageInfo(
                has_next_page=page.page_info.has_next_page,
                end_cursor=page.page_info.end_cursor,
            ),
        )


def _public_error(error: ApiError) -> GraphQLError:
    return GraphQLError(str(error), extensions={"code": error.code})


@strawberry.type
class Query:
    @strawberry.field
    def datasets(
        self,
        info: Info[CatalogueSession, None],
        query: str | None = None,
        first: int = 20,
        after: str | None = None,
    ) -> DatasetPage:
        """List or search verified versions."""
        try:
            return DatasetPage.from_page(info.context.page(query=query, first=first, after=after))
        except ApiError as error:
            raise _public_error(error) from None

    @strawberry.field
    def dataset_versions(
        self,
        info: Info[CatalogueSession, None],
        dataset_id: str,
        first: int = 20,
        after: str | None = None,
    ) -> DatasetPage:
        """List immutable versions of a dataset."""
        try:
            return DatasetPage.from_page(
                info.context.page(dataset_id=dataset_id, first=first, after=after)
            )
        except ApiError as error:
            raise _public_error(error) from None

    @strawberry.field
    def dataset(
        self, info: Info[CatalogueSession, None], dataset_id: str, version: str
    ) -> Dataset:
        """Resolve a specific dataset version."""
        try:
            return Dataset.from_record(info.context.get(dataset_id, version))
        except ApiError as error:
            raise _public_error(error) from None


schema = strawberry.Schema(query=Query)
