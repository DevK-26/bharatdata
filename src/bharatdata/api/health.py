"""``GET /health``: liveness PLUS an honest per-dependency report, without ever hanging or leaking.

The endpoint answers 200 whenever the process can answer at all. A dependency that is down makes the overall
``status`` ``"degraded"``, not the response a 5xx: on a platform that restarts a service whose health check
fails (Render, Docker orchestrators), a missing database must not turn into a restart loop. Read the BODY.

    {
      "status": "ok" | "degraded",
      "service": "bharatdata-api", "version": "...",
      "dependencies": {
        "database": "ok" | "unavailable" | "not_configured" | "schema_missing",
        "redis":    "ok" | "unavailable" | "not_configured"
      },
      "rate_limit": {"backend": "redis" | "memory" | "disabled", "per_minute": 120 | null},
      "data": {...}          # only when the database is ok, see :func:`_data_report`
    }

``status`` is ``ok`` only when the database is ``ok``, Redis is ``ok`` or deliberately ``not_configured`` (it is
optional: without it the rate limit is counted in memory), and no published dataset has a snapshot whose file is
missing from disk. Probes run in daemon threads with a hard deadline (``PROBE_TIMEOUT``), so a black-holed host
or a stuck DNS lookup costs one deadline, in parallel, and never a hung health check. Statuses are fixed words:
connection strings, hosts and driver error text go to the log, never into the response.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import psycopg2
import redis

from bharatdata import __version__, db
from bharatdata.api import ratelimit
from bharatdata.api.deps import clean_dir, get_registry, published_entries
from bharatdata.store import snapshots
from bharatdata.store.snapshots import SnapshotError, resolve_parquet_path

log = logging.getLogger(__name__)

PROBE_TIMEOUT = 3.0  # seconds, hard deadline per probe; the probes run in parallel
DATABASE_CONNECT_TIMEOUT = 3  # seconds the driver itself waits (the deadline above also covers a stuck DNS lookup)


def _probe_database() -> tuple[str, dict[str, Any] | None]:
    """(status, data report). Never raises."""
    url = db.configured_url()
    if not url:
        return "not_configured", None
    try:
        conn = db.connect(url, timeout=DATABASE_CONNECT_TIMEOUT)
    except psycopg2.Error as exc:
        log.warning("health: database connection failed (%s)", type(exc).__name__)
        return "unavailable", None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.execute("SELECT to_regclass('datasets') IS NOT NULL AND to_regclass('snapshots') IS NOT NULL")
            if not cur.fetchone()[0]:
                return "schema_missing", None
        return "ok", _data_report(conn)
    except psycopg2.Error as exc:
        log.warning("health: database query failed (%s)", type(exc).__name__)
        return "unavailable", None
    finally:
        conn.close()


def _data_report(conn) -> dict[str, Any]:
    """What the published datasets actually have: snapshots, whether their files are on disk, sample or real."""
    try:
        slugs = [e.slug for e in published_entries(get_registry())]
    except Exception:  # HTTPException 503 from get_registry: the dataset routes answer it; health says so too
        return {"registry": "unavailable"}
    latest = snapshots.latest_snapshots_by_slug(conn, slugs)
    missing = 0
    for snap in latest.values():
        try:
            if not resolve_parquet_path(clean_dir(), snap.parquet_path).is_file():
                missing += 1
        except SnapshotError:
            missing += 1
    return {
        "registry": "ok",
        "datasets_published": len(slugs),
        "datasets_with_snapshot": len(latest),
        "snapshot_files_missing": missing,
        "sample_data": any(s.is_sample for s in latest.values()),
    }


def _probe_redis() -> str:
    url = ratelimit.redis_url()
    if not url:
        return "not_configured"
    try:
        client = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
        try:
            client.ping()
        finally:
            client.close()
    except Exception as exc:  # redis-py raises its own hierarchy, plus ValueError for a malformed URL
        log.warning("health: redis probe failed (%s)", type(exc).__name__)
        return "unavailable"
    return "ok"


def _run_parallel(probes: dict[str, tuple[Callable[[], Any], Any]], timeout: float) -> dict[str, Any]:
    """Run every probe in its own daemon thread; each result is the probe's, or its fallback if it raised or
    was still running after ``timeout`` seconds (the thread is abandoned: a daemon cannot block shutdown)."""
    boxes: dict[str, list[Any]] = {name: [] for name in probes}

    def runner(name: str, probe: Callable[[], Any]) -> None:
        try:
            boxes[name].append(probe())
        except Exception:  # a probe must never take the health check down with it
            log.exception("health: the %s probe crashed", name)

    threads = {name: threading.Thread(target=runner, args=(name, probe), daemon=True) for name, (probe, _) in probes.items()}
    for thread in threads.values():
        thread.start()
    deadline = time.monotonic() + timeout
    for name, thread in threads.items():
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            log.warning("health: the %s probe did not answer within %.1fs", name, timeout)
    return {name: boxes[name][0] if boxes[name] else probes[name][1] for name in probes}


def health_report(timeout: float = PROBE_TIMEOUT) -> dict[str, Any]:
    found = _run_parallel(
        {"database": (_probe_database, ("unavailable", None)), "redis": (_probe_redis, "unavailable")}, timeout
    )
    database, data = found["database"]
    redis_status = found["redis"]
    healthy = (
        database == "ok"
        and redis_status in ("ok", "not_configured")
        and (data is None or (data["registry"] == "ok" and data["snapshot_files_missing"] == 0))
    )
    report: dict[str, Any] = {
        "status": "ok" if healthy else "degraded",
        "service": "bharatdata-api",
        "version": __version__,
        "dependencies": {"database": database, "redis": redis_status},
        "rate_limit": ratelimit.describe(redis_status),
    }
    if data is not None:
        report["data"] = data
    return report
