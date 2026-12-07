"""Every reader of a snapshot's Parquet file (store/query.py + snapshots.verify_snapshot_file).

Real Parquet files written by the real writer, then damaged on disk; nothing is mocked.

The contract under test: a file that is missing, garbage, empty, truncated or without the declared
columns fails the SAME way in every reader, and always in the call itself - before any HTTP status or
header exists, which is the only moment the API can still answer 503. The one thing nobody can turn
into a status code is damage that first shows up while a CSV is already streaming; that must abort
the stream, never end it looking complete.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from conftest import make_entry
from bharatdata.store import parquet, query
from bharatdata.store.content import prepare
from bharatdata.store.snapshots import Snapshot, SnapshotError, verify_snapshot_file

SCHEMA = {"name": "string", "price": "float", "qty": "integer", "day": "date", "seen": "datetime", "ok": "boolean"}
ROWS = [
    {"name": f"Item {i:03d}", "price": float(i) + 0.5, "qty": i, "day": "2026-12-01",
     "seen": "2026-12-01T10:00:00", "ok": i % 2 == 0}
    for i in range(40)
]
CANONICAL = prepare(ROWS, SCHEMA).records  # the order the file holds them in
ENTRY = make_entry(slug="probe", expected_schema=SCHEMA)


def write_good(path: Path, **write_options) -> Path:
    """A valid snapshot file of ROWS; ``row_group_size=10`` makes it four row groups."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(parquet.build_table(CANONICAL, SCHEMA), path, **write_options)
    return path


def snapshot_row(name: str) -> Snapshot:
    return Snapshot(id=1, dataset_id=1, content_hash=prepare(ROWS, SCHEMA).content_hash, row_count=len(ROWS),
                    parquet_path=name, fetch_run_id=None, created_at=datetime(2026, 12, 7, tzinfo=timezone.utc))


def smash_row_group(path: Path, index: int, width: int = 48) -> None:
    """Overwrite the first bytes of one row group's first column chunk (its page header); the footer stays intact."""
    column = pq.ParquetFile(path).metadata.row_group(index).column(0)
    start = column.dictionary_page_offset if column.has_dictionary_page and column.dictionary_page_offset else column.data_page_offset
    raw = bytearray(path.read_bytes())
    raw[start:start + width] = b"\xff" * width
    path.write_bytes(bytes(raw))


# --- the kinds of damage a snapshot file can suffer --------------------------------------------

def _garbage(path: Path):
    path.write_bytes(b"this is not parquet")


def _empty(path: Path):
    path.write_bytes(b"")


