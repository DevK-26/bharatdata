"""Response models of the public API.

``source``, ``licence`` and ``attribution`` are fields of the schema, not a footer (BLUEPRINT §7,
CLAUDE.md): every successful response model below inherits :class:`Attributed`, so none can be
written without them. Out-of-scope or unknown datasets answer 404 with a plain ``{"detail": ...}``
and carry no data, hence no attribution.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from bharatdata.registry import LICENCES, DatasetEntry
from bharatdata.store.query import filterable_columns, time_column
from bharatdata.store.snapshots import Snapshot

PLATFORM_NAME = "OGD Platform India (data.gov.in)"
PLATFORM_URL = "https://data.gov.in/"
DEFAULT_ROWS_LIMIT = 100
MAX_ROWS_LIMIT = 1000
DEFAULT_SNAPSHOTS_LIMIT = 50
MAX_SNAPSHOTS_LIMIT = 500

# Shown (verbatim) wherever a response or page serves a snapshot with ``is_sample`` set. Sample data is
# illustrative values loaded by ``python -m bharatdata.seed``; it must never be mistaken for government data.
SAMPLE_NOTICE = (
    "SAMPLE DATA: these are illustrative values loaded for demonstration, NOT data published by the "
    "Government of India, and they must not be used or cited as such."
)

ColumnType = Literal["string", "integer", "float", "date", "datetime", "boolean"]


class Licence(BaseModel):
    id: str = Field(description="Licence id, e.g. GODL-India", examples=["GODL-India"])
    name: str = Field(description="Full licence name", examples=[LICENCES["GODL-India"]])


class Source(BaseModel):
    name: str = Field(description="Where the data comes from", examples=[PLATFORM_NAME])
    publisher: str = Field(description="The ministry / body that publishes the data")
    url: str = Field(description="Catalogue page of the source")
    resource_id: str | None = Field(None, description="data.gov.in resource id; null until verified")
    resource_id_verified: bool = Field(description="False while the resource id is still TODO_VERIFY")


class Attributed(BaseModel):
    """Provenance carried by EVERY successful response."""

    source: Source
    licence: Licence
    attribution: str = Field(description="Ready-to-paste attribution text (GODL requires it)")


class Column(BaseModel):
    name: str
    type: ColumnType
    filterable: bool = Field(description="True: accepts an exact-match filter, ?name=value (case-insensitive)")


class SnapshotInfo(BaseModel):
    id: int
    content_hash: str = Field(description="SHA-256 of the cleaned data of this version")
    row_count: int
    created_at: datetime = Field(description="When this version was created, i.e. when the data last changed")
    is_sample: bool = Field(
        description="True: illustrative SAMPLE data, not fetched from the government source and not real"
    )


class SnapshotListItem(SnapshotInfo):
    is_latest: bool


class FilterHelp(BaseModel):
    exact_match: list[str] = Field(description="Columns usable as ?column=value; repeat the parameter to OR values")
    date_column: str | None = Field(description="Column that ?from= and ?to= (YYYY-MM-DD, inclusive) apply to")
    default_limit: int = DEFAULT_ROWS_LIMIT
    max_limit: int = MAX_ROWS_LIMIT


class DatasetSummary(Attributed):
    slug: str
    title: str
    description: str
    sector: str
    ministry: str
    refresh_cron: str = Field(description="How often the source is checked: 5-field cron, UTC")
    columns: list[Column]
    latest_snapshot: SnapshotInfo | None = Field(description="The current version; null before the first successful run")
    data_notice: str | None = Field(
        description="Non-null (a SAMPLE DATA warning) when the current version is sample data, not real data"
    )
    last_checked_at: datetime | None = Field(
        description="When the source was last fetched and cleaned successfully (the data may be unchanged since)"
    )


class DatasetDetail(DatasetSummary):
    filters: FilterHelp


class DatasetList(Attributed):
    count: int
    datasets: list[DatasetSummary] = Field(
        description="Freshest first: the dataset whose data changed most recently (latest_snapshot.created_at) "
        "comes first; datasets with no snapshot yet come last, ordered by slug"
    )


class RowsResponse(Attributed):
    dataset: str
    snapshot: SnapshotInfo | None = Field(description="The version these rows come from; null if there is none yet")
    data_notice: str | None = Field(
        description="Non-null (a SAMPLE DATA warning) when these rows are sample data, not real data"
    )
    count: int = Field(description="Rows in this page")
    limit: int
    next_cursor: str | None = Field(description="Pass as ?cursor= for the next page; null on the last page")
    rows: list[dict[str, Any]]


class SnapshotList(Attributed):
    dataset: str
    count: int
    next_cursor: str | None
    snapshots: list[SnapshotListItem]


class DatasetEndpoints(BaseModel):
    detail: str = Field(description="JSON: metadata, schema, filters and the latest snapshot")
    rows: str = Field(description="JSON: cleaned rows of the latest snapshot, filtered and cursor-paginated")
    snapshots: str = Field(description="JSON: version history")
    page: str = Field(description="HTML dataset page")
    csv: str = Field(description="CSV download of the latest snapshot")


class CatalogueEntry(BaseModel):
    slug: str
    title: str
    sector: str
    ministry: str
    resource_id_verified: bool = Field(description="False while the data.gov.in resource id is still TODO_VERIFY")
    endpoints: DatasetEndpoints


class ServiceLinks(BaseModel):
    docs: str = Field(description="Interactive API documentation")
    openapi: str = Field(description="The OpenAPI schema")
    health: str = Field(description="Liveness and per-dependency status")
    datasets: str = Field(description="The JSON catalogue with each dataset's schema and current version")


DataMode = Literal["SAMPLE", "UNVERIFIED"]


class ServiceIndex(Attributed):
    """``GET /``: what this service is, which datasets it publishes, and whether the data is real."""

    service: str
    version: str
    data_mode: DataMode = Field(
        description="SAMPLE while any published dataset's data.gov.in resource id is unverified (the data served is "
        "illustrative, not government data). UNVERIFIED when every id is verified in the registry: that alone does "
        "not prove real data is being served; read data_notice on each dataset response and /health"
    )
    data_notice: str = Field(description="Plain-language statement of what data_mode means")
    count: int = Field(description="Number of published datasets")
    datasets: list[CatalogueEntry] = Field(description="The published datasets, ordered by slug")
    links: ServiceLinks


# --- builders ---------------------------------------------------------------------

def licence_of(entry: DatasetEntry) -> Licence:
    return Licence(id=entry.licence, name=entry.licence_name)


def source_of(entry: DatasetEntry) -> Source:
    return Source(
        name=PLATFORM_NAME,
        publisher=entry.ministry,
        url=entry.source_url,
        resource_id=entry.resource_id,
        resource_id_verified=entry.resource_id_status == "VERIFIED",
    )


def provenance(entry: DatasetEntry) -> dict[str, Any]:
    return {"source": source_of(entry), "licence": licence_of(entry), "attribution": entry.attribution}


def platform_provenance() -> dict[str, Any]:
    """For responses about the catalogue as a whole (the dataset list): the platform-level statement."""
    return {
        "source": Source(name=PLATFORM_NAME, publisher="Ministries and departments of the Government of India",
                         url=PLATFORM_URL, resource_id=None, resource_id_verified=False),
        "licence": Licence(id="GODL-India", name=LICENCES["GODL-India"]),
        "attribution": (
            "Data: Government of India ministries and departments, via the OGD Platform India "
            f"(data.gov.in), under the {LICENCES['GODL-India']}. Cleaned and republished by BharatData, "
            "which is not a Government of India product and is not endorsed by it. Each dataset below "
            "carries its own source and attribution."
        ),
    }


def columns_of(entry: DatasetEntry) -> list[Column]:
    exact = set(filterable_columns(entry.expected_schema))
    return [Column(name=n, type=t, filterable=n in exact) for n, t in entry.expected_schema.items()]


def snapshot_info(snapshot: Snapshot) -> SnapshotInfo:
    return SnapshotInfo(
        id=snapshot.id, content_hash=snapshot.content_hash, row_count=snapshot.row_count,
        created_at=snapshot.created_at, is_sample=snapshot.is_sample,
    )


def notice_for(snapshot: Snapshot | None) -> str | None:
    """The SAMPLE DATA warning for a snapshot that is sample data; None for real data or no snapshot."""
    return SAMPLE_NOTICE if snapshot is not None and snapshot.is_sample else None


def summary_of(entry: DatasetEntry, latest: Snapshot | None, last_checked_at: datetime | None) -> dict[str, Any]:
    return {
        **provenance(entry),
        "slug": entry.slug, "title": entry.title, "description": entry.description,
        "sector": entry.sector, "ministry": entry.ministry, "refresh_cron": entry.refresh_cron,
        "columns": columns_of(entry),
        "latest_snapshot": snapshot_info(latest) if latest else None,
        "data_notice": notice_for(latest),
        "last_checked_at": last_checked_at,
    }


def filter_help(entry: DatasetEntry) -> FilterHelp:
    return FilterHelp(exact_match=filterable_columns(entry.expected_schema), date_column=time_column(entry.expected_schema))
