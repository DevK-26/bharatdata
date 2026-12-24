"""Load clearly-labelled SAMPLE data into the database: one snapshot per published dataset, idempotent.

    python -m bharatdata.seed --init-schema     # first time on an empty database (Neon): schema + sample data
    python -m bharatdata.seed                   # any time after: nothing to do, or repairs what is missing

Why this exists: the free hosting path starts from an EMPTY Postgres and has no ingest worker, and no real
data exists yet (every registry ``resource_id`` is still TODO_VERIFY, so nothing has ever been fetched from
data.gov.in). Rather than serve nothing, the API serves a small, illustrative sample that says what it is
everywhere: ``snapshots.is_sample`` is set, every ``/v1`` response carries ``is_sample`` and a ``data_notice``,
the dataset page shows a banner, the CSV is named ``...-SAMPLE-...`` and carries ``X-Sample-Data: true``.

Rules this module keeps:

* **Sample only.** Everything it writes is flagged ``is_sample``. It has no way to write unflagged data, and a
  source file must itself declare ``"sample": true``. Real data enters through the ingest pipeline alone.
* **Never over real data.** A dataset whose latest snapshot is NOT sample data is left untouched (``skipped``).
* **Idempotent.** The snapshot engine only creates a version when the cleaned data differs from the latest one
  (a content hash), so running this twice creates nothing the second time, in the database or on disk.
* **Self-healing for an ephemeral disk.** The catalogue row lives in Postgres, the Parquet file on local disk. On
  a host whose disk is wiped on every restart the row survives and the file does not; a re-run writes the file
  back (after checking it hashes to exactly what the row recorded). ``seed_on_start`` does this at boot.

The sample files are ``<slug>.json`` in ``src/bharatdata/sample_data`` (override with ``--source-dir``): an object
with ``"sample": true``, a ``note`` and the cleaned ``records``, validated against the dataset's declared schema.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg2

from bharatdata import db
from bharatdata.clean.dispatch import ContractError, validate_output
from bharatdata.registry import DatasetEntry, RegistryError, load_registry
from bharatdata.store.snapshots import (
    clean_zone_dir, create_snapshot_if_changed, get_latest_snapshot, restore_snapshot_file,
)
from bharatdata.sync_registry import upsert_entry

log = logging.getLogger(__name__)

SAMPLE_DIR = Path(__file__).resolve().parent / "sample_data"
DEFAULT_SCHEMA = Path(__file__).resolve().parents[2] / "db" / "schema.sql"
SEED_ON_START_ENV = "BHARATDATA_SEED_ON_START"
SAMPLE_BANNER = "SAMPLE DATA: illustrative values for demonstration, NOT published by the Government of India."


class SeedError(Exception):
    """A seed source or the database setup is unusable. Nothing was half-written."""


@dataclass(frozen=True)
class SeedOutcome:
    slug: str
    status: str  # created | unchanged | restored | skipped
    detail: str
    snapshot_id: int | None = None

    def __str__(self) -> str:
        return f"{self.slug}: {self.status} ({self.detail})"


def load_sample_records(slug: str, source_dir: Path) -> list[dict[str, Any]]:
    """The records of ``<source_dir>/<slug>.json``; refuses a file that does not declare itself sample data."""
    path = source_dir / f"{slug}.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SeedError(f"no sample file for {slug!r}: {path} does not exist") from None
    except (OSError, ValueError) as exc:
        raise SeedError(f"{path} could not be read as JSON: {exc}") from exc
    if not isinstance(document, dict) or document.get("sample") is not True:
        raise SeedError(
            f'{path} does not declare "sample": true; this command only loads sample data '
            "(real data enters through the ingest pipeline)"
        )
    records = document.get("records")
    if not isinstance(records, list) or not records or not all(isinstance(r, dict) for r in records):
        raise SeedError(f'{path}: "records" must be a non-empty list of objects')
    return records


def init_schema(conn, schema_path: Path = DEFAULT_SCHEMA) -> bool:
    """Apply ``db/schema.sql`` if the catalogue tables are absent; True if applied, False if already there.

    The file is plain CREATEs (a later change is a migration, see db/migrations), so it is never re-run over
    an existing schema.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('datasets') IS NOT NULL")
        present = cur.fetchone()[0]
    conn.rollback()
    if present:
        return False
    try:
        script = schema_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SeedError(f"cannot read the schema file {schema_path}: {exc} (pass --schema)") from exc
    conn.autocommit = True  # the script carries its own BEGIN ... COMMIT
    try:
        with conn.cursor() as cur:
            cur.execute(script)
    finally:
        conn.autocommit = False
    return True


