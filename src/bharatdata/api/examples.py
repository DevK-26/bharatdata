"""OpenAPI examples for the published datasets, generated rather than written by hand.

Every example is built from the dataset's own sample file (``bharatdata/sample_data/<slug>.json``, the rows
``python -m bharatdata.seed`` loads) and from the real response models, so it is shaped exactly like the live
response and cannot drift from it: ``tests/test_catalogue_root.py`` runs the real API over the same sample data and
requires the examples to equal its answers. Every example is labelled SAMPLE and says which fields are placeholders:
``snapshot.id`` (also inside ``next_cursor``) and the timestamps are fixed illustrative values (a real response has
the real ones); the ``content_hash``, the counts, the cursor position and the rows are what the API returns for the
bundled sample.

The examples live in the OpenAPI schema (``/openapi.json`` and ``/docs``) only; no route behaves differently.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from bharatdata.api import cursor as cursors
from bharatdata.api import index, models
from bharatdata.registry import DatasetEntry
from bharatdata.seed import SAMPLE_DIR, SeedError, load_sample_records
from bharatdata.store import content, query
from bharatdata.store.snapshots import Snapshot

log = logging.getLogger(__name__)

EXAMPLE_LIMIT = 2  # rows shown per example: the response to ``?limit=2``
PLACEHOLDER_ID = 1
PLACEHOLDER_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)

_NOTE = (
    "SAMPLE data, not data published by the Government of India. snapshot.id (also inside next_cursor) and the "
    "timestamps are placeholders; content_hash, counts and rows are what the API returns for the bundled sample file."
)


def _snapshot(entry: DatasetEntry, records: Sequence[dict[str, Any]]) -> Snapshot:
    return Snapshot(
        id=PLACEHOLDER_ID, dataset_id=PLACEHOLDER_ID, content_hash=content.content_hash(records, entry.expected_schema),
        row_count=len(records), parquet_path="", fetch_run_id=None, created_at=PLACEHOLDER_TIME, is_sample=True,
    )


def rows_example(entry: DatasetEntry, records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The ``GET /v1/datasets/{slug}/rows?limit=2`` answer over the sample snapshot."""
    ordered = content.prepare(records, entry.expected_schema).records  # the order the API returns them in
    page = ordered[:EXAMPLE_LIMIT]
    snapshot = _snapshot(entry, records)
    next_cursor = None
    if len(ordered) > len(page):
        fingerprint = query.build_filter(entry.expected_schema, {}, None, None).fingerprint()
        next_cursor = cursors.encode_rows(snapshot.id, len(page) - 1, fingerprint)
    return models.RowsResponse(
        **models.provenance(entry), dataset=entry.slug, snapshot=models.snapshot_info(snapshot),
        data_notice=models.notice_for(snapshot), count=len(page), limit=EXAMPLE_LIMIT, next_cursor=next_cursor,
        rows=list(page),
    ).model_dump(mode="json")


def detail_example(entry: DatasetEntry, records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The ``GET /v1/datasets/{slug}`` answer over the sample snapshot."""
    summary = models.summary_of(entry, _snapshot(entry, records), PLACEHOLDER_TIME)
    return models.DatasetDetail(**summary, filters=models.filter_help(entry)).model_dump(mode="json")


def _named(entry: DatasetEntry, what: str, value: dict[str, Any]) -> dict[str, Any]:
    return {"summary": f"SAMPLE: {entry.title}, {what}", "description": _NOTE, "value": value}


def scope_paragraph(entries: Sequence[DatasetEntry]) -> str:
    """The "Scope" paragraph of the API description, from the registry (slugs live in ``registry/`` only)."""
    listed = ", ".join(f"`{e.slug}` ({e.title})" for e in entries)
    return f"\n\n**Scope: exactly {len(entries)} published datasets:** {listed}."


def add_examples(schema: dict[str, Any], entries: Sequence[DatasetEntry]) -> None:
    """Add the scope paragraph and the examples for ``entries`` (the published datasets) to an OpenAPI ``schema``, in place.

    A dataset whose sample file cannot be loaded simply gets no example (logged): documentation must never be
    the reason the schema cannot be served.
    """
    paths = schema["paths"]
    schema["info"]["description"] += scope_paragraph(entries)
    rows: dict[str, Any] = {}
    detail: dict[str, Any] = {}
    slugs: dict[str, Any] = {}
    for entry in entries:
        slugs[entry.slug] = {"summary": f"{entry.title} (serves SAMPLE data until real ingestion is verified)",
                             "value": entry.slug}
        try:
            records = load_sample_records(entry.slug, SAMPLE_DIR)
        except SeedError as exc:
            log.warning("no OpenAPI example for %s: %s", entry.slug, exc)
            continue
        rows[entry.slug] = _named(entry, f"first {EXAMPLE_LIMIT} rows (?limit={EXAMPLE_LIMIT})", rows_example(entry, records))
        detail[entry.slug] = _named(entry, "metadata and schema", detail_example(entry, records))

    for path, operations in paths.items():
        for parameter in operations.get("get", {}).get("parameters", []):
            if parameter["name"] == "slug" and slugs:
                parameter["examples"] = slugs

    def media(path: str) -> dict[str, Any]:
        return paths[path]["get"]["responses"]["200"]["content"]["application/json"]

    if rows:
        media("/v1/datasets/{slug}/rows")["examples"] = rows
    if detail:
        media("/v1/datasets/{slug}")["examples"] = detail
    media("/")["example"] = index.service_index(entries).model_dump(mode="json")
