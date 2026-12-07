"""Coercers: pure functions that turn one raw cell into one typed value.

Contract shared by every function here:

- Pure: no I/O, no clock, no globals mutated. Same input, same output.
- Returns a :class:`~bharatdata.clean.types.Coerced`. ``steps`` lists each rule
  that changed the value (rule id, before, after) — this is what feeds the
  "what we fixed" list. ``issue`` marks a failure.
- **Never guesses.** A value that cannot be cleaned unambiguously comes back as
  a failure marker (``value is None`` and ``failed``). It is never replaced by
  0, today's date, or a "best" reading. In particular a date is never retried
  with day and month swapped, and a number with odd digit grouping ("12,34")
  is refused rather than read as a decimal comma.
- Raw ``None`` stays ``None`` with no step: a JSON null is already missing.

Null markers: ``""``, ``"-"``, ``"NA"``, ``"N/A"``, ``"null"`` (any case) mean
"no value" and become ``None`` for dates, numbers and identifiers. Plain strings
only do so when the caller asks (``empty_like_to_none=True``), because for a
free-text column such as ``grade`` the contract decides what blank means.
"""

from __future__ import annotations

import math
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from .types import Coerced, Step, fail

NULL_MARKERS = frozenset({"", "-", "na", "n/a", "null"})

# Currency markers stripped from the front of a number. Units/suffixes are NOT
# stripped by default: a connector must declare the ones it knows are safe.
CURRENCY_PREFIXES = ("₹", "Rs.", "Rs", "INR")

MIN_YEAR = 1800  # earlier years are placeholder dates ("01/01/0001"), not data
DEFAULT_CENTURY_PIVOT = 69  # two-digit year yy <= pivot -> 20yy, otherwise 19yy (POSIX convention)

