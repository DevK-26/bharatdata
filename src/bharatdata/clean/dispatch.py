"""The per-dataset ``clean()`` contract, the connector registry and ``clean_dataset``.

THE CONTRACT
------------
A connector is one function per dataset slug::

    @register("some-dataset-slug")
    def clean(records: list[dict], ctx: CleanContext) -> list[dict]: ...

- **In:** ``records`` — the raw JSON records exactly as the fetcher stored them in the
  raw zone (the ``records`` list of each page file, pages concatenated in order).
  Source values are mostly strings. The function must not mutate them.
- **Out:** one cleaned record (a plain ``dict``) per input record, in input order, whose
  keys are exactly the registry entry's ``expected_schema`` columns and whose values
  have the declared types: ``string`` -> ``str``, ``integer`` -> ``int``, ``float`` ->
  ``float``, ``boolean`` -> ``bool``, ``date`` -> ISO ``"YYYY-MM-DD"`` text,
  ``datetime`` -> ISO-8601 text; ``None`` for a missing value. Output is pandas-free
  and JSON-serialisable; Phase B3 casts it to Parquet using ``expected_schema``.
  Identifiers (pincode) are ``str``.
- **Record every change** by reading cells through ``ctx.field(i, raw, name, coercer)``.
  The framework rejects a change that no rule accounts for (``UnrecordedChange``).
- **Never guess:** unparseable values become ``None`` plus an issue (the coercers do this).

``clean_dataset(slug, raw)`` runs the registered connector, checks the output against
the contract (``ContractError`` if violated), then scores the cleaned data with the
CSV Doctor-derived profiler. It returns a :class:`CleanResult` holding the records,
the structured "what we fixed" report and the quality report.

Adding dataset N (Phase C2) = one new module in ``clean/connectors/`` that calls
``@register(slug)`` + one golden test. Connector modules are discovered
automatically, so no framework file changes.
"""

from __future__ import annotations

import importlib
import json
import pkgutil
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..registry import DatasetEntry, load_registry
from .fixlog import DEFAULT_MAX_ENTRIES, CleanContext, FixReport
from .quality import assess_quality

CleanFn = Callable[[list[dict[str, Any]], CleanContext], list[dict[str, Any]]]


class ContractError(Exception):
    """A connector's output (or a request to clean) violates the clean() contract."""


_CONNECTORS: dict[str, CleanFn] = {}


def register(slug: str) -> Callable[[CleanFn], CleanFn]:
    """Decorator: register ``fn`` as the clean() for dataset ``slug`` (one per slug)."""

    def decorator(fn: CleanFn) -> CleanFn:
        if slug in _CONNECTORS:
            raise ContractError(f"a connector for {slug!r} is already registered")
        _CONNECTORS[slug] = fn
        return fn

    return decorator


def unregister(slug: str) -> None:
    """Remove a connector (used by tests that register throwaway ones)."""
    _CONNECTORS.pop(slug, None)


def load_connectors() -> None:
    """Import every module in ``bharatdata.clean.connectors`` so each can ``@register`` itself."""
    from . import connectors

    for module in pkgutil.iter_modules(connectors.__path__):
        importlib.import_module(f"{connectors.__name__}.{module.name}")


def registered_slugs() -> list[str]:
    load_connectors()
    return sorted(_CONNECTORS)


def get_connector(slug: str) -> CleanFn:
    load_connectors()
    try:
        return _CONNECTORS[slug]
    except KeyError:
        raise ContractError(f"no connector registered for {slug!r}; known: {sorted(_CONNECTORS)}") from None


# --- raw input ---------------------------------------------------------------

def extract_records(raw: Any) -> list[dict[str, Any]]:
    """Raw-zone payload(s) -> flat list of record dicts.

    Accepts one page (``{"records": [...]}``), a list of pages, or a bare list of records.
    """
    def page_records(page: Any) -> list[dict[str, Any]] | None:
        if isinstance(page, dict) and isinstance(page.get("records"), list):
            return page["records"]
        return None

    single = page_records(raw)
    if single is not None:
        records = list(single)
    elif isinstance(raw, list) and raw and all(page_records(p) is not None for p in raw):
        records = [r for p in raw for r in page_records(p)]  # type: ignore[union-attr]
    elif isinstance(raw, list):
        records = list(raw)
    else:
        raise ContractError("raw input must be a page {'records': [...]}, a list of pages or a list of records")
    bad = next((i for i, r in enumerate(records) if not isinstance(r, dict)), None)
    if bad is not None:
        raise ContractError(f"record {bad} is {type(records[bad]).__name__}, expected an object")
    return records


