"""Snapshot engine: real Postgres, real Parquet files, no mocks of either.

A snapshot exists only when the cleaned data changed: same data twice -> one; A -> B -> A -> three.
"""

from __future__ import annotations

import copy
import hashlib
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from conftest import make_entry
from bharatdata.clean.dispatch import ContractError
from bharatdata.ingest import runlog
from bharatdata.store import parquet, snapshots
from bharatdata.store.content import content_hash, prepare
from bharatdata.store.snapshots import SnapshotError, create_snapshot_if_changed
from bharatdata.sync_registry import upsert_entry

SCHEMA = {"name": "string", "price": "float", "qty": "integer", "day": "date", "seen": "datetime", "ok": "boolean"}
A = [
    {"name": "Wheat", "price": 2275.0, "qty": 3, "day": "2026-12-01", "seen": "2026-12-01T10:00:00", "ok": True},
    {"name": "Rice", "price": 3100.5, "qty": None, "day": None, "seen": None, "ok": False},
    {"name": "Maïze", "price": None, "qty": 7, "day": "2026-12-02", "seen": "2026-12-02T08:30:15", "ok": None},
]
B = [dict(A[0], price=2300.0), A[1], A[2]]  # one price moved


@pytest.fixture
def clean_dir(tmp_path) -> Path:
    return tmp_path / "clean"


@pytest.fixture
def entry():
    return make_entry(slug="snap-data", expected_schema=SCHEMA)


@pytest.fixture
def dataset_id(pg_conn, entry) -> int:
    with pg_conn.cursor() as cur:
        dataset_id, _ = upsert_entry(cur, entry)
    pg_conn.commit()
    return dataset_id


def snap(conn, entry, dataset_id, records, clean_dir, **kwargs):
    return create_snapshot_if_changed(
        conn, dataset_id=dataset_id, entry=entry, records=records, clean_dir=clean_dir, **kwargs
    )