_MONTHS = {
    name.lower(): number
    for number, names in enumerate(
        (
            ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
            ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
            ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}


# --- strings -----------------------------------------------------------------


def _is_null_marker(text: str) -> bool:
    return text.strip().lower() in NULL_MARKERS


def _tidy(text: str) -> tuple[str, list[Step]]:
    """Trim and collapse whitespace (Unicode-aware, so NBSP and tabs count); report each step."""
    steps: list[Step] = []
    stripped = text.strip()
    if stripped != text:
        steps.append(Step("string_trimmed", text, stripped))
    collapsed = " ".join(stripped.split())
    if collapsed != stripped:
        steps.append(Step("string_whitespace_collapsed", stripped, collapsed))
    return collapsed, steps


def coerce_string(value: Any, *, empty_like_to_none: bool = False) -> Coerced:
    """Trim, collapse internal whitespace, optionally map empty-like values to ``None``.

    Integers become text (rule ``string_from_number``). Floats, booleans and
    containers are refused: how a float should read as text is a decision for
    the connector, not something to guess here. With ``empty_like_to_none`` false
    a blank string stays ``""``.
    """
    if value is None:
        return Coerced(None)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return fail("string_unexpected_type", f"expected text, got {type(value).__name__}")
    steps: list[Step] = []
    if isinstance(value, int):
        text = str(value)
        steps.append(Step("string_from_number", value, text))
    else:
        text = value
    text, tidy_steps = _tidy(text)
    steps.extend(tidy_steps)
    if empty_like_to_none and _is_null_marker(text):
        steps.append(Step("null_marker", text, None))
        return Coerced(None, tuple(steps))
    return Coerced(text, tuple(steps))


# --- identifiers -------------------------------------------------------------


def coerce_identifier(
    value: Any, *, pattern: re.Pattern[str] | str | None = None, what: str = "identifier"
) -> Coerced:
    """Keep an identifier as TEXT — leading zeros are data, never a number.

    Trims whitespace and maps null markers to ``None``. A bare integer is
    converted to text, but zeros it has already lost cannot be recovered and are
    NOT re-added (that would be a guess). A spreadsheet-style ``"110001.0"`` loses
    its ``.0``. If ``pattern`` is given the result must fully match it, otherwise
    the value is refused (``identifier_invalid``) — never padded or repaired.
    """
    if value is None:
        return Coerced(None)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return fail("identifier_invalid", f"{what} must be text, got {type(value).__name__}")
    steps: list[Step] = []
    if isinstance(value, int):
        text = str(value)
        steps.append(Step("identifier_from_number", value, text))
    else:
        text, tidy = _tidy(value)
        steps.extend(tidy)
    if _is_null_marker(text):
        return Coerced(None, (*steps, Step("null_marker", text, None)))
    if re.fullmatch(r"\d+\.0+", text):
        trimmed = text.split(".")[0]
        steps.append(Step("identifier_float_suffix_removed", text, trimmed))
        text = trimmed
    if pattern is not None and not re.fullmatch(pattern, text):
        return fail("identifier_invalid", f"{text!r} is not a valid {what}")
    return Coerced(text, tuple(steps))


_PINCODE_RE = re.compile(r"[1-9][0-9]{5}")


def coerce_pincode(value: Any) -> Coerced:
    """Indian PIN code: exactly six digits, first digit 1-9, kept as text."""
    return coerce_identifier(value, pattern=_PINCODE_RE, what="pincode (six digits, not starting with 0)")


# --- numbers -----------------------------------------------------------------

_PLAIN = re.compile(r"\d+(?:\.\d+)?")
_WESTERN = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")  # 123,456.50
_INDIAN = re.compile(r"\d{1,2}(?:,\d{2})*,\d{3}(?:\.\d+)?")  # 1,23,456.50


def _prefix_regex(prefixes: Iterable[str]) -> re.Pattern[str] | None:
    ordered = sorted(prefixes, key=len, reverse=True)  # "Rs." before "Rs"
    if not ordered:
        return None
    return re.compile(r"(?P<sign>[+-])?\s*(?:(?P<cur>" + "|".join(re.escape(p) for p in ordered) + r")\s*)?(?P<body>.*)", re.I)


def _parse_number(
    value: Any,
    *,
    strip_prefixes: Iterable[str],
    strip_suffixes: Iterable[str],
    min_value: float | None,
    max_value: float | None,
    integer: bool,
) -> Coerced:
    if value is None:
        return Coerced(None)
    steps: list[Step] = []
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return fail("number_unparseable", f"expected a number, got {type(value).__name__}")

    if isinstance(value, str):
        text, tidy = _tidy(value)
        steps.extend(tidy)
        if _is_null_marker(text):
            return Coerced(None, (*steps, Step("null_marker", text, None)))

        sign = ""
        prefix = _prefix_regex(strip_prefixes)
        if prefix is not None:
            m = prefix.fullmatch(text)
            assert m is not None  # body is `.*`, so this always matches
            sign, body = m["sign"] or "", m["body"].strip()
            if m["cur"]:
                steps.append(Step("number_currency_stripped", text, f"{sign}{body}"))
        else:
            sign, body = (text[0], text[1:].strip()) if text[0] in "+-" else ("", text)
        current = f"{sign}{body}"  # the text as it stands after the steps so far

        for suffix in sorted(strip_suffixes, key=len, reverse=True):
            if body.lower().endswith(suffix.lower()) and len(body) > len(suffix):
                stripped = body[: -len(suffix)].rstrip()
                steps.append(Step("number_unit_stripped", current, f"{sign}{stripped}"))
                body = stripped
                current = f"{sign}{body}"
                break

        if _PLAIN.fullmatch(body):
            digits, rule = body, "number_type_coerced"
        elif _WESTERN.fullmatch(body) or _INDIAN.fullmatch(body):
            digits, rule = body.replace(",", ""), "number_grouping_removed"
        else:
            return fail("number_unparseable", f"{value!r} is not a number we can read without guessing")
        try:
            number = Decimal(sign + digits)
        except InvalidOperation:  # unreachable given the regexes; fail safe, never guess
            return fail("number_unparseable", f"{value!r} is not a number")
        result: int | float = int(number) if integer and number == number.to_integral_value() else float(number)
        if integer and not isinstance(result, int):
            return fail("number_not_integer", f"{value!r} has a fractional part but an integer is required")
        steps.append(Step(rule, current, result))
    else:  # already a JSON number
        if isinstance(value, float) and not math.isfinite(value):
            return fail("number_unparseable", f"{value!r} is not a finite number")
        if integer:
            if isinstance(value, float) and not value.is_integer():
                return fail("number_not_integer", f"{value!r} has a fractional part but an integer is required")
            result = int(value)
        else:
            result = float(value)

    if min_value is not None and result < min_value:
        return fail("number_out_of_range", f"{result} is below the minimum {min_value}")
    if max_value is not None and result > max_value:
        return fail("number_out_of_range", f"{result} is above the maximum {max_value}")
    return Coerced(result, tuple(steps))


def coerce_float(
    value: Any,
    *,
    strip_prefixes: Iterable[str] = CURRENCY_PREFIXES,
    strip_suffixes: Iterable[str] = (),
    min_value: float | None = None,
    max_value: float | None = None,
) -> Coerced:
    """Text or number -> float. Indian ("1,23,456.50") and western ("123,456.50") grouping both work.

    ``strip_suffixes`` are units the *connector declares safe* (e.g. ``("/quintal",)``);
    nothing is stripped unless listed. Percent signs are never stripped — "12%" might
    mean 12 or 0.12, so it fails. Null markers give ``None``; anything unreadable is a
    failure marker, never 0.
    """
    return _parse_number(value, strip_prefixes=strip_prefixes, strip_suffixes=strip_suffixes,
                         min_value=min_value, max_value=max_value, integer=False)


def coerce_int(
    value: Any,
    *,
    strip_prefixes: Iterable[str] = (),
    strip_suffixes: Iterable[str] = (),
    min_value: int | None = None,
    max_value: int | None = None,
) -> Coerced:
    """Like :func:`coerce_float` but the result must be a whole number ("12.0" is fine, "12.5" fails)."""
    return _parse_number(value, strip_prefixes=strip_prefixes, strip_suffixes=strip_suffixes,
                         min_value=min_value, max_value=max_value, integer=True)


# --- dates -------------------------------------------------------------------

_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_NUMERIC_DMY = re.compile(r"(\d{1,2})([/-])(\d{1,2})\2(\d{4}|\d{2})")  # separator must repeat
_TEXT_MONTH = re.compile(r"(\d{1,2})-([A-Za-z]{3,9})-(\d{4}|\d{2})")


def _build_date(day: int, month: int, year: int, original: str) -> date | Coerced:
    if year < MIN_YEAR:
        return fail("date_invalid", f"{original!r}: year {year} is before {MIN_YEAR} (placeholder date)")
    try:
        return date(year, month, day)
    except ValueError:
        # Deliberately NOT retried as month/day: "01/13/2024" is refused, not read as 13 Jan.
        return fail("date_invalid", f"{original!r} is not a real calendar date read as day-month-year")


def coerce_date(value: Any, *, century_pivot: int = DEFAULT_CENTURY_PIVOT) -> Coerced:
    """Parse the date formats Indian government data uses into ISO ``YYYY-MM-DD``.

    Supported: ``YYYY-MM-DD``, ``DD/MM/YYYY``, ``DD-MM-YYYY``, ``DD/MM/YY``,
    ``DD-MM-YY``, ``DD-Mon-YYYY`` (``05-Jan-2024``; month names are case-insensitive).
    The numeric day-first formats follow the Indian convention; a value that is
    not a real date read that way is a failure, and the day and month are NEVER
    swapped to rescue it. Slash and dash must not be mixed ("5/1-2024" fails).
    Two-digit years use ``century_pivot`` (yy <= pivot -> 20yy else 19yy); that is
    a documented convention, and every such date still appears in the fix list.
    Anything else — "yesterday", "2024/01/05", "Jan 2024" — fails.
    """
    if value is None:
        return Coerced(None)
    if not isinstance(value, str):
        return fail("date_unparseable", f"expected date text, got {type(value).__name__}")
    text, steps = _tidy(value)
    if _is_null_marker(text):
        return Coerced(None, (*steps, Step("null_marker", text, None)))

    def finish(day: int, month: int, year: int, *, was_iso: bool) -> Coerced:
        built = _build_date(day, month, year, value)
        if isinstance(built, Coerced):
            return built
        iso = built.isoformat()
        out = list(steps)
        if not (was_iso and text == iso):
            out.append(Step("date_to_iso", text, iso))
        return Coerced(iso, tuple(out))

    def full_year(digits: str) -> int:
        year = int(digits)
        if len(digits) == 2:
            year += 2000 if year <= century_pivot else 1900
        return year

    if m := _ISO.fullmatch(text):
        return finish(int(m[3]), int(m[2]), int(m[1]), was_iso=True)
    if m := _NUMERIC_DMY.fullmatch(text):
        return finish(int(m[1]), int(m[3]), full_year(m[4]), was_iso=False)
    if m := _TEXT_MONTH.fullmatch(text):
        month = _MONTHS.get(m[2].lower())
        if month is None:
            return fail("date_unparseable", f"{value!r}: {m[2]!r} is not an English month name")
        return finish(int(m[1]), month, full_year(m[3]), was_iso=False)
    return fail("date_unparseable", f"{value!r} is not in a supported date format")


# --- date-times --------------------------------------------------------------

# "<date> <time>" or "<date>T<time>"; time is 24h HH:MM[:SS] or 12h with AM/PM. No zone suffix.
_DATETIME = re.compile(
    r"(?P<date>\S+?)(?:\s+|T)(?P<h>\d{1,2}):(?P<m>\d{2})(?::(?P<s>\d{2}))?(?:\s*(?P<ampm>[AaPp][Mm]))?"
)


def coerce_datetime(value: Any, *, century_pivot: int = DEFAULT_CENTURY_PIVOT) -> Coerced:
    """Parse "date + time" text into ISO ``YYYY-MM-DDTHH:MM:SS`` (naive: no time zone is attached).

    The date part accepts exactly the formats :func:`coerce_date` does (day-first, never swapped);
    the time part is ``HH:MM`` or ``HH:MM:SS`` (24h), or 12h with ``AM``/``PM``. A missing seconds
    field is written as ``:00`` (a representation, not a guess). A value with **no time part** is
    refused, never read as midnight, and a trailing zone ("Z", "+05:30", "IST") is refused too:
    attaching or converting a zone would be a guess. ``24:00`` and ``13:00 PM`` are invalid.
    Null markers give ``None``; anything unreadable is a failure marker.
    """
    if value is None:
        return Coerced(None)
    if not isinstance(value, str):
        return fail("datetime_unparseable", f"expected date-time text, got {type(value).__name__}")
    text, steps = _tidy(value)
    if _is_null_marker(text):
        return Coerced(None, (*steps, Step("null_marker", text, None)))
    m = _DATETIME.fullmatch(text)
    if m is None:
        return fail("datetime_unparseable", f"{value!r} is not in a supported date-time format")
    day = coerce_date(m["date"], century_pivot=century_pivot)
    if day.failed or day.value is None:
        rule = "datetime_invalid" if day.issue and day.issue.rule == "date_invalid" else "datetime_unparseable"
        return fail(rule, f"{value!r}: {day.issue.reason if day.issue else 'no date'}")
    hour, minute, second = int(m["h"]), int(m["m"]), int(m["s"] or 0)
    if m["ampm"]:
        if not 1 <= hour <= 12:
            return fail("datetime_invalid", f"{value!r}: hour {hour} is not valid on a 12-hour clock")
        hour = hour % 12 + (12 if m["ampm"].lower() == "pm" else 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return fail("datetime_invalid", f"{value!r} is not a real time of day")
    iso = f"{day.value}T{hour:02d}:{minute:02d}:{second:02d}"
    out = list(steps)
    if text != iso:
        out.append(Step("datetime_to_iso", text, iso))
    return Coerced(iso, tuple(out))