def _truncated(path: Path):
    good = write_good(path.with_name("source.parquet")).read_bytes()
    path.write_bytes(good[: len(good) // 2])


def _footer_cut(path: Path):
    good = write_good(path.with_name("source.parquet")).read_bytes()
    path.write_bytes(good[:-8])  # the footer length + closing magic are gone


def _magic_only(path: Path):
    path.write_bytes(b"PAR1PAR1")


def _wrong_columns(path: Path):
    pq.write_table(pa.table({"unrelated": [1, 2, 3]}), path)  # perfectly valid Parquet, but not this dataset's


def _missing(path: Path):
    pass  # nothing is written


def _a_directory(path: Path):
    path.mkdir()


DAMAGE = {
    "garbage": _garbage, "empty": _empty, "truncated": _truncated, "footer-cut": _footer_cut,
    "magic-only": _magic_only, "wrong-columns": _wrong_columns, "missing": _missing, "a-directory": _a_directory,
}


@pytest.fixture(params=sorted(DAMAGE))
def damaged(request, tmp_path) -> Path:
    path = tmp_path / "snap.parquet"
    DAMAGE[request.param](path)
    return path


# --- one contract for every reader ---------------------------------------------------------------

def test_open_snapshot_rejects_every_kind_of_damage(damaged):
    with pytest.raises(query.SnapshotUnavailable):
        query.open_snapshot(damaged, SCHEMA)


def test_query_rows_rejects_every_kind_of_damage(damaged):
    with pytest.raises(query.SnapshotUnavailable):
        query.query_rows(damaged, SCHEMA, query.RowFilter(), limit=5)


def test_iter_csv_rejects_every_kind_of_damage_in_the_call_not_while_streaming(damaged):
    """The regression: iter_csv used to open the file lazily, so a bad file failed AFTER the CSV header
    chunk (and, over HTTP, after the 200 status) and could not become a 503."""
    with pytest.raises(query.SnapshotUnavailable):
        query.iter_csv(damaged, SCHEMA)  # raised by the call itself; the returned iterator is never consumed


def test_the_integrity_check_maps_the_same_damage_to_snapshot_error_never_a_raw_arrow_error(damaged, tmp_path):
    with pytest.raises(SnapshotError):
        verify_snapshot_file(snapshot_row(damaged.name), ENTRY, tmp_path)


def test_a_valid_file_passes_all_four_readers(tmp_path):
    path = write_good(tmp_path / "snap.parquet")
    query.open_snapshot(path, SCHEMA).close()
    assert query.query_rows(path, SCHEMA, query.RowFilter(), limit=100).rows == CANONICAL
    assert "".join(query.iter_csv(path, SCHEMA)).count("\n") == len(ROWS) + 1
    verify_snapshot_file(snapshot_row("snap.parquet"), ENTRY, tmp_path)


def test_a_path_with_glob_characters_is_refused_by_every_query_reader(tmp_path):
    path = write_good(tmp_path / "snap[1]" / "x.parquet")  # a perfectly good file, at a path DuckDB would glob
    with pytest.raises(query.SnapshotUnavailable, match="glob"):
        query.open_snapshot(path, SCHEMA)
    with pytest.raises(query.SnapshotUnavailable, match="glob"):
        query.query_rows(path, SCHEMA, query.RowFilter(), limit=5)
    with pytest.raises(query.SnapshotUnavailable, match="glob"):
        query.iter_csv(path, SCHEMA)


def test_the_error_names_the_file_so_a_log_line_is_actionable(tmp_path):
    """The exception text is for the LOG: it carries the library's own message (DuckDB's even quotes the
    full path), which is what an operator needs. Nothing here promises it is safe to show a client; that
    guarantee is the API's fixed generic 503 body, asserted against these same real messages in
    test_api_v1.py::test_every_read_path_answers_503_for_every_kind_of_damaged_snapshot."""
    path = tmp_path / "snap.parquet"
    path.write_bytes(b"junk")
    for call in (lambda: query.iter_csv(path, SCHEMA), lambda: query.query_rows(path, SCHEMA, query.RowFilter(), limit=1)):
        with pytest.raises(query.SnapshotUnavailable, match="snap.parquet"):
            call()


# --- damage that appears only while streaming -----------------------------------------------------

def test_damage_in_the_first_row_group_fails_in_the_call(tmp_path):
    path = write_good(tmp_path / "multi.parquet", row_group_size=10)
    smash_row_group(path, 0)
    with pytest.raises(query.SnapshotUnavailable):
        query.iter_csv(path, SCHEMA, batch_rows=10)  # batch 1 is decoded before the call returns


def test_damage_in_a_later_row_group_aborts_the_stream_it_never_ends_looking_complete(tmp_path):
    path = write_good(tmp_path / "multi.parquet", row_group_size=10)
    assert pq.ParquetFile(path).metadata.num_row_groups == 4
    smash_row_group(path, 3)

    stream = query.iter_csv(path, SCHEMA, batch_rows=10)  # footer and batch 1 are fine: nothing to see yet
    delivered = []
    with pytest.raises(query.SnapshotUnavailable):  # not pyarrow.ArrowInvalid / OSError, and not a quiet StopIteration
        for chunk in stream:
            delivered.append(chunk)

    text = "".join(delivered)
    assert text.splitlines()[0] == ",".join(SCHEMA)
    assert len(list(csv.reader(io.StringIO(text)))) == 1 + 30  # header + the three good row groups, nothing from the bad one
    assert "Item 030" not in text and "Item 039" not in text


@pytest.fixture
def watch_files(monkeypatch):
    """Call it to start recording every ParquetFile that store/query.py opens from then on.

    The recorded objects are kept alive on purpose: CPython closes a file the moment its last reference
    goes, so without this a missing close() would be invisible. What the test then sees is only what
    the code under test does on its own.
    """

    def start() -> list[pq.ParquetFile]:
        seen: list[pq.ParquetFile] = []

        class Recording(pq.ParquetFile):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                seen.append(self)

        monkeypatch.setattr(query.pq, "ParquetFile", Recording)
        return seen

    return start


def test_iter_csv_closes_its_file_itself_when_the_stream_is_read_to_the_end(tmp_path, watch_files):
    path = write_good(tmp_path / "multi.parquet", row_group_size=10)
    seen = watch_files()
    list(query.iter_csv(path, SCHEMA, batch_rows=10))
    assert len(seen) == 1 and seen[0].closed


def test_iter_csv_closes_its_file_itself_when_the_client_hangs_up_mid_download(tmp_path, watch_files):
    path = write_good(tmp_path / "multi.parquet", row_group_size=10)
    seen = watch_files()
    stream = query.iter_csv(path, SCHEMA, batch_rows=10)
    next(stream)
    assert len(seen) == 1 and not seen[0].closed  # still held while the download is under way
    stream.close()  # what happens to the generator when the client disconnects
    assert seen[0].closed


def test_iter_csv_closes_its_file_itself_when_the_first_batch_cannot_be_decoded(tmp_path, watch_files):
    path = write_good(tmp_path / "multi.parquet", row_group_size=10)
    smash_row_group(path, 0)
    seen = watch_files()
    with pytest.raises(query.SnapshotUnavailable):
        query.iter_csv(path, SCHEMA, batch_rows=10)
    assert len(seen) == 1 and seen[0].closed


def test_open_snapshot_closes_a_file_it_rejects_for_lacking_the_declared_columns(tmp_path, watch_files):
    path = tmp_path / "snap.parquet"
    _wrong_columns(path)
    seen = watch_files()
    with pytest.raises(query.SnapshotUnavailable, match="lacks the declared column"):
        query.open_snapshot(path, SCHEMA)
    assert len(seen) == 1 and seen[0].closed


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="counts open file descriptors via /proc (Linux)")
def test_the_file_is_released_after_a_full_read_a_client_hanging_up_and_a_failed_open(tmp_path):
    """The operating-system view of the same promise: no descriptor is left open. (The tests above pin that
    iter_csv closes the file ITSELF; this one pins the outcome, whoever does the closing.)"""
    path = write_good(tmp_path / "multi.parquet", row_group_size=10)

    def open_handles() -> int:
        count = 0
        for fd in os.listdir("/proc/self/fd"):
            try:
                count += os.readlink(f"/proc/self/fd/{fd}") == str(path)
            except OSError:
                pass
        return count

    assert open_handles() == 0
    stream = query.iter_csv(path, SCHEMA, batch_rows=10)
    next(stream)
    assert open_handles() == 1  # held while streaming...
    stream.close()  # ...released when the client hangs up mid-download
    assert open_handles() == 0
    list(query.iter_csv(path, SCHEMA, batch_rows=10))  # ...and after reading to the end
    assert open_handles() == 0
    smash_row_group(path, 0)
    with pytest.raises(query.SnapshotUnavailable):
        query.iter_csv(path, SCHEMA, batch_rows=10)  # ...and when the first batch cannot be decoded
    assert open_handles() == 0


# --- the CSV itself --------------------------------------------------------------------------------

def parse(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline="")))


