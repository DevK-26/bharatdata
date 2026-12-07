"""Read a snapshot's Parquet file: filtered rows with keyset (cursor) pagination, and CSV export.

DuckDB queries the file in place — there is no second database to load rows into. Three rules
keep this safe and predictable:

- **No user text ever becomes SQL.** Column names come only from the dataset's registry schema
  (checked against it first) and are double-quoted; every value — filter values, dates, limits,
  the file path — is a bound parameter.
- **A stable order.** Rows come back in the file's own order (``file_row_number``), which is the
  canonical row order the snapshot was written in. That number is unique within a file, so it is
  the cursor: "rows after position N" never skips or repeats a row, whatever the filters.
- **Filters are exact, never fuzzy.** A string filter matches whole values, ignoring case
  (``?state=maharashtra`` finds "Maharashtra", not "Maharastra"). Several values for one column are
  OR-ed, different columns are AND-ed. A date range applies to the dataset's date column; rows with
  no date are excluded once a range is given (you cannot say a missing date is "in" a range).

ONE failure contract for every reader of a snapshot file. A file that is missing, not Parquet
(garbage, empty, truncated), or without the declared columns is :class:`SnapshotUnavailable` - from
:func:`query_rows` (DuckDB) and from :func:`iter_csv` / :func:`open_snapshot` (pyarrow) alike, and
always raised in the call itself, before any HTTP status or header exists, so the API can still
answer 503. (``snapshots.verify_snapshot_file`` is the integrity check and maps the same failures to
``SnapshotError``.) The one thing no reader can turn into a status code is damage that first shows up
*while a CSV is already streaming*; see :func:`iter_csv`.
"""

from __future__ import annotations

import csv
import hashlib
import io
import itertools
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

MAX_FILTER_VALUES = 50  # per column: a filter list is a convenience, not a bulk-lookup channel
CSV_BATCH_ROWS = 5_000
_GLOB_CHARS = frozenset("*?[]")  # DuckDB treats these in a path as a glob pattern


class QueryError(ValueError):
    """The caller asked for something invalid (unknown filter, bad range, ...). The API maps it to 422."""


class SnapshotUnavailable(RuntimeError):
    """The snapshot's Parquet file is missing or unreadable: a server-side problem, not a bad request."""


# --- what a dataset can be filtered by -------------------------------------------

def time_column(schema: Mapping[str, str]) -> str | None:
    """The column the ``from`` / ``to`` range applies to: the first ``date`` or ``datetime`` column."""
    return next((name for name, declared in schema.items() if declared in ("date", "datetime")), None)


def filterable_columns(schema: Mapping[str, str]) -> list[str]:
    """Columns that accept an exact-match filter (``?column=value``): the ``string`` columns."""
    return [name for name, declared in schema.items() if declared == "string"]