def read_raw_files(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    """Records from raw-zone page files (``data/raw/<slug>/<ts>.json``), in the order given. Read-only."""
    pages = [json.loads(Path(p).read_bytes()) for p in paths]
    return extract_records(pages) if pages else []


# --- output validation -------------------------------------------------------

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _type_ok(declared: str, value: Any) -> bool:
    if value is None:
        return True
    if declared == "string":
        return isinstance(value, str)
    if declared == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if declared == "float":
        return isinstance(value, float)
    if declared == "boolean":
        return isinstance(value, bool)
    if declared == "date":
        if not (isinstance(value, str) and _ISO_DATE.fullmatch(value)):
            return False
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
        return True
    if declared == "datetime":
        if not isinstance(value, str):
            return False
        try:
            datetime.fromisoformat(value)
        except ValueError:
            return False
        return True
    return False


def validate_output(records: Sequence[Mapping[str, Any]], expected_schema: Mapping[str, str]) -> None:
    """Raise ContractError unless every record has exactly the schema's columns with the declared types."""
    problems: list[str] = []
    columns = set(expected_schema)
    for i, record in enumerate(records):
        extra, missing = set(record) - columns, columns - set(record)
        if extra or missing:
            problems.append(f"record {i}: extra columns {sorted(extra)}, missing columns {sorted(missing)}")
        for name, declared in expected_schema.items():
            if name in record and not _type_ok(declared, record[name]):
                problems.append(f"record {i} column {name!r}: {record[name]!r} is not a valid {declared}")
        if len(problems) >= 10:
            break
    if problems:
        raise ContractError("connector output violates expected_schema:\n  " + "\n  ".join(problems))


# --- running a connector -----------------------------------------------------

@dataclass(frozen=True)
class CleanResult:
    slug: str
    records: list[dict[str, Any]]
    fixes: FixReport
    quality: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable form (what Phase B3/D store and render)."""
        return {"slug": self.slug, "records": self.records, "fixes": self.fixes.to_dict(), "quality": self.quality}


def clean_dataset(
    slug: str,
    raw: Any,
    *,
    entry: DatasetEntry | None = None,
    max_entries: int = DEFAULT_MAX_ENTRIES,
) -> CleanResult:
    """Clean raw records for dataset ``slug`` with its registered connector and score the result.

    ``entry`` defaults to the dataset's registry file (``registry/<slug>.yaml``).
    """
    connector = get_connector(slug)
    if entry is None:
        registry = load_registry()
        if slug not in registry:
            raise ContractError(f"{slug!r} has a connector but no registry/{slug}.yaml entry")
        entry = registry[slug]
    if entry.slug != slug:
        raise ContractError(f"entry is for {entry.slug!r}, not {slug!r}")

    records = extract_records(raw)
    ctx = CleanContext(max_entries=max_entries)
    ctx.report.records_in = len(records)
    cleaned = connector(records, ctx)
    if not isinstance(cleaned, list) or len(cleaned) != len(records):
        got = len(cleaned) if isinstance(cleaned, list) else type(cleaned).__name__
        raise ContractError(f"connector for {slug!r} returned {got} records for {len(records)} inputs")
    validate_output(cleaned, entry.expected_schema)
    ctx.report.records_out = len(cleaned)

    dropped: dict[str, int] = {}
    for record in records:
        for name in record:
            if name not in entry.expected_schema:
                dropped[name] = dropped.get(name, 0) + 1
    ctx.report.dropped_fields = dropped

    quality = assess_quality(cleaned, entry.expected_schema, ctx.report.issue_counts_by_field())
    return CleanResult(slug, cleaned, ctx.report, quality)