def seed_dataset(conn, entry: DatasetEntry, records: list[dict[str, Any]], clean_dir: Path | None = None) -> SeedOutcome:
    """Bring one dataset to "latest snapshot = this sample, file on disk". See the module docstring."""
    try:
        validate_output(records, entry.expected_schema)  # contract check first: a bad sample file changes nothing
    except ContractError as exc:
        raise SeedError(f"the sample records for {entry.slug!r} do not match its declared schema: {exc}") from exc
    with conn.cursor() as cur:
        dataset_id, _ = upsert_entry(cur, entry)
    conn.commit()
    latest = get_latest_snapshot(conn, dataset_id)
    conn.rollback()  # the snapshot engine wants an idle connection
    if latest is not None and not latest.is_sample:
        return SeedOutcome(entry.slug, "skipped",
                           f"it already has non-sample data (snapshot {latest.id}); sample data never replaces it",
                           latest.id)
    result = create_snapshot_if_changed(
        conn, dataset_id=dataset_id, entry=entry, records=records, clean_dir=clean_dir, is_sample=True
    )
    snapshot = result.snapshot
    if result.created:
        return SeedOutcome(entry.slug, "created", f"sample snapshot {snapshot.id}, {snapshot.row_count} rows", snapshot.id)
    if restore_snapshot_file(snapshot, entry, records, clean_dir):
        return SeedOutcome(entry.slug, "restored",
                           f"snapshot {snapshot.id} was in the database but its file was missing; written again",
                           snapshot.id)
    return SeedOutcome(entry.slug, "unchanged", f"sample snapshot {snapshot.id} is already loaded", snapshot.id)


def seed_all(
    conn, registry: dict[str, DatasetEntry], source_dir: Path = SAMPLE_DIR, clean_dir: Path | None = None
) -> list[SeedOutcome]:
    """Seed every PUBLISHED dataset (the others are out of scope and are not even added to the catalogue)."""
    outcomes = []
    for slug, entry in sorted(registry.items()):
        if not entry.published:
            continue
        try:
            records = load_sample_records(slug, source_dir)
        except SeedError as exc:
            outcomes.append(SeedOutcome(slug, "skipped", str(exc)))
            continue
        outcomes.append(seed_dataset(conn, entry, records, clean_dir))
    return outcomes


def seed_on_start(
    *, attempts: int = 3, delay: float = 3.0, sleep: Callable[[float], None] = time.sleep,
    source_dir: Path = SAMPLE_DIR,
) -> list[SeedOutcome] | None:
    """Boot-time self-repair: ``seed_all`` against ``$DATABASE_URL``, retried briefly, NEVER raising.

    A managed Postgres that suspends when idle can take a few seconds to answer the first connection, and the
    server must still come up if it never does (health then reports the database as unavailable, honestly).
    Returns the outcomes, or None if every attempt failed.
    """
    for attempt in range(1, attempts + 1):
        try:
            registry = load_registry()
            conn = db.connect()
            try:
                outcomes = seed_all(conn, registry, source_dir, clean_zone_dir())
            finally:
                conn.close()
        except (psycopg2.Error, db.DatabaseNotConfigured, RegistryError, SeedError, OSError) as exc:
            # Type and message only: never the connection string, never a traceback full of environment.
            log.warning("seed on start, attempt %d of %d failed: %s: %s", attempt, attempts, type(exc).__name__, exc)
            if isinstance(exc, db.DatabaseNotConfigured):
                return None  # retrying cannot help
            if attempt < attempts:
                sleep(delay)
            continue
        for outcome in outcomes:
            log.info("seed on start: %s", outcome)
        return outcomes
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bharatdata.seed",
        description="Load one SAMPLE snapshot per published dataset (idempotent). Never real data.",
    )
    parser.add_argument("--database-url", help="Postgres URL (default: $DATABASE_URL)")
    parser.add_argument("--source-dir", type=Path, default=SAMPLE_DIR, help=f"sample files <slug>.json (default: {SAMPLE_DIR})")
    parser.add_argument("--clean-dir", type=Path, help="where Parquet snapshots are written (default: $BHARATDATA_CLEAN_DIR or ./data/clean)")
    parser.add_argument("--registry", help="registry directory (default: $BHARATDATA_REGISTRY_DIR or ./registry)")
    parser.add_argument("--init-schema", action="store_true", help="load db/schema.sql first if the database has no tables yet")
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA, help="schema file for --init-schema")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        registry = load_registry(args.registry)
        conn = db.connect(args.database_url)
    except RegistryError as exc:
        print(f"registry is invalid, nothing seeded:\n{exc}", file=sys.stderr)
        return 2
    except db.DatabaseNotConfigured as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except psycopg2.OperationalError as exc:
        print(f"cannot connect to the database: {str(exc).strip().splitlines()[0] if str(exc).strip() else 'unknown error'}",
              file=sys.stderr)
        return 2
    try:
        if args.init_schema:
            print("schema: " + ("loaded" if init_schema(conn, args.schema) else "already present, left untouched"))
        outcomes = seed_all(conn, registry, args.source_dir, args.clean_dir)
    except (SeedError, psycopg2.Error) as exc:
        print(f"seed failed, nothing half-written: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    for outcome in outcomes:
        print(outcome)
    print(SAMPLE_BANNER)
    return 0


if __name__ == "__main__":
    sys.exit(main())
