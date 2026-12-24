"""Snapshots: a new version of a dataset exists only when its cleaned data actually changed.

``create_snapshot_if_changed`` is the one write path. In a single transaction it

1. locks the dataset's catalogue row (``SELECT ... FOR UPDATE``), so two workers cleaning the same
   dataset at once cannot both decide "changed" and insert twice;
2. compares the content hash with the dataset's LATEST snapshot (not "any earlier one": data may
   legitimately return to a previous state, A -> B -> A is three snapshots, see db/schema.sql);
3. if equal: writes nothing and returns the existing latest snapshot (``created=False``);
4. if different: inserts the ``snapshots`` row (uncommitted), writes the Parquet file, and only
   then commits. A committed row therefore always has a complete file behind it; a crash before
   the commit leaves no row (and at most an unreferenced file / ``*.tmp``).

Each snapshot has its own file, ``<clean root>/<slug>/<UTC timestamp>-<hash prefix>.parquet`` —
including a return to an earlier state, which is stored again rather than aliased: snapshots stay
independent of one another, so retiring an old one can never break a newer one. The path stored in
Postgres is relative to the clean-zone root (``BHARATDATA_CLEAN_DIR``, default ``data/clean``).

"Latest" means highest ``id``: identities are handed out inside the lock, so id order IS commit order.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg2.extensions
import pyarrow as pa

from bharatdata.clean.dispatch import validate_output
from bharatdata.registry import DatasetEntry
from bharatdata.store import parquet
from bharatdata.store.content import HASH_FORMAT, prepare

CLEAN_DIR_ENV = "BHARATDATA_CLEAN_DIR"
DEFAULT_CLEAN_DIR = Path("data/clean")
_STAMP = "%Y%m%dT%H%M%S.%fZ"
_COLUMNS = "id, dataset_id, content_hash, row_count, parquet_path, fetch_run_id, created_at, is_sample"


class SnapshotError(Exception):
    """A snapshot could not (or must not) be created. Nothing was committed."""


@dataclass(frozen=True)
class Snapshot:
    id: int
    dataset_id: int
    content_hash: str
    row_count: int
    parquet_path: str  # relative to the clean-zone root
    fetch_run_id: int | None
    created_at: datetime
    is_sample: bool = False  # illustrative sample data (bharatdata.seed), never fetched from the source

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> "Snapshot":
        return cls(*row)


@dataclass(frozen=True)
class SnapshotResult:
    created: bool  # False = the data is unchanged: no row, no file
    snapshot: Snapshot  # the new snapshot, or the existing latest one when unchanged
    content_hash: str

    @property
    def status(self) -> str:
        return "created" if self.created else "unchanged"


def clean_zone_dir(clean_dir: str | Path | None = None) -> Path:
    """The clean-zone root: the argument, else $BHARATDATA_CLEAN_DIR, else ./data/clean."""
    if clean_dir is not None:
        return Path(clean_dir)
    return Path(os.environ.get(CLEAN_DIR_ENV) or DEFAULT_CLEAN_DIR)


def resolve_parquet_path(clean_dir: str | Path | None, parquet_path: str) -> Path:
    """Absolute path of a snapshot file, refusing anything that would leave the clean zone."""
    root = clean_zone_dir(clean_dir).resolve()
    candidate = (root / parquet_path).resolve()
    if not candidate.is_relative_to(root):
        raise SnapshotError(f"snapshot path {parquet_path!r} escapes the clean zone")
    return candidate


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _latest(cur, dataset_id: int) -> Snapshot | None:
    cur.execute(
        f"SELECT {_COLUMNS} FROM snapshots WHERE dataset_id = %s ORDER BY id DESC LIMIT 1", (dataset_id,)
    )
    row = cur.fetchone()
    return Snapshot.from_row(row) if row else None


def create_snapshot_if_changed(
    conn,
    *,
    dataset_id: int,
    entry: DatasetEntry,
    records: Sequence[Mapping[str, Any]],
    fetch_run_id: int | None = None,
    clean_dir: str | Path | None = None,
    allow_empty: bool = False,
    is_sample: bool = False,
    now: Callable[[], datetime] = _utcnow,
) -> SnapshotResult:
    """Snapshot ``records`` for ``entry`` unless they equal the dataset's latest snapshot.

    ``records`` are cleaned records (the ``clean()`` contract) for ``entry.expected_schema``; they
    are validated against it first (``ContractError``). An EMPTY record list is refused unless
    ``allow_empty``: an upstream glitch that returns nothing must not replace good data with an
    empty "latest" version. The function owns the transaction — the connection must be idle (no
    uncommitted work), and it is committed (or rolled back on any failure) before returning.

    ``is_sample`` marks the new snapshot as illustrative sample data (only ``bharatdata.seed`` sets it). It
    is recorded on a NEW snapshot only: if the data equals the latest snapshot nothing is written, so an
    existing snapshot's label is never changed here.
    """
    if conn.info.transaction_status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
        raise SnapshotError("the connection has an open transaction; commit or roll back before snapshotting")
    schema = entry.expected_schema
    validate_output(records, schema)
    if not records and not allow_empty:
        raise SnapshotError(
            f"{entry.slug}: refusing to snapshot 0 records — an empty result would replace the "
            "latest good version (pass allow_empty=True if an empty dataset is genuinely expected)"
        )
    content = prepare(records, schema)

    written: Path | None = None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM datasets WHERE id = %s FOR UPDATE", (dataset_id,))
            if cur.fetchone() is None:
                raise SnapshotError(f"no dataset with id {dataset_id} in the catalogue")
            latest = _latest(cur, dataset_id)
            if latest is not None and latest.content_hash == content.content_hash:
                conn.rollback()  # read-only so far: release the lock
                return SnapshotResult(False, latest, content.content_hash)

            relative = f"{entry.slug}/{now().strftime(_STAMP)}-{content.content_hash[:12]}.parquet"
            target = resolve_parquet_path(clean_dir, relative)
            cur.execute(
                f"""
                INSERT INTO snapshots (dataset_id, content_hash, row_count, parquet_path, fetch_run_id, is_sample)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING {_COLUMNS}
                """,
                (dataset_id, content.content_hash, content.row_count, relative, fetch_run_id, is_sample),
            )
            snapshot = Snapshot.from_row(cur.fetchone())
            parquet.write_snapshot_file(
                target, content.records, schema,
                metadata={"slug": entry.slug, "content_hash": content.content_hash,
                          "hash_format": HASH_FORMAT, "row_count": content.row_count},
            )
            written = target
        conn.commit()
    except BaseException:
        conn.rollback()
        if written is not None:
            written.unlink(missing_ok=True)  # the row never committed: do not leave its file behind
        raise
    return SnapshotResult(True, snapshot, content.content_hash)


# --- reads ---------------------------------------------------------------------

def dataset_id_for_slug(conn, slug: str) -> int | None:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM datasets WHERE slug = %s", (slug,))
        row = cur.fetchone()
    return row[0] if row else None


def get_latest_snapshot(conn, dataset_id: int) -> Snapshot | None:
    with conn.cursor() as cur:
        return _latest(cur, dataset_id)


def latest_snapshots_by_slug(conn, slugs: Sequence[str]) -> dict[str, Snapshot]:
    """The latest snapshot of each given dataset that has one (one query for all of them)."""
    if not slugs:
        return {}
    qualified = ", ".join(f"s.{c.strip()}" for c in _COLUMNS.split(","))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT DISTINCT ON (s.dataset_id) d.slug, {qualified}
              FROM snapshots s JOIN datasets d ON d.id = s.dataset_id
             WHERE d.slug = ANY(%s)
             ORDER BY s.dataset_id, s.id DESC
            """,
            (list(slugs),),
        )
        return {row[0]: Snapshot.from_row(row[1:]) for row in cur.fetchall()}