def count(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM snapshots")
        n = cur.fetchone()[0]
    conn.rollback()
    return n


def parquet_files(clean_dir: Path) -> list[Path]:
    return sorted(clean_dir.rglob("*.parquet")) if clean_dir.exists() else []


# --- the contract: change => snapshot, no change => nothing ----------------------

def test_first_snapshot_writes_one_row_and_one_file(pg_conn, entry, dataset_id, clean_dir):
    run_id = runlog.start_run(pg_conn, dataset_id)

    result = snap(pg_conn, entry, dataset_id, A, clean_dir, fetch_run_id=run_id)

    assert result.created and result.status == "created"
    s = result.snapshot
    assert (s.dataset_id, s.row_count, s.fetch_run_id) == (dataset_id, 3, run_id)
    assert s.content_hash == result.content_hash == content_hash(A, SCHEMA)
    assert s.created_at.tzinfo is not None
    assert not Path(s.parquet_path).is_absolute() and s.parquet_path.startswith("snap-data/")
    assert s.parquet_path.endswith(f"-{s.content_hash[:12]}.parquet")
    (file,) = parquet_files(clean_dir)
    assert file == clean_dir / s.parquet_path
    assert count(pg_conn) == 1


def test_same_data_twice_creates_exactly_one_snapshot(pg_conn, entry, dataset_id, clean_dir):
    first = snap(pg_conn, entry, dataset_id, A, clean_dir)
    second = snap(pg_conn, entry, dataset_id, copy.deepcopy(A), clean_dir)

    assert first.created and not second.created and second.status == "unchanged"
    assert second.snapshot == first.snapshot  # the existing latest one is returned, not a new row
    assert count(pg_conn) == 1
    assert len(parquet_files(clean_dir)) == 1  # and no second file either
    assert not list(clean_dir.rglob("*.tmp"))


def test_the_same_rows_in_another_order_are_not_a_change(pg_conn, entry, dataset_id, clean_dir):
    snap(pg_conn, entry, dataset_id, A, clean_dir)
    again = snap(pg_conn, entry, dataset_id, list(reversed(A)), clean_dir)
    assert not again.created and count(pg_conn) == 1


def test_changed_data_makes_a_new_snapshot_and_it_becomes_the_latest(pg_conn, entry, dataset_id, clean_dir):
    first = snap(pg_conn, entry, dataset_id, A, clean_dir)
    second = snap(pg_conn, entry, dataset_id, B, clean_dir)

    assert second.created and second.snapshot.id > first.snapshot.id
    assert second.content_hash != first.content_hash
    assert snapshots.get_latest_snapshot(pg_conn, dataset_id) == second.snapshot
    pg_conn.rollback()
    assert len(parquet_files(clean_dir)) == 2


def test_a_to_b_to_a_is_three_snapshots(pg_conn, entry, dataset_id, clean_dir):
    one = snap(pg_conn, entry, dataset_id, A, clean_dir)
    two = snap(pg_conn, entry, dataset_id, B, clean_dir)
    three = snap(pg_conn, entry, dataset_id, A, clean_dir)  # back to the first state

    assert [r.created for r in (one, two, three)] == [True, True, True]
    assert count(pg_conn) == 3
    assert one.content_hash == three.content_hash != two.content_hash
    assert len({one.snapshot.id, two.snapshot.id, three.snapshot.id}) == 3
    assert len({one.snapshot.parquet_path, two.snapshot.parquet_path, three.snapshot.parquet_path}) == 3
    assert snapshots.get_latest_snapshot(pg_conn, dataset_id).id == three.snapshot.id
    pg_conn.rollback()
    files = parquet_files(clean_dir)
    assert len(files) == 3
    # same content => same bytes: the first and third files are identical, the middle one is not
    digests = [hashlib.sha256((clean_dir / r.snapshot.parquet_path).read_bytes()).hexdigest() for r in (one, two, three)]
    assert digests[0] == digests[2] != digests[1]


def test_unchanged_again_after_a_return_to_a_compares_with_the_latest_only(pg_conn, entry, dataset_id, clean_dir):
    snap(pg_conn, entry, dataset_id, A, clean_dir)
    snap(pg_conn, entry, dataset_id, B, clean_dir)
    third = snap(pg_conn, entry, dataset_id, B, clean_dir)  # B is the latest: unchanged, even though A exists
    assert not third.created and count(pg_conn) == 2


def test_two_datasets_never_share_a_snapshot(pg_conn, entry, dataset_id, clean_dir):
    other = make_entry(slug="other-data", expected_schema=SCHEMA)
    with pg_conn.cursor() as cur:
        other_id, _ = upsert_entry(cur, other)
    pg_conn.commit()

    a = snap(pg_conn, entry, dataset_id, A, clean_dir)
    b = snap(pg_conn, other, other_id, A, clean_dir)  # identical data, different dataset

    assert a.created and b.created and a.snapshot.dataset_id != b.snapshot.dataset_id
    assert a.snapshot.parquet_path.startswith("snap-data/") and b.snapshot.parquet_path.startswith("other-data/")


# --- the Parquet file ------------------------------------------------------------

def test_parquet_content_round_trips_and_equals_the_cleaned_records(pg_conn, entry, dataset_id, clean_dir):
    result = snap(pg_conn, entry, dataset_id, A, clean_dir)
    path = clean_dir / result.snapshot.parquet_path

    read_back = parquet.read_records(path, SCHEMA)

    assert read_back == prepare(A, SCHEMA).records                 # exactly the cleaned records, canonical order
    assert sorted(map(repr, read_back)) == sorted(map(repr, A))    # as a set: nothing added, nothing lost
    for row in read_back:                                          # and the Python types survived, not just ==
        assert type(row["price"]) in (float, type(None)) and type(row["qty"]) in (int, type(None))
        assert type(row["ok"]) in (bool, type(None))
    assert content_hash(read_back, SCHEMA) == result.snapshot.content_hash


def test_parquet_uses_the_declared_types_not_guessed_ones(pg_conn, entry, dataset_id, clean_dir):
    result = snap(pg_conn, entry, dataset_id, A, clean_dir)
    schema = pq.read_schema(clean_dir / result.snapshot.parquet_path)
    assert [f.name for f in schema] == list(SCHEMA)                # registry column order
    assert [str(f.type) for f in schema] == ["string", "double", "int64", "date32[day]", "timestamp[us]", "bool"]


def test_file_metadata_says_what_the_file_is(pg_conn, entry, dataset_id, clean_dir):
    result = snap(pg_conn, entry, dataset_id, A, clean_dir)
    meta = parquet.read_metadata(clean_dir / result.snapshot.parquet_path)
    assert meta == {"slug": "snap-data", "content_hash": result.content_hash,
                    "hash_format": "bharatdata-snapshot-v1", "row_count": "3"}


def test_dates_and_datetimes_are_real_typed_values_in_the_file(pg_conn, entry, dataset_id, clean_dir):
    result = snap(pg_conn, entry, dataset_id, A, clean_dir)
    table = pq.read_table(clean_dir / result.snapshot.parquet_path)
    days = [d for d in table.column("day").to_pylist() if d is not None]
    assert sorted(d.isoformat() for d in days) == ["2026-12-01", "2026-12-02"]
    stamps = [t for t in table.column("seen").to_pylist() if t is not None]
    assert sorted(t.isoformat() for t in stamps) == ["2026-12-01T10:00:00", "2026-12-02T08:30:15"]
    assert all(t.tzinfo is None for t in stamps)


def test_verify_accepts_a_good_file_and_catches_tampering(pg_conn, entry, dataset_id, clean_dir):
    s = snap(pg_conn, entry, dataset_id, A, clean_dir).snapshot
    snapshots.verify_snapshot_file(s, entry, clean_dir)  # fine

    path = clean_dir / s.parquet_path
    evil = [dict(A[0], price=1.0), A[1], A[2]]
    path.unlink()
    parquet.write_snapshot_file(path, prepare(evil, SCHEMA).records, SCHEMA)  # same size class, wrong content
    with pytest.raises(SnapshotError, match="hashes to"):
        snapshots.verify_snapshot_file(s, entry, clean_dir)

    path.unlink()
    parquet.write_snapshot_file(path, prepare(A[:2], SCHEMA).records, SCHEMA)  # a row went missing
    with pytest.raises(SnapshotError, match="2 rows, the catalogue says 3"):
        snapshots.verify_snapshot_file(s, entry, clean_dir)

    path.unlink()
    with pytest.raises(SnapshotError, match="is missing"):
        snapshots.verify_snapshot_file(s, entry, clean_dir)


# --- what must NOT be written ----------------------------------------------------

def test_empty_data_is_refused_and_leaves_no_trace(pg_conn, entry, dataset_id, clean_dir):
    good = snap(pg_conn, entry, dataset_id, A, clean_dir)
    with pytest.raises(SnapshotError, match="refusing to snapshot 0 records"):
        snap(pg_conn, entry, dataset_id, [], clean_dir)
    assert count(pg_conn) == 1 and len(parquet_files(clean_dir)) == 1
    assert snapshots.get_latest_snapshot(pg_conn, dataset_id) == good.snapshot  # the good version is still latest
    pg_conn.rollback()


def test_empty_data_can_be_allowed_explicitly(pg_conn, entry, dataset_id, clean_dir):
    result = snap(pg_conn, entry, dataset_id, [], clean_dir, allow_empty=True)
    assert result.created and result.snapshot.row_count == 0
    assert parquet.read_records(clean_dir / result.snapshot.parquet_path, SCHEMA) == []


@pytest.mark.parametrize(
    "bad_record",
    [
        {**A[0], "price": "2275"},          # text in a float column
        {**A[0], "qty": 3.5},               # float in an integer column
        {**A[0], "day": "01/12/2026"},      # not ISO
        {**A[0], "ok": 1},                  # int is not bool
        {k: v for k, v in A[0].items() if k != "ok"},   # a column missing
        {**A[0], "extra": 1},               # a column too many
    ],
)
def test_records_that_break_the_contract_are_rejected_before_anything_is_written(
    pg_conn, entry, dataset_id, clean_dir, bad_record
):
    with pytest.raises(ContractError):
        snap(pg_conn, entry, dataset_id, [bad_record], clean_dir)
    assert count(pg_conn) == 0 and not parquet_files(clean_dir)


def test_nan_never_reaches_a_snapshot(pg_conn, entry, dataset_id, clean_dir):
    with pytest.raises((ValueError, ContractError)):
        snap(pg_conn, entry, dataset_id, [dict(A[0], price=float("nan"))], clean_dir)
    assert count(pg_conn) == 0 and not parquet_files(clean_dir)


def test_a_failure_while_writing_the_file_rolls_back_the_row(pg_conn, entry, dataset_id, clean_dir, monkeypatch):
    def disk_full(path, *args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(parquet, "write_snapshot_file", disk_full)
    with pytest.raises(OSError, match="No space"):
        snap(pg_conn, entry, dataset_id, A, clean_dir)
    assert count(pg_conn) == 0 and not parquet_files(clean_dir)


def test_a_failed_commit_leaves_neither_row_nor_file(pg_conn, entry, dataset_id, clean_dir):
    class FailingCommit:
        """Delegates to a real connection, but the commit blows up (after the file was written)."""

        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def commit(self):
            raise psycopg2.OperationalError("server closed the connection unexpectedly")

    with pytest.raises(psycopg2.OperationalError):
        snap(FailingCommit(pg_conn), entry, dataset_id, A, clean_dir)
    assert count(pg_conn) == 0
    assert not parquet_files(clean_dir) and not list(clean_dir.rglob("*.tmp"))


def test_an_unknown_dataset_id_is_refused(pg_conn, entry, clean_dir):
    with pytest.raises(SnapshotError, match="no dataset with id 424242"):
        snap(pg_conn, entry, 424242, A, clean_dir)
    assert not parquet_files(clean_dir)


def test_a_connection_with_pending_work_is_refused(pg_conn, entry, dataset_id, clean_dir):
    with pg_conn.cursor() as cur:
        cur.execute("SELECT 1")  # opens a transaction the engine does not own
    with pytest.raises(SnapshotError, match="open transaction"):
        snap(pg_conn, entry, dataset_id, A, clean_dir)
    assert not parquet_files(clean_dir)
    pg_conn.rollback()


# --- concurrency: the dataset row lock -------------------------------------------

def _wait_for_a_blocked_session(admin, timeout=15.0):
    """True once some session in this database is waiting on a lock (so the snapshotter is really queued).

    A row-lock waiter shows up as a ``transactionid`` lock with a NULL database in pg_locks, so ask
    pg_stat_activity (wait_event_type = 'Lock') instead.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with admin.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            waiting = cur.fetchone()[0]
        admin.rollback()
        if waiting:
            return True
        time.sleep(0.02)
    return False


def test_concurrent_snapshotters_of_one_dataset_are_serialised_not_duplicated(
    pg_dsn, pg_conn, entry, dataset_id, clean_dir
):
    """Worker 1 holds the dataset lock and commits a snapshot of A. Worker 2, handed the same data A,
    must WAIT for that lock, then see A as the latest version and create nothing."""
    holder = psycopg2.connect(pg_dsn)
    worker = psycopg2.connect(pg_dsn)
    outcome: dict = {}
    try:
        with holder.cursor() as cur:
            cur.execute("SELECT id FROM datasets WHERE id = %s FOR UPDATE", (dataset_id,))  # worker 1 is "mid-snapshot"

        def run_worker_two():
            try:
                outcome["result"] = snap(worker, entry, dataset_id, A, clean_dir)
            except BaseException as exc:  # surfaced below, not lost in the thread
                outcome["error"] = exc

        thread = threading.Thread(target=run_worker_two)
        thread.start()
        assert _wait_for_a_blocked_session(pg_conn), "worker 2 never queued behind the dataset lock"
        assert "result" not in outcome and "error" not in outcome  # still blocked: nothing decided yet

        with holder.cursor() as cur:  # worker 1 finishes: its snapshot of A commits
            cur.execute(
                "INSERT INTO snapshots (dataset_id, content_hash, row_count, parquet_path) VALUES (%s, %s, 3, 'x/one.parquet')",
                (dataset_id, content_hash(A, SCHEMA)),
            )
        holder.commit()
        thread.join(timeout=20)
        assert not thread.is_alive()
    finally:
        holder.close()
        worker.close()

    assert "error" not in outcome, outcome.get("error")
    assert outcome["result"].created is False          # it saw worker 1's committed row after the wait
    assert count(pg_conn) == 1                         # exactly one snapshot of A, not two
    assert not parquet_files(clean_dir)                # worker 2 wrote nothing


# --- reads -----------------------------------------------------------------------

def test_listing_is_newest_first_and_pages_by_id(pg_conn, entry, dataset_id, clean_dir):
    made = [snap(pg_conn, entry, dataset_id, rows, clean_dir).snapshot for rows in (A, B, A)]
    ids = [s.id for s in reversed(made)]

    assert [s.id for s in snapshots.list_snapshots(pg_conn, dataset_id)] == ids
    assert [s.id for s in snapshots.list_snapshots(pg_conn, dataset_id, limit=2)] == ids[:2]
    assert [s.id for s in snapshots.list_snapshots(pg_conn, dataset_id, limit=2, before_id=ids[1])] == ids[2:]
    assert snapshots.list_snapshots(pg_conn, dataset_id, before_id=ids[-1]) == []
    assert snapshots.count_snapshots(pg_conn, dataset_id) == 3
    assert snapshots.list_snapshots(pg_conn, 999999) == []
    pg_conn.rollback()


def test_get_snapshot_is_scoped_to_its_dataset(pg_conn, entry, dataset_id, clean_dir):
    other = make_entry(slug="other-data", expected_schema=SCHEMA)
    with pg_conn.cursor() as cur:
        other_id, _ = upsert_entry(cur, other)
    pg_conn.commit()
    mine = snap(pg_conn, entry, dataset_id, A, clean_dir).snapshot
    assert snapshots.get_snapshot(pg_conn, dataset_id, mine.id) == mine
    assert snapshots.get_snapshot(pg_conn, other_id, mine.id) is None  # someone else's snapshot id is not visible
    assert snapshots.get_snapshot(pg_conn, dataset_id, mine.id + 100) is None
    pg_conn.rollback()


def test_latest_snapshots_by_slug_returns_only_the_latest_of_each(pg_conn, entry, dataset_id, clean_dir):
    other = make_entry(slug="other-data", expected_schema=SCHEMA)
    with pg_conn.cursor() as cur:
        upsert_entry(cur, other)
    pg_conn.commit()
    snap(pg_conn, entry, dataset_id, A, clean_dir)
    newest = snap(pg_conn, entry, dataset_id, B, clean_dir).snapshot

    latest = snapshots.latest_snapshots_by_slug(pg_conn, ["snap-data", "other-data", "no-such"])

    assert latest == {"snap-data": newest}  # other-data has no snapshot yet; unknown slugs are simply absent
    assert snapshots.latest_snapshots_by_slug(pg_conn, []) == {}
    pg_conn.rollback()


def test_dataset_id_for_slug(pg_conn, entry, dataset_id):
    assert snapshots.dataset_id_for_slug(pg_conn, "snap-data") == dataset_id
    assert snapshots.dataset_id_for_slug(pg_conn, "nope") is None
    pg_conn.rollback()


# --- paths and the file writer -----------------------------------------------------

def test_clean_zone_dir_prefers_the_argument_then_the_environment_then_the_default(monkeypatch, tmp_path):
    monkeypatch.delenv("BHARATDATA_CLEAN_DIR", raising=False)
    assert snapshots.clean_zone_dir() == Path("data/clean")
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path / "env"))
    assert snapshots.clean_zone_dir() == tmp_path / "env"
    assert snapshots.clean_zone_dir(tmp_path / "arg") == tmp_path / "arg"


@pytest.mark.parametrize("hostile", ["../outside.parquet", "a/../../outside.parquet", "/etc/passwd"])
def test_a_snapshot_path_cannot_escape_the_clean_zone(tmp_path, hostile):
    with pytest.raises(SnapshotError, match="escapes the clean zone"):
        snapshots.resolve_parquet_path(tmp_path / "clean", hostile)
    assert snapshots.resolve_parquet_path(tmp_path / "clean", "ds/ok.parquet") == (tmp_path / "clean" / "ds" / "ok.parquet").resolve()


def test_the_writer_never_overwrites_an_existing_file(tmp_path):
    path = tmp_path / "ds" / "one.parquet"
    parquet.write_snapshot_file(path, prepare(A, SCHEMA).records, SCHEMA)
    before = path.read_bytes()
    with pytest.raises(FileExistsError, match="immutable"):
        parquet.write_snapshot_file(path, prepare(B, SCHEMA).records, SCHEMA)
    assert path.read_bytes() == before and not list(tmp_path.rglob("*.tmp"))


def test_a_value_that_does_not_fit_the_declared_type_writes_nothing(tmp_path):
    path = tmp_path / "ds" / "bad.parquet"
    with pytest.raises((pa.ArrowInvalid, pa.ArrowTypeError, TypeError, ValueError)):
        parquet.write_snapshot_file(path, [dict(A[0], qty="three")], SCHEMA)
    assert not path.exists() and not list(tmp_path.rglob("*.tmp"))


def test_an_interrupted_write_leaves_no_partial_file(tmp_path, monkeypatch):
    def explode(table, where, **kwargs):
        where.write(b"PAR1 partial")  # something hit the disk, then the write died
        raise OSError("interrupted")

    monkeypatch.setattr(parquet.pq, "write_table", explode)
    path = tmp_path / "ds" / "x.parquet"
    with pytest.raises(OSError, match="interrupted"):
        parquet.write_snapshot_file(path, A, SCHEMA)
    assert not path.exists() and not list(tmp_path.rglob("*.tmp"))


def test_time_zone_aware_datetimes_are_refused(tmp_path):
    with pytest.raises(ValueError, match="carries a time zone"):
        parquet.write_snapshot_file(tmp_path / "z.parquet", [dict(A[0], seen="2026-12-01T10:00:00+05:30")], SCHEMA)
    assert not (tmp_path / "z.parquet").exists()


def test_a_declared_type_without_a_parquet_mapping_is_refused(tmp_path):
    with pytest.raises(ValueError, match="no Parquet type"):
        parquet.arrow_schema({"x": "decimal"})


def test_snapshot_file_names_embed_the_time_and_hash_prefix(pg_conn, entry, dataset_id, clean_dir):
    moment = datetime(2026, 12, 7, 10, 5, 3, 123456, tzinfo=timezone.utc)
    result = snap(pg_conn, entry, dataset_id, A, clean_dir, now=lambda: moment)
    assert result.snapshot.parquet_path == f"snap-data/20261207T100503.123456Z-{result.content_hash[:12]}.parquet"
