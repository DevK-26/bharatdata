"""Shared request dependencies: the database, the dataset registry, and "which dataset is this?".

Order matters in a route signature: declare ``entry = Depends(published_entry)`` BEFORE
``conn = Depends(get_db)``. FastAPI resolves them left to right, so an unknown or out-of-scope slug
answers 404 without a database connection ever being opened — a 404 must not depend on Postgres
being up.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import psycopg2
from fastapi import Depends, HTTPException

from bharatdata import db
from bharatdata.registry import DatasetEntry, RegistryError, load_registry, registry_dir
from bharatdata.store.query import SnapshotUnavailable
from bharatdata.store.snapshots import SnapshotError, clean_zone_dir

log = logging.getLogger(__name__)

# Everything that can go wrong between "the catalogue names a snapshot" and "its bytes are in hand":
# a missing / garbage / truncated / wrong-shape file (SnapshotUnavailable) or a stored path that would
# leave the clean zone (SnapshotError). EVERY route that reads a snapshot file catches exactly this
# and answers through snapshot_unavailable() - one tuple, one answer, so no route can drift.
SNAPSHOT_READ_ERRORS = (SnapshotUnavailable, SnapshotError)

_cache_lock = threading.Lock()
_cache: dict[Path, tuple[tuple, dict[str, DatasetEntry]]] = {}


def get_db() -> Iterator:
    """A request-scoped Postgres connection (override in tests via ``app.dependency_overrides``)."""
    try:
        conn = db.connect()
    except db.DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except psycopg2.OperationalError as exc:  # unreachable / refusing connections: say so, leak nothing
        log.error("database connection failed: %s", exc)
        raise HTTPException(status_code=503, detail="the database is temporarily unavailable") from exc
    try:
        yield conn
    finally:
        conn.close()


def _fingerprint(directory: Path) -> tuple:
    """(name, mtime, size) of every registry file: when any changes, the cache is stale."""
    stamp = []
    for path in sorted(directory.glob("*.y*ml")):
        info = path.stat()
        stamp.append((path.name, info.st_mtime_ns, info.st_size))
    return tuple(stamp)


def get_registry() -> dict[str, DatasetEntry]:
    """The validated registry, re-read only when a registry file changed on disk.

    A broken registry answers 503 with a generic message (the details go to the log): the public API
    must not describe its internals, and must not guess at a half-valid catalogue.
    """
    directory = registry_dir().resolve()
    try:
        stamp = _fingerprint(directory) if directory.is_dir() else ()
        with _cache_lock:
            cached = _cache.get(directory)
            if cached is not None and cached[0] == stamp and stamp:
                return cached[1]
        registry = load_registry(directory)
    except (RegistryError, OSError) as exc:
        log.error("dataset registry unavailable: %s", exc)
        raise HTTPException(status_code=503, detail="the dataset catalogue is temporarily unavailable") from exc
    with _cache_lock:
        _cache[directory] = (stamp, registry)
    return registry


def published_entries(registry: dict[str, DatasetEntry]) -> list[DatasetEntry]:
    """The datasets in scope (``published: true``), sorted by slug."""
    return [entry for _, entry in sorted(registry.items()) if entry.published]


def find_published(registry: dict[str, DatasetEntry], slug: str) -> DatasetEntry | None:
    """The entry for ``slug`` if it exists AND is published; unknown and out-of-scope look identical."""
    entry = registry.get(slug)
    return entry if entry is not None and entry.published else None


def published_entry(slug: str, registry: Annotated[dict[str, DatasetEntry], Depends(get_registry)]) -> DatasetEntry:
    entry = find_published(registry, slug)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"dataset {slug!r} not found")
    return entry


def clean_dir() -> Path:
    return clean_zone_dir()


def snapshot_unavailable(slug: str, exc: Exception) -> HTTPException:
    """The one public answer when a published dataset's snapshot file cannot be read: 503.

    The body is generic on purpose (no file names, no server paths, no library errors); the real
    cause goes to the log, because a 503 nobody can explain is the silent failure this project
    refuses to have. Usage: ``except SNAPSHOT_READ_ERRORS as exc: raise snapshot_unavailable(slug, exc) from exc``.
    """
    log.error("snapshot of dataset %s is unreadable (%s): %s", slug, type(exc).__name__, exc)
    return HTTPException(status_code=503, detail="this dataset's data is temporarily unavailable")
