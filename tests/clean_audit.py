"""Independent audit of a clean run: do the fix list and counts match what actually changed?

Used by the golden tests and by the mutation-style tests. It looks only at the raw input,
the cleaned output and the report — not at any coercer — so it cannot share a bug with them.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Mapping, Sequence

_MISSING = object()


def _different(raw: Any, cleaned: Any) -> bool:
    """True when the cell visibly changed: other type or other value (1500 -> 1500.0 does not count)."""
    if raw is _MISSING:
        return True
    if isinstance(raw, bool) or isinstance(cleaned, bool):
        return raw is not cleaned
    return raw != cleaned


def audit(raw_records: Sequence[Mapping[str, Any]], cleaned: Sequence[Mapping[str, Any]], report, schema_columns) -> list[str]:
    """Return a list of problems; empty means the report accounts for every change, exactly."""
    problems: list[str] = []
    fixes, issues = report.fixes, report.issues
    if report.entries_truncated:
        return ["audit needs an untruncated report"]

    # 1. counts are exactly the entries, rule by rule
    if dict(Counter(f.rule for f in fixes)) != report.counts:
        problems.append(f"fix counts {report.counts} != entries {dict(Counter(f.rule for f in fixes))}")
    if dict(Counter(i.rule for i in issues)) != report.issue_counts:
        problems.append("issue counts do not match issue entries")

    # 2. which cells really changed (by comparing raw with cleaned, nothing else)
    changed = {
        (i, col)
        for i, (raw, out) in enumerate(zip(raw_records, cleaned))
        for col in schema_columns
        if _different(raw.get(col, _MISSING), out[col])
    }
    fixed_cells = {(f.record, f.field) for f in fixes}
    issue_cells = {(x.record, x.field) for x in issues}

    # 3. every change is explained; every fix explains a change
    for cell in sorted(changed - fixed_cells - issue_cells):
        problems.append(f"cell {cell} changed but nothing in the fix list or issues explains it")
    for cell in sorted(fixed_cells - changed):
        problems.append(f"cell {cell} has a fix entry but its value did not change")

    # 4. per cell, the steps chain raw -> ... -> cleaned
    by_cell: dict[tuple[int, str], list] = {}
    for f in fixes:
        by_cell.setdefault((f.record, f.field), []).append(f)
    for (i, col), steps in by_cell.items():
        raw_value = raw_records[i].get(col, _MISSING)
        if steps[0].before != raw_value:
            problems.append(f"cell {(i, col)}: first step starts at {steps[0].before!r}, raw is {raw_value!r}")
        for earlier, later in zip(steps, steps[1:]):
            if earlier.after != later.before:
                problems.append(f"cell {(i, col)}: step chain broken between {earlier.rule} and {later.rule}")
        if _different(steps[-1].after, cleaned[i][col]):
            problems.append(f"cell {(i, col)}: last step ends at {steps[-1].after!r}, cleaned is {cleaned[i][col]!r}")
    return problems
