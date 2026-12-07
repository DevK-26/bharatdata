"""Celery app for the ingest worker and the Beat scheduler.

Scheduled run, end to end::

    beat fires fetch-<slug> (cron from registry/<slug>.yaml)
      -> fetch_dataset_task(slug)
      -> fetch_runs row 'running'            (committed before any HTTP)
      -> fetcher writes the immutable raw zone
      -> published datasets only:  clean()  ->  snapshot (a new version only if the data changed)
      -> row updated: 'succeeded' with raw_paths + record counts, once the WHOLE chain worked,
         or 'failed' with the error text, after which the exception is re-raised
         so Celery also marks the task FAILURE (never swallowed).

The error text of a failure after the fetch is prefixed with the stage ("cleaning failed: ...",
"snapshot failed: ..."); a fetch-stage failure keeps its original text. The raw pages of a run that
failed later stay on disk and in ``raw_paths``, so the run can be re-cleaned from raw.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from celery import Celery

from bharatdata import db
from bharatdata.ingest import pipeline, runlog
from bharatdata.ingest.fetcher import FetchError, fetch_dataset
from bharatdata.ingest.schedule import FETCH_TASK_NAME, build_beat_schedule
from bharatdata.registry import DatasetEntry, load_registry
from bharatdata.sync_registry import upsert_entry

celery_app = Celery(
    "bharatdata",
    broker=os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
)
celery_app.conf.task_ignore_result = True  # outcomes live in Postgres fetch_runs, not the result backend
# Registry crons are UTC.
celery_app.conf.timezone = "UTC"
celery_app.conf.enable_utc = True


def install_beat_schedule(app: Celery, registry: dict[str, DatasetEntry] | None = None) -> dict[str, Any]:
    """Generate the schedule from the registry and set it on ``app``.

    Loads (and fully validates) the registry itself unless one is passed, so a
    broken YAML stops the worker/beat at start-up instead of silently dropping
    a dataset from the schedule.
    """
    schedule = build_beat_schedule(registry if registry is not None else load_registry())
    app.conf.beat_schedule = schedule
    return schedule


install_beat_schedule(celery_app)


def run_logged_fetch(
    conn, entry: DatasetEntry, *, clean_dir: str | Path | None = None, **fetch_kwargs: Any
) -> dict[str, Any]:
    """Run the whole chain for ``entry`` inside one ``fetch_runs`` row; failures are recorded, then re-raised.

    fetch -> raw zone -> (published datasets) clean() -> snapshot. The row only becomes
    ``succeeded`` after every stage worked; a failure in ANY stage makes it ``failed`` with the
    error text. ``clean_dir`` overrides the clean-zone root (default ``$BHARATDATA_CLEAN_DIR``).
    The result carries ``clean`` (a digest of the fix report, ``None`` if not cleaned) and
    ``snapshot`` (``created`` / ``unchanged`` / ``skipped``).
    """
    with conn.cursor() as cur:
        dataset_id, _ = upsert_entry(cur, entry)  # the YAML is the source of truth; keeps the FK row current
    conn.commit()
    run_id = runlog.start_run(conn, dataset_id)
    stage = "fetch"
    fetched_pages: tuple = ()
    try:
        result = fetch_dataset(entry, **fetch_kwargs)
        fetched_pages = result.pages
        clean_info = None
        snapshot_info = pipeline.skipped_snapshot()
        if entry.published:
            stage = "cleaning"
            cleaned = pipeline.clean_fetched(entry, result)
            clean_info = pipeline.clean_summary(cleaned)
            stage = "snapshot"
            snapshot_info = pipeline.snapshot_summary(
                pipeline.snapshot_cleaned(conn, entry, dataset_id, run_id, result, cleaned, clean_dir)
            )
    except BaseException as exc:
        conn.rollback()  # a half-finished snapshot transaction must not poison the run-log update
        pages = exc.pages if isinstance(exc, FetchError) else fetched_pages
        message = f"{type(exc).__name__}: {exc}"
        if stage != "fetch":
            message = f"{stage} failed: {message}"
        try:
            runlog.finish_failed(
                conn, run_id, message,
                raw_paths=[p.raw_path for p in pages],
                records_fetched=sum(p.record_count for p in pages),
            )
        except Exception:  # never let a logging problem mask the real failure
            conn.rollback()
        raise
    runlog.finish_succeeded(
        conn, run_id, raw_paths=result.raw_paths, records_fetched=result.records_fetched
    )
    return {**result.to_dict(), "fetch_run_id": run_id, "clean": clean_info, "snapshot": snapshot_info}


@celery_app.task(name=FETCH_TASK_NAME, shared=False)  # shared=False: do not leak into other Celery apps
def fetch_dataset_task(slug: str) -> dict[str, Any]:
    """Fetch one registry dataset into the raw zone and log the run; see the module docstring.

    Loads the whole registry first, so a broken registry file fails the task
    loudly instead of fetching from a half-valid catalogue.
    """
    registry = load_registry()
    if slug not in registry:
        raise KeyError(f"unknown dataset slug {slug!r}; known: {sorted(registry)}")
    conn = db.connect()
    try:
        return run_logged_fetch(conn, registry[slug])
    finally:
        conn.close()