def get_snapshot(conn, dataset_id: int, snapshot_id: int) -> Snapshot | None:
    """One snapshot, only if it belongs to ``dataset_id``."""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM snapshots WHERE dataset_id = %s AND id = %s", (dataset_id, snapshot_id)
        )
        row = cur.fetchone()
    return Snapshot.from_row(row) if row else None


def list_snapshots(conn, dataset_id: int, *, limit: int = 50, before_id: int | None = None) -> list[Snapshot]:
    """Newest first. ``before_id`` returns only snapshots older than that id (the page cursor)."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT {_COLUMNS} FROM snapshots
             WHERE dataset_id = %s AND (%s::bigint IS NULL OR id < %s)
             ORDER BY id DESC LIMIT %s
            """,
            (dataset_id, before_id, before_id, limit),
        )
        return [Snapshot.from_row(row) for row in cur.fetchall()]


def count_snapshots(conn, dataset_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM snapshots WHERE dataset_id = %s", (dataset_id,))
        return cur.fetchone()[0]


# --- integrity -----------------------------------------------------------------

def restore_snapshot_file(
    snapshot: Snapshot, entry: DatasetEntry, records: Sequence[Mapping[str, Any]], clean_dir: str | Path | None = None
) -> bool:
    """Write a snapshot's Parquet file again when it is gone from disk; True if a file was written.

    For hosts whose disk is ephemeral (the free web tier): the catalogue row survives a restart, the file does
    not. The records must hash to exactly ``snapshot.content_hash`` (``SnapshotError`` otherwise, nothing
    written), so what comes back is byte-for-byte the same DATA the row promises, never a lookalike. An existing
    file is left alone (files are immutable, and a corrupt one is for ``verify_snapshot_file`` to report).
    """
    target = resolve_parquet_path(clean_dir, snapshot.parquet_path)
    if target.exists():
        return False
    content = prepare(records, entry.expected_schema)
    if content.content_hash != snapshot.content_hash:
        raise SnapshotError(
            f"snapshot {snapshot.id}: the records hash to {content.content_hash}, not the {snapshot.content_hash} "
            "the catalogue recorded; refusing to write a different dataset under this snapshot's name"
        )
    parquet.write_snapshot_file(
        target, content.records, entry.expected_schema,
        metadata={"slug": entry.slug, "content_hash": content.content_hash,
                  "hash_format": HASH_FORMAT, "row_count": content.row_count},
    )
    return True


def verify_snapshot_file(snapshot: Snapshot, entry: DatasetEntry, clean_dir: str | Path | None = None) -> None:
    """Re-read a snapshot's Parquet file and check it still hashes to ``snapshot.content_hash``.

    Raises :class:`SnapshotError` if the file is missing, is not readable Parquet (garbage, empty,
    truncated, a declared column absent), has the wrong row count, or no longer matches its recorded
    hash (corruption / tampering) — never a raw pyarrow error. The content hash is recomputed from
    the FILE's rows, not trusted from its metadata.
    """
    path = resolve_parquet_path(clean_dir, snapshot.parquet_path)
    if not path.is_file():
        raise SnapshotError(f"snapshot {snapshot.id}: file {snapshot.parquet_path} is missing")
    try:
        records = parquet.read_records(path, entry.expected_schema)
    except (OSError, ValueError, pa.ArrowException) as exc:  # ArrowInvalid is a ValueError; read_records raises ValueError too
        raise SnapshotError(f"snapshot {snapshot.id}: file {snapshot.parquet_path} could not be read: {exc}") from exc
    if len(records) != snapshot.row_count:
        raise SnapshotError(f"snapshot {snapshot.id}: file has {len(records)} rows, the catalogue says {snapshot.row_count}")
    actual = prepare(records, entry.expected_schema).content_hash
    if actual != snapshot.content_hash:
        raise SnapshotError(f"snapshot {snapshot.id}: file content hashes to {actual}, expected {snapshot.content_hash}")
