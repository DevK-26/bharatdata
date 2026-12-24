"""Server-rendered dataset pages and the CSV download. No JavaScript, no Next.js (that is Phase D).

    GET /datasets/{slug}        HTML: title, freshness, the first 50 rows, CSV link, source / licence /
                                attribution and the "Not a Government of India product" notice.
    GET /datasets/{slug}.csv    the whole latest snapshot as CSV, streamed (text/csv).

The CSV is a path suffix (``.csv``), not ``?format=csv``: it is a different resource with its own
content type, it can be linked and cached on its own, and slugs never contain a dot, so the two
routes cannot collide. The page links to it relatively, so it works behind any path prefix.

Unknown and out-of-scope slugs answer 404. These routes are not part of the JSON API: they are
excluded from the OpenAPI schema.
"""

from __future__ import annotations

import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse

from bharatdata.api import render
from bharatdata.api.deps import (
    SNAPSHOT_READ_ERRORS, clean_dir, find_published, get_db, get_registry, published_entry, snapshot_unavailable,
)
from bharatdata.ingest import runlog
from bharatdata.registry import DatasetEntry
from bharatdata.store import query, snapshots

router = APIRouter(include_in_schema=False)

# One tiny inline stylesheet and nothing else: no scripts, no images, no frames, no form posts.
_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
_HTML_HEADERS = {"Content-Security-Policy": _CSP, "X-Content-Type-Options": "nosniff"}


def _ascii_header(text: str) -> str:
    """HTTP header values must be latin-1 at most; fold the en dash etc. and drop anything else."""
    folded = text.replace("–", "-").replace("—", "-")
    folded = unicodedata.normalize("NFKD", folded).encode("ascii", "ignore").decode("ascii")
    return " ".join(folded.split())


@router.get("/datasets/{slug}.csv")
def dataset_csv(
    entry: Annotated[DatasetEntry, Depends(published_entry)],
    conn=Depends(get_db),
    root: Path = Depends(clean_dir),
) -> StreamingResponse:
    dataset_id = snapshots.dataset_id_for_slug(conn, entry.slug)
    latest = snapshots.get_latest_snapshot(conn, dataset_id) if dataset_id else None
    if latest is None:
        raise HTTPException(status_code=404, detail="this dataset has no snapshot yet, so there is nothing to download")
    try:  # iter_csv checks the file in THIS call, so a bad one is still a 503 and not a broken stream
        chunks = query.iter_csv(snapshots.resolve_parquet_path(root, latest.parquet_path), entry.expected_schema)
    except SNAPSHOT_READ_ERRORS as exc:
        raise snapshot_unavailable(entry.slug, exc) from exc
    label = "-SAMPLE" if latest.is_sample else ""  # a sample file must not be mistakable for real data once saved
    headers = {
        "Content-Disposition": f'attachment; filename="{entry.slug}{label}-{latest.id}.csv"',
        "X-Content-Type-Options": "nosniff",
        # Provenance travels with the file too (headers are ASCII-folded; the JSON API has the exact text).
        "X-Licence": entry.licence,
        "X-Source": _ascii_header(f"{entry.ministry}, via the OGD Platform India (data.gov.in)"),
        "X-Attribution": _ascii_header(entry.attribution),
        "X-Snapshot-Id": str(latest.id),
        "X-Snapshot-Hash": latest.content_hash,
        "X-Sample-Data": "true" if latest.is_sample else "false",
    }
    return StreamingResponse(chunks, media_type="text/csv; charset=utf-8", headers=headers)


@router.get("/datasets/{slug}", response_class=HTMLResponse)
def dataset_page(slug: str, registry=Depends(get_registry)) -> HTMLResponse:
    entry = find_published(registry, slug)
    if entry is None:  # decided from the registry alone: a 404 never needs the database
        return HTMLResponse(render.render_not_found(slug), status_code=404, headers=_HTML_HEADERS)

    with contextmanager(get_db)() as conn:
        dataset_id = snapshots.dataset_id_for_slug(conn, entry.slug)
        latest = snapshots.get_latest_snapshot(conn, dataset_id) if dataset_id else None
        checked = runlog.last_succeeded_at(conn, [entry.slug]).get(entry.slug)

    rows = []
    if latest is not None:
        try:
            path = snapshots.resolve_parquet_path(clean_dir(), latest.parquet_path)
            rows = query.query_rows(path, entry.expected_schema, query.RowFilter(), limit=render.PAGE_ROWS).rows
        except SNAPSHOT_READ_ERRORS as exc:
            raise snapshot_unavailable(entry.slug, exc) from exc
    return HTMLResponse(render.render_dataset_page(entry, latest, checked, rows), headers=_HTML_HEADERS)
