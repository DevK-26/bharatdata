"""What happens to a fetch after it reaches the raw zone: clean(), then snapshot.

``worker.run_logged_fetch`` calls these in order and owns the ``fetch_runs`` row, so a failure in
any stage is recorded there (and re-raised) rather than swallowed. The functions here are plain
and Celery-free so they can be tested directly.

Scope switch: only datasets with ``published: true`` in their registry file go past the raw zone
(Phase 2 scope decision). A published dataset MUST have a connector — a missing one is a loud
failure of the run, never a silent skip. An unpublished one is fetched into the raw zone exactly as
before, and the run result says so explicitly (``snapshot.status == "skipped"``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bharatdata.clean import CleanResult, clean_dataset, read_raw_files
from bharatdata.ingest.fetcher import FetchResult
from bharatdata.registry import DatasetEntry
from bharatdata.store.snapshots import SnapshotError, SnapshotResult, create_snapshot_if_changed

NOT_PUBLISHED_REASON = "dataset is not published (registry: published: false); raw zone only"


def clean_fetched(entry: DatasetEntry, result: FetchResult) -> CleanResult:
    """Clean the raw pages this fetch just wrote (read-only; the raw zone is never touched)."""
    records = read_raw_files(result.raw_paths)
    return clean_dataset(entry.slug, records, entry=entry)


def snapshot_cleaned(
    conn,
    entry: DatasetEntry,
    dataset_id: int,
    run_id: int,
    fetched: FetchResult,
    cleaned: CleanResult,
    clean_dir: str | Path | None = None,
) -> SnapshotResult:
    """Snapshot the cleaned records if (and only if) they differ from the latest snapshot.

    Refuses a PARTIAL fetch: a run stopped early by ``max_pages`` / ``max_records`` holds only part
    of the dataset, and publishing it as the latest version would silently shrink the data.
    """
    if not fetched.complete:
        raise SnapshotError(
            f"{entry.slug}: the fetch was incomplete ({fetched.stop_reason}); refusing to publish "
            "partial data as the latest snapshot (the raw pages are kept)"
        )
    return create_snapshot_if_changed(
        conn, dataset_id=dataset_id, entry=entry, records=cleaned.records,
        fetch_run_id=run_id, clean_dir=clean_dir,
    )


def clean_summary(cleaned: CleanResult) -> dict[str, Any]:
    """A small JSON-safe digest of the clean run (the full fix report is not persisted yet)."""
    report = cleaned.fixes
    return {
        "records_in": report.records_in,
        "records_out": report.records_out,
        "fix_counts": dict(sorted(report.counts.items())),
        "issue_counts": dict(sorted(report.issue_counts.items())),
        "dropped_fields": dict(sorted(report.dropped_fields.items())),
        "quality_score": cleaned.quality["score"],
    }


def snapshot_summary(result: SnapshotResult) -> dict[str, Any]:
    snapshot = result.snapshot
    return {
        "status": result.status,  # "created" or "unchanged"
        "id": snapshot.id,
        "content_hash": snapshot.content_hash,
        "row_count": snapshot.row_count,
        "parquet_path": snapshot.parquet_path,
    }


def skipped_snapshot() -> dict[str, Any]:
    return {"status": "skipped", "reason": NOT_PUBLISHED_REASON}