@dataclass(frozen=True)
class RowFilter:
    equals: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    date_from: date | None = None
    date_to: date | None = None

    def fingerprint(self) -> str:
        """Short stable id of this filter, so a cursor can only be continued with the filter it was issued for."""
        canonical = json.dumps(
            {"equals": {k: sorted(v) for k, v in sorted(self.equals.items())},
             "from": self.date_from.isoformat() if self.date_from else None,
             "to": self.date_to.isoformat() if self.date_to else None},
            sort_keys=True, separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def build_filter(
    schema: Mapping[str, str],
    equals: Mapping[str, Sequence[str]],
    date_from: date | None = None,
    date_to: date | None = None,
) -> RowFilter:
    """Validate a requested filter against the dataset's schema. Raises :class:`QueryError`."""
    allowed = filterable_columns(schema)
    out: dict[str, tuple[str, ...]] = {}
    for column, values in equals.items():
        if column not in allowed:
            raise QueryError(
                f"unknown filter {column!r}; exact-match filters for this dataset: {', '.join(allowed) or 'none'}"
            )
        values = tuple(values)
        if not values or any(not v.strip() for v in values):
            raise QueryError(f"filter {column!r} needs a non-empty value")
        if len(values) > MAX_FILTER_VALUES:
            raise QueryError(f"filter {column!r} has {len(values)} values; at most {MAX_FILTER_VALUES} are accepted")
        out[column] = values
    if (date_from or date_to) and time_column(schema) is None:
        raise QueryError("this dataset has no date column, so 'from' / 'to' do not apply")
    if date_from and date_to and date_from > date_to:
        raise QueryError(f"'from' ({date_from}) is after 'to' ({date_to})")
    return RowFilter(out, date_from, date_to)


# --- values ------------------------------------------------------------------------

def to_contract_value(value: Any) -> Any:
    """A value read from Parquet, back in the cleaned contract's form (dates/date-times as ISO text)."""
    if isinstance(value, (date, datetime)):  # datetime is a date subclass
        return value.isoformat()
    return value


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _plain_path(path: Path) -> str:
    text = str(path)
    if _GLOB_CHARS & set(text):
        raise SnapshotUnavailable(f"snapshot path {text!r} contains glob characters; refusing to query it")
    if not path.is_file():
        raise SnapshotUnavailable(f"snapshot file {path.name} is missing")
    return text


def open_snapshot(path: Path, schema: Mapping[str, str]) -> pq.ParquetFile:
    """Open a snapshot's Parquet file and prove it is usable for ``schema``; the eager gate.

    Checks, in order: the path is plain and the file exists; it parses as Parquet (magic bytes,
    footer, metadata); it carries every column the registry declares for the dataset. Anything
    else raises :class:`SnapshotUnavailable`, never a raw pyarrow/OS error. The caller owns the
    returned file and must ``close()`` it.

    It exists for readers that STREAM: they must find out the file is unusable before the first
    byte of the response, because after that there is no status code left to send.
    """
    source = _plain_path(path)
    try:
        parquet_file = pq.ParquetFile(source)
    except (OSError, pa.ArrowException) as exc:
        raise SnapshotUnavailable(f"snapshot file {path.name} could not be read: {exc}") from exc
    missing = [name for name in schema if name not in parquet_file.schema_arrow.names]
    if missing:
        parquet_file.close()
        raise SnapshotUnavailable(f"snapshot file {path.name} lacks the declared column(s) {missing}")
    return parquet_file


# --- rows ----------------------------------------------------------------------------

@dataclass(frozen=True)
class RowPage:
    rows: list[dict[str, Any]]
    next_after: int | None  # position of the last row returned, when more rows follow; else None


def query_rows(
    path: Path,
    schema: Mapping[str, str],
    row_filter: RowFilter,
    *,
    limit: int,
    after: int = -1,
) -> RowPage:
    """Up to ``limit`` rows matching ``row_filter``, in file order, starting after position ``after``.

    ``next_after`` is the cursor position to continue from, or ``None`` when this page is the last.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    where, params = ["file_row_number > ?"], [after]
    for column, values in row_filter.equals.items():
        where.append(f"lower({_ident(column)}) IN ({', '.join(['lower(?)'] * len(values))})")
        params.extend(values)
    when = time_column(schema)
    if when is not None:
        is_datetime = schema[when] == "datetime"
        if row_filter.date_from is not None:
            where.append(f"{_ident(when)} >= ?")
            params.append(datetime.combine(row_filter.date_from, time.min) if is_datetime else row_filter.date_from)
        if row_filter.date_to is not None:  # inclusive of the whole day for date-times
            if is_datetime:
                where.append(f"{_ident(when)} < ?")
                params.append(datetime.combine(row_filter.date_to + timedelta(days=1), time.min))
            else:
                where.append(f"{_ident(when)} <= ?")
                params.append(row_filter.date_to)
    columns = list(schema)
    sql = (
        f"SELECT {', '.join(_ident(c) for c in columns)}, file_row_number "
        f"FROM read_parquet(?, file_row_number = true) "
        f"WHERE {' AND '.join(where)} ORDER BY file_row_number LIMIT ?"
    )
    source = _plain_path(path)
    con = duckdb.connect()
    try:
        fetched = con.execute(sql, [source, *params, limit + 1]).fetchall()
    except duckdb.Error as exc:
        raise SnapshotUnavailable(f"snapshot file {path.name} could not be read: {exc}") from exc
    finally:
        con.close()
    more = len(fetched) > limit
    page = fetched[:limit]
    rows = [{c: to_contract_value(v) for c, v in zip(columns, record[:-1])} for record in page]
    return RowPage(rows, page[-1][-1] if more else None)


# --- CSV -----------------------------------------------------------------------------

def csv_cell(value: Any) -> str:
    """One value as a CSV cell: missing = empty, booleans = true/false, dates ISO, text verbatim."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, float):
        return repr(value)
    return str(value)


def iter_csv(path: Path, schema: Mapping[str, str], *, batch_rows: int = CSV_BATCH_ROWS) -> Iterator[str]:
    """The whole snapshot as CSV text chunks (header first), in file order, in bounded memory.

    Everything that can be known before the first byte is checked HERE, in the call, and fails as
    :class:`SnapshotUnavailable`: a missing file, a file that is not valid Parquet (garbage, empty,
    truncated), a file without the declared columns (:func:`open_snapshot`), and a first batch that
    cannot be decoded. So the caller can still answer 503, exactly as for the JSON rows.

    Only the rest of the file is read lazily. Damage that first shows up there (say a later row
    group) raises :class:`SnapshotUnavailable` from the iterator, after the response has started.
    That can no longer become a status code, and it must never end like a finished download, so it
    aborts the stream (the client sees a broken transfer, not a silently short CSV).

    Cells are written exactly as stored — the CSV *is* the data, so nothing is prefixed or altered
    to defuse spreadsheet formulas (a documented trade-off; see BUILD-SPRINT.md, Phase 2).
    """
    columns = list(schema)
    parquet_file = open_snapshot(path, schema)
    batches = _read_batches(parquet_file, columns, batch_rows, path.name)
    try:
        first = next(batches, None)  # decode batch 1 now, not after the headers are out
    except BaseException:
        parquet_file.close()
        raise
    return _csv_chunks(columns, parquet_file, first, batches)


def _read_batches(
    parquet_file: pq.ParquetFile, columns: list[str], batch_rows: int, file_name: str
) -> Iterator[pa.RecordBatch]:
    """The file's record batches; any read failure is a :class:`SnapshotUnavailable`, never a raw Arrow error."""
    try:
        yield from parquet_file.iter_batches(batch_size=batch_rows, columns=columns)
    except (OSError, pa.ArrowException) as exc:
        raise SnapshotUnavailable(f"snapshot file {file_name} could not be read: {exc}") from exc


def _csv_chunks(
    columns: list[str], parquet_file: pq.ParquetFile, first: pa.RecordBatch | None, rest: Iterator[pa.RecordBatch]
) -> Iterator[str]:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")

    def flush() -> str:
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()
        return text

    try:
        writer.writerow(columns)
        yield flush()
        for batch in itertools.chain((first,) if first is not None else (), rest):
            data = {name: batch.column(name).to_pylist() for name in columns}
            for i in range(batch.num_rows):
                writer.writerow([csv_cell(data[name][i]) for name in columns])
            yield flush()
    finally:
        parquet_file.close()  # finished, failed or abandoned by a client that hung up: release the file
