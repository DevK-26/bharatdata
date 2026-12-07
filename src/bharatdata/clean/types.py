"""Shared result types and the catalogue of cleaning rules.

Every coercer returns a :class:`Coerced`. It carries the cleaned value, the
ordered :class:`Step` s that changed it (each one a rule that fired, with the
value before and after), and — when the value could not be cleaned safely — an
:class:`Issue`. A value with an issue is a *failure marker*: the coercer did
not guess. ``RULES`` is the single list of rule ids, with the plain-language
label the dataset page's "what we fixed" section shows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# rule id -> label for the "what we fixed" section. A rule that fires but is not
# listed here is a bug (tests enforce it), so the product never shows a bare id.
RULES: dict[str, str] = {
    # strings / generic
    "string_trimmed": "Leading/trailing spaces removed",
    "string_whitespace_collapsed": "Repeated internal spaces collapsed",
    "string_from_number": "Number converted to text",
    "null_marker": "Empty-like value (blank, NA, N/A, null, -) stored as missing",
    # numbers
    "number_currency_stripped": "Currency symbol removed",
    "number_unit_stripped": "Unit suffix removed",
    "number_grouping_removed": "Digit grouping (e.g. 1,23,456) removed and value converted to a number",
    "number_type_coerced": "Text converted to a number",
    # dates
    "date_to_iso": "Date rewritten as ISO YYYY-MM-DD",
    "datetime_to_iso": "Date-time rewritten as ISO YYYY-MM-DDTHH:MM:SS (no time zone attached)",
    # identifiers
    "identifier_from_number": "Numeric identifier converted to text",
    "identifier_float_suffix_removed": "Spreadsheet '.0' suffix removed from identifier",
    # reference data
    "state_name_normalised": "State name case/spacing/punctuation normalised",
    "state_abbreviation_expanded": "State abbreviation expanded to the full name",
    "state_renamed": "Old or alternate state name replaced by the current official name",
    "state_spelling_corrected": "Known misspelling of a state name corrected",
    "district_name_normalised": "District name case/spacing/punctuation normalised",
    "district_renamed": "Old district name replaced by the current name",
    # air quality
    "pollutant_name_normalised": "Pollutant name normalised to its standard identifier (e.g. 'pm 2.5' -> 'PM2.5')",
    "aqi_category_normalised": "AQI category spelling/case normalised to the CPCB category name",
}

# Issue rules: values that could NOT be cleaned safely. Nothing was guessed.
ISSUE_RULES: dict[str, str] = {
    "number_unparseable": "Value is not a recognisable number; stored as missing",
    "number_out_of_range": "Number is outside the allowed range; stored as missing",
    "number_not_integer": "Value has a fractional part but the column is an integer; stored as missing",
    "date_unparseable": "Value is not a recognisable date; stored as missing",
    "date_invalid": "Value looks like a date but is not a real calendar date; stored as missing",
    "datetime_unparseable": "Value is not a recognisable date-time; stored as missing",
    "datetime_invalid": "Value looks like a date-time but is not a real calendar date/time; stored as missing",
    "identifier_invalid": "Identifier does not have the required shape; stored as missing",
    "string_unexpected_type": "Value is not text (or a number); stored as missing",
    "state_unknown": "State name not recognised; kept exactly as received",
    "district_unknown": "District not in the reference list (coverage is partial); kept as received",
    "pollutant_unknown": "Pollutant name not recognised; kept exactly as received",
    "aqi_category_unknown": "AQI category not recognised; kept exactly as received",
    "missing_field": "Field absent from the source record; stored as missing",
}


@dataclass(frozen=True)
class Step:
    """One rule firing: ``rule`` changed ``before`` into ``after``."""

    rule: str
    before: Any
    after: Any


@dataclass(frozen=True)
class Issue:
    """Why a value could not be cleaned safely (``rule`` is an ISSUE_RULES id)."""

    rule: str
    reason: str


@dataclass(frozen=True)
class Coerced:
    """Outcome of one coercion.

    ``value`` is the cleaned value. ``steps`` are the rules that changed it, in
    order; empty means the value was already clean. ``issue`` is set when the
    value could not be cleaned safely — then ``failed`` is True and, for typed
    coercers (dates, numbers, identifiers), ``value`` is ``None``: a failure is
    never replaced by a guess or by 0. Reference-data normalisers (state,
    district) instead pass an unrecognised value through unchanged *and* flag it.
    """

    value: Any
    steps: tuple[Step, ...] = ()
    issue: Issue | None = None

    @property
    def failed(self) -> bool:
        return self.issue is not None

    @property
    def changed(self) -> bool:
        return bool(self.steps)


def fail(rule: str, reason: str) -> Coerced:
    """A failure marker: no value and an issue. Partial steps are dropped on purpose —
    the cell ends up missing, so "trimmed" or "currency stripped" would describe a change
    that did not survive."""
    return Coerced(None, (), Issue(rule, reason))
