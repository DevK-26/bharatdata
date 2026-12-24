"""The public JSON API, ``/v1``. Only datasets with ``published: true`` exist here; every other
slug (unknown, or one of the registry entries outside the Phase 2 scope) is a plain 404.

Catalogue order
---------------
``GET /v1/datasets`` lists FRESHEST FIRST (:func:`freshest_first`): the dataset whose data changed most
recently, i.e. the largest ``latest_snapshot.created_at``, comes first; datasets with no snapshot yet
come last, by slug. Deterministic for a given stored state, but it moves when a dataset's data changes,
so a client that wants a fixed order should sort by ``slug`` itself.

Rows
----
``GET /v1/datasets/{slug}/rows`` reads the dataset's LATEST snapshot (a Parquet file) through DuckDB.

* ``limit``   1-1000, default 100.
* ``cursor``  the ``next_cursor`` of the previous page. Walking cursors returns every row exactly
              once. A cursor stays on the snapshot it was issued for even if a newer one lands
              mid-walk, and is only valid with the same filters.
* ``from`` / ``to``  ``YYYY-MM-DD``, inclusive, on the dataset's date column (see the ``filters``
              field of ``GET /v1/datasets/{slug}``). Rows with no date are excluded once a range is given.
* ``<column>=value``  exact match (ignoring case) on any ``string`` column; repeat the parameter to
              accept several values (OR); different columns are AND-ed. Unknown parameters are an
              error (422), never silently ignored: a typo must not return the whole dataset.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from bharatdata.api import cursor as cursors
from bharatdata.api import models
from bharatdata.api.deps import (
    SNAPSHOT_READ_ERRORS, clean_dir, get_db, get_registry, published_entries, published_entry, snapshot_unavailable,
)
from bharatdata.ingest import runlog
from bharatdata.registry import DatasetEntry
from bharatdata.store import query, snapshots

router = APIRouter(prefix="/v1", tags=["datasets"])

_RESERVED = {"limit", "cursor", "from", "to"}
_NOT_FOUND = {404: {"description": "Unknown dataset, or a dataset that is not published through this API"}}


def freshest_first(entries: Sequence[DatasetEntry], latest: Mapping[str, snapshots.Snapshot]) -> list[DatasetEntry]:
    """The catalogue order: the dataset whose data changed most recently comes first.

    "Changed" is the creation time of its latest snapshot - the very ``latest_snapshot.created_at``
    every list item shows, so a client can see WHY the order is what it is. A snapshot exists only
    when the cleaned data changed, so a dataset that is checked often but never changes does not rise.
    Datasets with no snapshot yet follow, by slug. Snapshot ids settle exact timestamp ties (ids are
    unique), so the order is a total function of the stored state: the same state always lists the same way.
    """
    with_data = [e for e in entries if e.slug in latest]
    with_data.sort(key=lambda e: (latest[e.slug].created_at, latest[e.slug].id), reverse=True)
    without = sorted((e for e in entries if e.slug not in latest), key=lambda e: e.slug)
    return [*with_data, *without]


@router.get("/datasets", response_model=models.DatasetList, summary="List the published datasets, freshest first")
def list_datasets(
    registry=Depends(get_registry),
    conn=Depends(get_db),
) -> models.DatasetList:
    """Every dataset served by this API, with its schema and current version.

    Ordered freshest first: the dataset whose data changed most recently (its
    ``latest_snapshot.created_at``) is listed first; datasets with no snapshot yet come last, by slug.
    """
    entries = published_entries(registry)  # slug order: the stable base
    slugs = [e.slug for e in entries]
    latest = snapshots.latest_snapshots_by_slug(conn, slugs)
    checked = runlog.last_succeeded_at(conn, slugs)
    items = [
        models.DatasetSummary(**models.summary_of(e, latest.get(e.slug), checked.get(e.slug)))
        for e in freshest_first(entries, latest)
    ]
    return models.DatasetList(**models.platform_provenance(), count=len(items), datasets=items)


@router.get(
    "/datasets/{slug}", response_model=models.DatasetDetail, responses=_NOT_FOUND,
    summary="One dataset: metadata, schema, filters and its latest snapshot",
)
def get_dataset(entry: Annotated[DatasetEntry, Depends(published_entry)], conn=Depends(get_db)) -> models.DatasetDetail:
    latest = snapshots.latest_snapshots_by_slug(conn, [entry.slug]).get(entry.slug)
    checked = runlog.last_succeeded_at(conn, [entry.slug]).get(entry.slug)
    return models.DatasetDetail(**models.summary_of(entry, latest, checked), filters=models.filter_help(entry))


def _request_filter(request: Request, entry: DatasetEntry, date_from: date | None, date_to: date | None) -> query.RowFilter:
    """Every query parameter that is not a reserved one must be an exact-match filter on a string column."""
    equals = {
        name: request.query_params.getlist(name)
        for name in dict.fromkeys(request.query_params.keys())
        if name not in _RESERVED
    }
    try:
        return query.build_filter(entry.expected_schema, equals, date_from, date_to)
    except query.QueryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get(
    "/datasets/{slug}/rows", response_model=models.RowsResponse, responses=_NOT_FOUND,
    summary="Cleaned rows of the latest snapshot, filtered and cursor-paginated",
)
def get_rows(
    request: Request,
    entry: Annotated[DatasetEntry, Depends(published_entry)],
    conn=Depends(get_db),
    root: Path = Depends(clean_dir),
    limit: Annotated[int, Query(ge=1, le=models.MAX_ROWS_LIMIT, description="Rows per page")] = models.DEFAULT_ROWS_LIMIT,
    cursor: Annotated[str | None, Query(description="next_cursor from the previous page")] = None,
    date_from: Annotated[date | None, Query(alias="from", description="First day, YYYY-MM-DD (inclusive)")] = None,
    date_to: Annotated[date | None, Query(alias="to", description="Last day, YYYY-MM-DD (inclusive)")] = None,
) -> models.RowsResponse:
    row_filter = _request_filter(request, entry, date_from, date_to)
    fingerprint = row_filter.fingerprint()

    dataset_id = snapshots.dataset_id_for_slug(conn, entry.slug)
    snapshot, after = None, -1
    if cursor is not None:
        try:
            snapshot_id, after = cursors.decode_rows(cursor, fingerprint)
        except cursors.CursorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        snapshot = snapshots.get_snapshot(conn, dataset_id, snapshot_id) if dataset_id else None
        if snapshot is None:  # also covers a cursor issued for another dataset
            raise HTTPException(status_code=400, detail="invalid cursor: no such snapshot of this dataset")
    elif dataset_id is not None:
        snapshot = snapshots.get_latest_snapshot(conn, dataset_id)

    common = models.provenance(entry)
    if snapshot is None:  # nothing has been fetched and cleaned yet: an honest, empty answer
        return models.RowsResponse(**common, dataset=entry.slug, snapshot=None, data_notice=None, count=0,
                                   limit=limit, next_cursor=None, rows=[])
    try:
        path = snapshots.resolve_parquet_path(root, snapshot.parquet_path)
        page = query.query_rows(path, entry.expected_schema, row_filter, limit=limit, after=after)
    except SNAPSHOT_READ_ERRORS as exc:
        raise snapshot_unavailable(entry.slug, exc) from exc
    next_cursor = cursors.encode_rows(snapshot.id, page.next_after, fingerprint) if page.next_after is not None else None
    return models.RowsResponse(
        **common, dataset=entry.slug, snapshot=models.snapshot_info(snapshot), data_notice=models.notice_for(snapshot),
        count=len(page.rows), limit=limit, next_cursor=next_cursor, rows=page.rows,
    )


@router.get(
    "/datasets/{slug}/snapshots", response_model=models.SnapshotList, responses=_NOT_FOUND,
    summary="Version history: every snapshot of the dataset, newest first",
)
def get_snapshots(
    entry: Annotated[DatasetEntry, Depends(published_entry)],
    conn=Depends(get_db),
    limit: Annotated[int, Query(ge=1, le=models.MAX_SNAPSHOTS_LIMIT)] = models.DEFAULT_SNAPSHOTS_LIMIT,
    cursor: Annotated[str | None, Query(description="next_cursor from the previous page")] = None,
) -> models.SnapshotList:
    before_id = None
    if cursor is not None:
        try:
            before_id = cursors.decode_snapshots(cursor)
        except cursors.CursorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    dataset_id = snapshots.dataset_id_for_slug(conn, entry.slug)
    found = snapshots.list_snapshots(conn, dataset_id, limit=limit + 1, before_id=before_id) if dataset_id else []
    page, more = found[:limit], len(found) > limit
    # Newest first: the latest snapshot is the first row of the first page, and can never be on a later one.
    latest_id = found[0].id if before_id is None and found else None
    items = [models.SnapshotListItem(**models.snapshot_info(s).model_dump(), is_latest=s.id == latest_id) for s in page]
    return models.SnapshotList(
        **models.provenance(entry), dataset=entry.slug, count=len(items),
        next_cursor=cursors.encode_snapshots(page[-1].id) if more else None, snapshots=items,
    )
