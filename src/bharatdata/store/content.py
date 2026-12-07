"""Deterministic content hash of cleaned data, and the canonical row order it implies.

A snapshot is a content hash (BLUEPRINT §5): a new one exists only when the cleaned data actually
changed. That only works if the hash is a pure function of the *data* — not of the order the
source happened to return rows in, the key order of a Python dict, or how a float was printed.

THE CHOICE (documented because it is the contract every snapshot is judged by)
-------------------------------------------------------------------------------
1. **Canonical row** = the record as one JSON object with
   - keys sorted alphabetically (so reordering columns in a registry YAML is not a data change),
   - no insignificant whitespace (``separators=(",", ":")``),
   - pure-ASCII output (``ensure_ascii=True``: non-ASCII text becomes ``\\uXXXX`` escapes, so the
     bytes never depend on an encoding),
   - values exactly as the cleaned contract delivers them: ``str``, ``int``, ``float``, ``bool``,
     ``null``. Dates / date-times are already ISO text. ``1500`` and ``1500.0`` are different
     (the declared column type decides which one a column holds, and that is validated first).
   - floats use Python's shortest round-trip ``repr`` (deterministic on every platform), with one
     deliberate normalisation: ``-0.0`` is written as ``0.0`` (they are the same number).
     ``NaN`` / ``Infinity`` are refused (:class:`ValueError`) — they are not valid JSON and the
     cleaning layer never produces them, so one reaching this point is a bug that must be loud.
   - text is NOT Unicode-normalised: "é" as one code point and as "e" + combining accent are
     different strings and stay different.
2. **Row order**: rows are sorted by their canonical-row string (plain code-point order). The same
   *multiset* of rows therefore always gives the same hash, whatever order they arrived in, and a
   duplicated row counts (two copies hash differently from one). The Parquet file is written in
   this same order, so the file is itself a deterministic function of the content.
3. **Hash input** = a one-line header ``{"columns": {name: type, ...}, "format": "bharatdata-snapshot-v1"}``
   (columns sorted, so a changed column set or type IS a change), then every canonical row, each
   followed by ``\\n``; digest = SHA-256, 64 lowercase hex characters (what ``snapshots.content_hash``
   stores). The ``format`` tag is versioned: changing any rule above must bump it, accepting one
   deliberate "everything changed" snapshot per dataset rather than silent drift.

What is deliberately NOT hashed: the fix report, the quality score, fetch time, run id, the raw
files' hashes. Re-fetching the same data tomorrow, or re-cleaning it with a connector change that
produces identical cells, must not create a snapshot.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

HASH_FORMAT = "bharatdata-snapshot-v1"


def _canonical_value(value: Any, column: str) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"column {column!r}: {value!r} is not a finite number and cannot be hashed")
        return 0.0 if value == 0.0 else value  # -0.0 and 0.0 are the same number
    raise TypeError(f"column {column!r}: {type(value).__name__} is not a cleaned-contract value")


def canonical_row(record: Mapping[str, Any], columns: Sequence[str]) -> str:
    """One record as its canonical JSON text (see the module docstring). Only ``columns`` are read."""
    return json.dumps(
        {column: _canonical_value(record[column], column) for column in columns},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    )


def _header(schema: Mapping[str, str]) -> str:
    return json.dumps(
        {"format": HASH_FORMAT, "columns": dict(sorted(schema.items()))},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    )


@dataclass(frozen=True)
class CanonicalContent:
    """Cleaned records in canonical order, with the hash they define."""

    content_hash: str
    records: list[Mapping[str, Any]]  # sorted by canonical row; what the Parquet file holds
    row_count: int


def prepare(records: Sequence[Mapping[str, Any]], schema: Mapping[str, str]) -> CanonicalContent:
    """Canonical order + content hash of ``records`` under ``schema`` ({column: declared type}).

    Every record must carry exactly the schema's columns; a missing column raises ``KeyError``
    and an extra one is ignored by the hash only because :func:`bharatdata.clean.dispatch.validate_output`
    (called by the snapshot engine first) refuses it. Raises ``ValueError`` for NaN/Infinity.
    """
    columns = sorted(schema)
    lines = [canonical_row(record, columns) for record in records]
    order = sorted(range(len(lines)), key=lines.__getitem__)  # stable; ties are identical rows
    digest = hashlib.sha256()
    digest.update(_header(schema).encode("ascii"))
    digest.update(b"\n")
    for index in order:
        digest.update(lines[index].encode("ascii"))
        digest.update(b"\n")
    return CanonicalContent(digest.hexdigest(), [records[i] for i in order], len(lines))


def content_hash(records: Sequence[Mapping[str, Any]], schema: Mapping[str, str]) -> str:
    """SHA-256 hex digest of the cleaned data (order-independent; see the module docstring)."""
    return prepare(records, schema).content_hash
