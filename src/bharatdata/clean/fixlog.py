"""The fix log ("what we fixed") and the context connectors clean through.

The fix list is a product feature (Phase D renders it on the dataset page), so it
is structured data, not log lines:

- ``fixes``: one entry per rule firing — record index, field, rule id, before, after.
- ``issues``: one entry per value that could NOT be cleaned safely (nothing guessed).
- ``counts`` / ``issue_counts``: per rule, always exact.

Entry lists are capped (``max_entries``, default 10,000 each) so a 150k-row
dataset cannot produce an unbounded report; the counts are never capped, and
``entries_truncated`` says when the lists were.

Connectors do all cell access through :meth:`CleanContext.field`, which is where the
framework enforces "no silent change": if a coercer hands back a value that differs
from the raw one without recording a step (or an issue), it raises
:class:`UnrecordedChange` instead of letting the change go unlisted.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping

from .types import ISSUE_RULES, RULES, Coerced, Step

DEFAULT_MAX_ENTRIES = 10_000


class UnrecordedChange(Exception):
    """A coercer changed a value but did not report the rule that changed it."""


@dataclass(frozen=True)
class FixEntry:
    record: int
    field: str
    rule: str
    before: Any
    after: Any


@dataclass(frozen=True)
class IssueEntry:
    record: int
    field: str
    rule: str
    value: Any
    reason: str


@dataclass
class FixReport:
    records_in: int = 0
    records_out: int = 0
    fixes: list[FixEntry] = field(default_factory=list)
    issues: list[IssueEntry] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    issue_counts: dict[str, int] = field(default_factory=dict)
    dropped_fields: dict[str, int] = field(default_factory=dict)  # source fields not in the schema
    entries_truncated: bool = False
    _issues_by_field: dict[str, Counter] = field(default_factory=dict, repr=False)

    def issue_counts_by_field(self) -> dict[str, dict[str, int]]:
        """{field: {issue rule: count}} — computed from the full counters, not the capped list."""
        return {name: dict(rules) for name, rules in self._issues_by_field.items()}

    def to_dict(self) -> dict[str, Any]:
        return {
            "records_in": self.records_in,
            "records_out": self.records_out,
            "counts": dict(sorted(self.counts.items())),
            "issue_counts": dict(sorted(self.issue_counts.items())),
            "rule_labels": {r: (RULES.get(r) or ISSUE_RULES.get(r)) for r in (*self.counts, *self.issue_counts)},
            "fixes": [asdict(f) for f in self.fixes],
            "issues": [asdict(i) for i in self.issues],
            "issue_counts_by_field": {k: dict(sorted(v.items())) for k, v in sorted(self.issue_counts_by_field().items())},
            "dropped_fields": dict(sorted(self.dropped_fields.items())),
            "entries_truncated": self.entries_truncated,
        }


def _same(before: Any, after: Any) -> bool:
    """Equal values; a bool only equals the same bool (so 1 != True) — int 1500 == float 1500.0 is fine."""
    if isinstance(before, bool) or isinstance(after, bool):
        return before is after
    return before == after


class CleanContext:
    """Collects the fix report while a connector's ``clean()`` runs."""

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        self.report = FixReport()
        self._max_entries = max_entries

    # -- recording -----------------------------------------------------------
    def _add_fix(self, record: int, name: str, rule: str, before: Any, after: Any) -> None:
        if rule not in RULES:
            raise UnrecordedChange(f"rule {rule!r} is not in RULES; add its label first")
        self.report.counts[rule] = self.report.counts.get(rule, 0) + 1
        if len(self.report.fixes) < self._max_entries:
            self.report.fixes.append(FixEntry(record, name, rule, before, after))
        else:
            self.report.entries_truncated = True

    def _add_issue(self, record: int, name: str, rule: str, value: Any, reason: str) -> None:
        if rule not in ISSUE_RULES:
            raise UnrecordedChange(f"issue rule {rule!r} is not in ISSUE_RULES; add its label first")
        self.report.issue_counts[rule] = self.report.issue_counts.get(rule, 0) + 1
        self.report._issues_by_field.setdefault(name, Counter())[rule] += 1
        if len(self.report.issues) < self._max_entries:
            self.report.issues.append(IssueEntry(record, name, rule, value, reason))
        else:
            self.report.entries_truncated = True

    def note(self, record: int, field_name: str, rule: str, before: Any, after: Any) -> None:
        """Record a connector-specific fix that is not made by a coercer (its rule must be in RULES)."""
        self._add_fix(record, field_name, rule, before, after)

    def apply(self, record: int, field_name: str, raw: Any, result: Coerced) -> Any:
        """Record what ``result`` did to ``raw`` and return the cleaned value."""
        steps: tuple[Step, ...] = result.steps
        if steps and not _same(steps[-1].after, result.value):
            raise UnrecordedChange(
                f"record {record} field {field_name!r}: last recorded step ends at "
                f"{steps[-1].after!r} but the coercer returned {result.value!r}"
            )
        if not steps and result.issue is None and not _same(raw, result.value):
            raise UnrecordedChange(
                f"record {record} field {field_name!r}: value changed from {raw!r} to "
                f"{result.value!r} but no rule was recorded"
            )
        for step in steps:
            self._add_fix(record, field_name, step.rule, step.before, step.after)
        if result.issue is not None:
            self._add_issue(record, field_name, result.issue.rule, raw, result.issue.reason)
        return result.value

    def field(self, record: int, raw_record: Mapping[str, Any], name: str,
              coercer: Callable[[Any], Coerced]) -> Any:
        """Read ``name`` from a raw record, clean it with ``coercer``, record the outcome."""
        if name not in raw_record:
            self._add_issue(record, name, "missing_field", None, f"field {name!r} is absent from the source record")
            return None
        raw = raw_record[name]
        return self.apply(record, name, raw, coercer(raw))
