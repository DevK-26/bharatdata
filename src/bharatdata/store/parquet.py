"""Typed Parquet files for snapshots (the "clean zone").

The schema comes from the dataset's registry ``expected_schema`` and is explicit, never inferred:

    string -> string      integer -> int64     float -> float64     boolean -> bool
    date   -> date32      datetime -> timestamp[us]  (naive: the cleaning contract attaches no zone)

Typed date columns are what lets DuckDB answer date-range filters natively. The contract's
representation (ISO text) is recovered exactly by :func:`read_records`, so a file round-trips the
cleaned records: ``read_records(write(records)) == records`` (in canonical row order).

Files are immutable: written to a temporary name in the same directory, fsynced, then renamed into
place; an existing file is never overwritten. A crash leaves at most a ``*.tmp`` file (garbage,
never referenced by a ``snapshots`` row), not a half-written snapshot. The file's key-value
metadata records the slug, content hash and hash format, so a file found on its own says what it is.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

ARROW_TYPES: dict[str, pa.DataType] = {
    "string": pa.string(),
    "integer": pa.int64(),
    "float": pa.float64(),
    "boolean": pa.bool_(),
    "date": pa.date32(),
    "datetime": pa.timestamp("us"),
}
META_PREFIX = "bharatdata."
COMPRESSION = "snappy"  # the universal default: every Parquet reader can open it


def arrow_schema(schema: Mapping[str, str], metadata: Mapping[str, str] | None = None) -> pa.Schema:
    """The Arrow schema for ``{column: declared type}``, columns in the given (registry) order."""
    unknown = sorted({t for t in schema.values() if t not in ARROW_TYPES})
    if unknown:
        raise ValueError(f"no Parquet type for declared type(s) {unknown}")
    out = pa.schema([pa.field(name, ARROW_TYPES[declared]) for name, declared in schema.items()])
    if metadata:
        out = out.with_metadata({f"{META_PREFIX}{k}": str(v) for k, v in metadata.items()})
    return out


def _to_arrow_value(value: Any, declared: str, column: str) -> Any:
    if value is None:
        return None
    if declared == "date":
        return date.fromisoformat(value)
    if declared == "datetime":
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            raise ValueError(f"column {column!r}: {value!r} carries a time zone; the contract is naive date-times")
        return parsed
    return value


def build_table(
    records: Sequence[Mapping[str, Any]], schema: Mapping[str, str], metadata: Mapping[str, str] | None = None
) -> pa.Table:
    """Cleaned records -> Arrow table in the declared types (raises on a value that does not fit)."""
    arrow = arrow_schema(schema, metadata)
    arrays = [
        pa.array([_to_arrow_value(r[name], declared, name) for r in records], type=arrow.field(name).type)
        for name, declared in schema.items()
    ]
    return pa.Table.from_arrays(arrays, schema=arrow)


def write_snapshot_file(
    path: Path,
    records: Sequence[Mapping[str, Any]],
    schema: Mapping[str, str],
    metadata: Mapping[str, str] | None = None,
) -> int:
    """Write ``records`` (already in canonical order) to ``path``; returns the file size in bytes.

    Atomic and exclusive: refuses to replace an existing file, and leaves no partial file behind on
    failure. The parent directory is created as needed.
    """
    path = Path(path)
    table = build_table(records, schema, metadata)  # may raise: nothing is on disk yet
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"{path} already exists; snapshot files are immutable and never overwritten")
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "xb") as handle:
            pq.write_table(table, handle, compression=COMPRESSION)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():  # lost a race with another writer: keep theirs, never replace it
            raise FileExistsError(f"{path} appeared while writing; refusing to overwrite it")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path.stat().st_size


def _from_arrow_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):  # datetime is a date subclass: isoformat() covers both
        return value.isoformat()
    return value


def read_records(path: Path, schema: Mapping[str, str]) -> list[dict[str, Any]]:
    """The exact inverse of the writer: rows in file order, dates/date-times back as ISO text."""
    table = pq.read_table(path)
    names = list(schema)
    missing = [n for n in names if n not in table.column_names]
    if missing:
        raise ValueError(f"{path}: missing column(s) {missing} for the declared schema")
    columns = {name: table.column(name).to_pylist() for name in names}
    return [
        {name: _from_arrow_value(columns[name][i]) for name in names}
        for i in range(table.num_rows)
    ]


def read_metadata(path: Path) -> dict[str, str]:
    """The file's ``bharatdata.*`` key-value metadata, with the prefix removed."""
    raw = pq.read_schema(path).metadata or {}
    return {
        key.decode().removeprefix(META_PREFIX): value.decode()
        for key, value in raw.items()
        if key.decode().startswith(META_PREFIX)
    }