def test_csv_is_a_header_then_every_row_in_file_order_with_hand_written_cells(tmp_path):
    schema = {"name": "string", "price": "float", "qty": "integer", "day": "date", "seen": "datetime", "ok": "boolean"}
    rows = [
        {"name": "Wheat", "price": 2275.0, "qty": 3, "day": "2026-12-01", "seen": "2026-12-01T10:00:00", "ok": True},
        {"name": "Rice", "price": 3100.5, "qty": None, "day": None, "seen": None, "ok": False},
        {"name": None, "price": None, "qty": 7, "day": "2026-12-02", "seen": "2026-12-02T08:30:15", "ok": None},
    ]
    path = tmp_path / "snap.parquet"
    parquet.write_snapshot_file(path, prepare(rows, schema).records, schema)

    cells = parse("".join(query.iter_csv(path, schema)))

    assert cells[0] == ["name", "price", "qty", "day", "seen", "ok"]
    assert sorted(cells[1:]) == sorted([  # written out by hand, not derived from the code under test
        ["Wheat", "2275.0", "3", "2026-12-01", "2026-12-01T10:00:00", "true"],
        ["Rice", "3100.5", "", "", "", "false"],
        ["", "", "7", "2026-12-02", "2026-12-02T08:30:15", ""],
    ])


def test_csv_quotes_text_that_contains_commas_quotes_newlines_and_keeps_unicode(tmp_path):
    schema = {"station": "string", "n": "integer"}
    rows = [
        {"station": 'Anand Vihar, "Delhi"\nBlock B', "n": 1},
        {"station": "Maïze मंडी", "n": 2},
    ]
    path = tmp_path / "snap.parquet"
    parquet.write_snapshot_file(path, prepare(rows, schema).records, schema)

    text = "".join(query.iter_csv(path, schema))

    assert sorted(parse(text)[1:]) == sorted([['Anand Vihar, "Delhi"\nBlock B', "1"], ["Maïze मंडी", "2"]])
    assert text.encode("utf-8").decode("utf-8") == text


def test_csv_cells_are_written_exactly_as_stored_nothing_is_altered_to_defuse_formulas(tmp_path):
    """The documented trade-off (BUILD-SPRINT.md, Phase 2): the CSV *is* the data. Changing this means
    changing that documentation too, on purpose."""
    schema = {"station": "string"}
    rows = [{"station": "=1+1"}, {"station": "@SUM(A1)"}, {"station": "+cmd"}]
    path = tmp_path / "snap.parquet"
    parquet.write_snapshot_file(path, prepare(rows, schema).records, schema)
    assert sorted(parse("".join(query.iter_csv(path, schema)))[1:]) == [["+cmd"], ["=1+1"], ["@SUM(A1)"]]


def test_csv_is_produced_in_bounded_batches_and_loses_nothing(tmp_path):
    path = write_good(tmp_path / "snap.parquet")
    chunks = list(query.iter_csv(path, SCHEMA, batch_rows=7))
    assert len(chunks) == 1 + 6  # the header, then ceil(40 / 7) batches
    assert [len(parse(chunk)) for chunk in chunks[1:]] == [7, 7, 7, 7, 7, 5]
    assert len(parse("".join(chunks))) == 1 + len(ROWS)


def test_csv_of_a_snapshot_with_no_rows_is_just_the_header(tmp_path):
    path = tmp_path / "snap.parquet"
    parquet.write_snapshot_file(path, [], SCHEMA)
    assert "".join(query.iter_csv(path, SCHEMA)) == ",".join(SCHEMA) + "\n"
