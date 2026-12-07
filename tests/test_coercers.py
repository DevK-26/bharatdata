"""Every coercer, including the failure cases: nothing is ever silently guessed."""

from __future__ import annotations

import pytest

from bharatdata.clean import (
    coerce_date,
    coerce_datetime,
    coerce_float,
    coerce_identifier,
    coerce_int,
    coerce_pincode,
    coerce_string,
)
from bharatdata.clean.types import ISSUE_RULES, RULES


def rules(result):
    return [s.rule for s in result.steps]


# --- dates ---------------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "iso", "fired"),
    [
        ("2024-01-05", "2024-01-05", []),                       # already ISO: no fix recorded
        ("05/01/2024", "2024-01-05", ["date_to_iso"]),          # DD/MM/YYYY
        ("05-01-2024", "2024-01-05", ["date_to_iso"]),          # DD-MM-YYYY
        ("5/1/2024", "2024-01-05", ["date_to_iso"]),            # single-digit day/month
        ("05-Jan-2024", "2024-01-05", ["date_to_iso"]),         # DD-Mon-YYYY
        ("05-JAN-2024", "2024-01-05", ["date_to_iso"]),         # month name case-insensitive
        ("5-sept-2024", "2024-09-05", ["date_to_iso"]),
        ("05/01/24", "2024-01-05", ["date_to_iso"]),            # DD/MM/YY
        ("05-01-24", "2024-01-05", ["date_to_iso"]),
        ("29/02/2024", "2024-02-29", ["date_to_iso"]),          # real leap day
        ("  05/01/2024 ", "2024-01-05", ["string_trimmed", "date_to_iso"]),
        ("13/01/2024", "2024-01-13", ["date_to_iso"]),          # day 13 is only valid day-first
    ],
)
def test_dates_parse_to_iso(raw, iso, fired):
    result = coerce_date(raw)
    assert result.value == iso and not result.failed
    assert rules(result) == fired
    if fired:  # the last step lands exactly on the returned value
        assert result.steps[-1].after == iso


def test_date_step_records_from_and_to():
    (step,) = coerce_date("05/01/2024").steps
    assert (step.rule, step.before, step.after) == ("date_to_iso", "05/01/2024", "2024-01-05")


@pytest.mark.parametrize(
    ("raw", "rule"),
    [
        ("01/13/2024", "date_invalid"),    # month 13: NOT swapped into 13 Jan
        ("31/02/2024", "date_invalid"),
        ("29/02/2023", "date_invalid"),    # not a leap year
        ("00/00/0000", "date_invalid"),
        ("01/01/0001", "date_invalid"),    # placeholder year
        ("2024-13-01", "date_invalid"),
        ("32-Jan-2024", "date_invalid"),
        ("garbage", "date_unparseable"),
        ("2024/01/05", "date_unparseable"),  # unsupported separator layout
        ("5/1-2024", "date_unparseable"),    # mixed separators
        ("Jan 2024", "date_unparseable"),
        ("05-Foo-2024", "date_unparseable"),
        ("05/01/202", "date_unparseable"),
        ("yesterday", "date_unparseable"),
        (20240105, "date_unparseable"),
    ],
)
def test_bad_dates_fail_and_are_never_guessed(raw, rule):
    result = coerce_date(raw)
    assert result.failed and result.value is None and result.issue.rule == rule
    assert result.steps == ()
    assert rule in ISSUE_RULES


def test_day_and_month_are_never_swapped():
    # 01/13/2024 would be a valid US date; day-first reading fails, and that is the end of it.
    assert coerce_date("01/13/2024").value is None
    # 05/01/2024 is read day-first (5 January), never month-first (1 May).
    assert coerce_date("05/01/2024").value == "2024-01-05"


@pytest.mark.parametrize(("raw", "iso"), [("69", "2069"), ("70", "1970"), ("00", "2000"), ("24", "2024")])
def test_two_digit_year_pivot_is_documented_and_adjustable(raw, iso):
    assert coerce_date(f"01/02/{raw}").value == f"{iso}-02-01"


def test_two_digit_year_pivot_parameter():
    assert coerce_date("01/02/30", century_pivot=29).value == "1930-02-01"


@pytest.mark.parametrize("raw", ["", "NA", "N/A", "na", "null", "NULL", "-", "  "])
def test_date_null_markers_become_none(raw):
    result = coerce_date(raw)
    assert result.value is None and not result.failed
    assert rules(result)[-1] == "null_marker"


def test_date_none_stays_none_without_a_step():
    assert coerce_date(None).value is None and coerce_date(None).steps == ()


# --- date-times ----------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "iso", "fired"),
    [
        ("2026-12-07T10:00:00", "2026-12-07T10:00:00", []),                 # already canonical: no fix recorded
        ("2026-12-07T00:00:00", "2026-12-07T00:00:00", []),                 # an explicit midnight is data
        ("2026-12-07 10:00:00", "2026-12-07T10:00:00", ["datetime_to_iso"]),  # space -> T
        ("2026-12-07T10:00", "2026-12-07T10:00:00", ["datetime_to_iso"]),   # missing seconds written as :00
        ("07-12-2026 10:00:00", "2026-12-07T10:00:00", ["datetime_to_iso"]),  # DD-MM-YYYY HH:MM:SS
        ("07/12/2026 10:00", "2026-12-07T10:00:00", ["datetime_to_iso"]),
        ("7/12/2026 9:05:03", "2026-12-07T09:05:03", ["datetime_to_iso"]),  # single-digit day and hour
        ("07-Dec-2026 10:00:00", "2026-12-07T10:00:00", ["datetime_to_iso"]),
        ("07-12-26 10:00", "2026-12-07T10:00:00", ["datetime_to_iso"]),     # two-digit year, documented pivot
        ("29-02-2024 23:59:59", "2024-02-29T23:59:59", ["datetime_to_iso"]),  # real leap day, last second
        ("07-12-2026 10:00 PM", "2026-12-07T22:00:00", ["datetime_to_iso"]),  # 12-hour clock
        ("07-12-2026 10:00 pm", "2026-12-07T22:00:00", ["datetime_to_iso"]),
        ("07-12-2026 12:00 AM", "2026-12-07T00:00:00", ["datetime_to_iso"]),  # 12 AM is midnight
        ("07-12-2026 12:30 PM", "2026-12-07T12:30:00", ["datetime_to_iso"]),  # 12 PM is noon
        ("07-12-2026 1:05:09PM", "2026-12-07T13:05:09", ["datetime_to_iso"]),
        ("  07-12-2026 10:00:00 ", "2026-12-07T10:00:00", ["string_trimmed", "datetime_to_iso"]),
    ],
)
def test_datetimes_parse_to_iso(raw, iso, fired):
    result = coerce_datetime(raw)
    assert result.value == iso and not result.failed
    assert rules(result) == fired
    if fired:  # the steps chain and the last one lands exactly on the returned value
        assert result.steps[-1].after == iso
        assert result.steps[-1].before == raw.strip()


@pytest.mark.parametrize(
    ("raw", "rule"),
    [
        ("31-02-2026 10:00:00", "datetime_invalid"),    # not a real date
        ("01/13/2026 10:00", "datetime_invalid"),       # month 13: NOT swapped into 13 Jan
        ("07-12-0001 10:00", "datetime_invalid"),       # placeholder year
        ("07-12-2026 24:00:00", "datetime_invalid"),    # hour 24
        ("07-12-2026 25:00:00", "datetime_invalid"),
        ("07-12-2026 10:60:00", "datetime_invalid"),    # minute 60
        ("07-12-2026 10:00:60", "datetime_invalid"),    # second 60 (no leap seconds)
        ("07-12-2026 13:00 PM", "datetime_invalid"),    # 13 is not on a 12-hour clock
        ("07-12-2026 0:30 AM", "datetime_invalid"),     # neither is 0
        ("07-12-2026", "datetime_unparseable"),         # no time part: refused, never read as midnight
        ("10:00:00", "datetime_unparseable"),           # no date part
        ("07-12-2026 10", "datetime_unparseable"),      # no minutes
        ("07-12-2026 10:0", "datetime_unparseable"),    # minutes need two digits
        ("07-12-2026 10:00:00 IST", "datetime_unparseable"),   # a zone is never guessed or converted
        ("2026-12-07T10:00:00Z", "datetime_unparseable"),
        ("2026-12-07T10:00:00+05:30", "datetime_unparseable"),
        ("garbage", "datetime_unparseable"),
        ("yesterday 10:00", "datetime_unparseable"),    # the date part is not a supported format
        ("2026/12/07 10:00", "datetime_unparseable"),
        (20261207100000, "datetime_unparseable"),       # a number is not date-time text
        (1.5, "datetime_unparseable"),
    ],
)
def test_bad_datetimes_fail_and_are_never_guessed(raw, rule):
    result = coerce_datetime(raw)
    assert result.failed and result.value is None and result.issue.rule == rule
    assert result.steps == ()  # a failed cell shows no half-applied fixes
    assert rule in ISSUE_RULES


def test_datetime_failure_reason_names_the_whole_value_and_the_cause():
    assert coerce_datetime("31-02-2026 10:00:00").issue.reason == (
        "'31-02-2026 10:00:00': '31-02-2026' is not a real calendar date read as day-month-year"
    )
    assert coerce_datetime("07-12-2026 25:00:00").issue.reason == "'07-12-2026 25:00:00' is not a real time of day"
    assert coerce_datetime("07-12-2026").issue.reason == "'07-12-2026' is not in a supported date-time format"


def test_datetime_step_records_from_and_to():
    (step,) = coerce_datetime("07-12-2026 10:00 PM").steps
    assert (step.rule, step.before, step.after) == ("datetime_to_iso", "07-12-2026 10:00 PM", "2026-12-07T22:00:00")


def test_datetime_day_and_month_are_never_swapped_and_no_zone_is_attached():
    assert coerce_datetime("05/01/2026 10:00").value == "2026-01-05T10:00:00"   # 5 January, not 1 May
    assert coerce_datetime("01/13/2026 10:00").value is None
    assert "+" not in coerce_datetime("07-12-2026 10:00").value and not coerce_datetime("07-12-2026 10:00").value.endswith("Z")


def test_datetime_two_digit_year_pivot_parameter():
    assert coerce_datetime("01-02-30 10:00", century_pivot=29).value == "1930-02-01T10:00:00"
    assert coerce_datetime("01-02-30 10:00").value == "2030-02-01T10:00:00"


@pytest.mark.parametrize("raw", ["", "NA", "N/A", "na", "null", "NULL", "-", "  "])
def test_datetime_null_markers_become_none(raw):
    result = coerce_datetime(raw)
    assert result.value is None and not result.failed
    assert rules(result)[-1] == "null_marker"


def test_datetime_none_stays_none_without_a_step():
    assert coerce_datetime(None).value is None and coerce_datetime(None).steps == ()


def test_datetime_is_pure_and_its_rules_are_labelled():
    assert coerce_datetime("07-12-2026 10:00") == coerce_datetime("07-12-2026 10:00")
    assert {"datetime_to_iso"} <= set(RULES) and {"datetime_unparseable", "datetime_invalid"} <= set(ISSUE_RULES)


# --- numbers -------------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "expected", "last_rule"),
    [
        ("1,23,456.50", 123456.5, "number_grouping_removed"),    # Indian grouping
        ("123,456.50", 123456.5, "number_grouping_removed"),     # western grouping
        ("12,34,567", 1234567.0, "number_grouping_removed"),
        ("1,234", 1234.0, "number_grouping_removed"),
        ("12,345,678", 12345678.0, "number_grouping_removed"),
        ("1,23,45,678", 12345678.0, "number_grouping_removed"),
        ("1500", 1500.0, "number_type_coerced"),
        ("1500.75", 1500.75, "number_type_coerced"),
        ("007", 7.0, "number_type_coerced"),
        ("-250.5", -250.5, "number_type_coerced"),
        ("+12", 12.0, "number_type_coerced"),
        ("-1,23,456", -123456.0, "number_grouping_removed"),
        ("₹1,500", 1500.0, "number_grouping_removed"),
        ("Rs. 1,500", 1500.0, "number_grouping_removed"),
        ("Rs.1500", 1500.0, "number_type_coerced"),
        ("INR 2,000.50", 2000.5, "number_grouping_removed"),
        ("-₹500", -500.0, "number_type_coerced"),
    ],
)
def test_numbers_parse(raw, expected, last_rule):
    result = coerce_float(raw)
    assert result.value == expected and not result.failed
    assert isinstance(result.value, float)
    assert rules(result)[-1] == last_rule
    assert result.steps[-1].after == expected


def test_indian_and_western_grouping_agree():
    assert coerce_float("1,23,456.50").value == coerce_float("123,456.50").value == 123456.50


def test_currency_is_its_own_step_with_from_and_to():
    result = coerce_float("₹1,23,456.50")
    assert [(s.rule, s.before, s.after) for s in result.steps] == [
        ("number_currency_stripped", "₹1,23,456.50", "1,23,456.50"),
        ("number_grouping_removed", "1,23,456.50", 123456.5),
    ]


@pytest.mark.parametrize("raw", ["-", "NA", "N/A", "n/a", "null", "NULL", "", "   "])
def test_number_null_markers_become_none_not_zero(raw):
    result = coerce_float(raw)
    assert result.value is None and not result.failed
    assert rules(result)[-1] == "null_marker"


@pytest.mark.parametrize(
    "raw",
    [
        "abc", "12abc", "1,2,3", "12,34", "1,2345", "1,234,56",   # malformed grouping: refused, not repaired
        "12,50",            # could be a decimal comma — ambiguous, so refused
        "1.234,50",         # European format: refused
        "12%",              # percent might mean 12 or 0.12
        "1e5", "0x10", "NaN", "inf", "--5", "5.", ".5", "1 000", "Rs", "₹", "(500)", "--",
        True, [], {}, "1,500 per quintal",   # unit not declared safe
    ],
)
def test_uncoercible_numbers_fail_and_are_never_zero(raw):
    result = coerce_float(raw)
    assert result.failed and result.value is None
    assert result.issue.rule == "number_unparseable"
    assert result.steps == ()


@pytest.mark.parametrize("raw", [float("nan"), float("inf")])
def test_non_finite_floats_fail(raw):
    assert coerce_float(raw).failed


def test_json_numbers_pass_through_without_a_fix():
    for raw, expected in [(1500, 1500.0), (12.5, 12.5)]:
        result = coerce_float(raw)
        assert result.value == expected and isinstance(result.value, float) and result.steps == ()
    assert coerce_float(None).value is None and coerce_float(None).steps == ()


def test_units_are_stripped_only_when_the_caller_declares_them():
    assert coerce_float("1,500/quintal").failed
    result = coerce_float("1,500 /quintal", strip_suffixes=("/quintal",))
    assert result.value == 1500.0
    assert rules(result) == ["number_unit_stripped", "number_grouping_removed"]
    # case-insensitive, longest suffix wins, a bare unit is not a number
    assert coerce_float("90 KG", strip_suffixes=("kg", "g")).value == 90.0
    assert coerce_float("kg", strip_suffixes=("kg",)).failed


def test_currency_stripping_can_be_turned_off():
    assert coerce_float("₹500", strip_prefixes=()).failed
    assert coerce_float("-500", strip_prefixes=()).value == -500.0


def test_range_limits_fail_instead_of_clamping():
    assert coerce_float("-50", min_value=0).issue.rule == "number_out_of_range"
    assert coerce_float("-50", min_value=0).value is None
    assert coerce_float(99.0, max_value=50).issue.rule == "number_out_of_range"
    assert coerce_float("0", min_value=0).value == 0.0   # a real zero is data
    assert coerce_float("50", max_value=50).value == 50.0


def test_integer_coercer():
    assert coerce_int("1,23,456").value == 123456 and isinstance(coerce_int("1,23,456").value, int)
    assert coerce_int("12.0").value == 12
    assert coerce_int("12.5").issue.rule == "number_not_integer"
    assert coerce_int(12.5).issue.rule == "number_not_integer"
    assert coerce_int(7).value == 7 and coerce_int(7).steps == ()
    assert coerce_int("NA").value is None
    assert coerce_int("x").issue.rule == "number_unparseable"
    assert coerce_int("₹5").failed                      # currency is not stripped unless asked
    assert coerce_int("₹5", strip_prefixes=("₹",)).value == 5
    assert coerce_int("-3", min_value=0).issue.rule == "number_out_of_range"


# --- strings -------------------------------------------------------------------

def test_string_trim_and_collapse_report_each_rule():
    result = coerce_string("  Small \t  Green\xa0 ")
    assert result.value == "Small Green"
    assert [(s.rule, s.before, s.after) for s in result.steps] == [
        ("string_trimmed", "  Small \t  Green\xa0 ", "Small \t  Green"),
        ("string_whitespace_collapsed", "Small \t  Green", "Small Green"),
    ]


def test_clean_string_is_untouched_and_unrecorded():
    result = coerce_string("Aliganj")
    assert result.value == "Aliganj" and result.steps == ()


def test_string_empty_like_only_becomes_none_when_the_contract_says_so():
    assert coerce_string("").value == ""
    assert coerce_string("NA").value == "NA"           # could be a real value
    for raw in ("", "NA", "N/A", "null", "-", "  "):
        result = coerce_string(raw, empty_like_to_none=True)
        assert result.value is None and rules(result)[-1] == "null_marker"
    assert coerce_string("Nainital", empty_like_to_none=True).value == "Nainital"
    assert coerce_string(None, empty_like_to_none=True).steps == ()


def test_string_from_number_and_unsupported_types():
    assert coerce_string(42).value == "42" and rules(coerce_string(42)) == ["string_from_number"]
    for bad in (1.5, True, ["a"], {"a": 1}):
        result = coerce_string(bad)
        assert result.failed and result.value is None and result.issue.rule == "string_unexpected_type"


# --- identifiers / pincode -----------------------------------------------------

def test_identifiers_stay_strings_and_keep_leading_zeros():
    result = coerce_identifier("007")
    assert result.value == "007" and isinstance(result.value, str) and result.steps == ()
    assert coerce_identifier("00123 ").value == "00123"
    assert coerce_identifier("A-0042").value == "A-0042"


def test_identifier_from_int_is_text_and_lost_zeros_are_not_restored():
    result = coerce_identifier(123)
    assert result.value == "123" and rules(result) == ["identifier_from_number"]
    assert coerce_identifier(7).value == "7"           # no zero-padding guess


def test_identifier_float_suffix_and_null_markers():
    result = coerce_identifier("110001.0")
    assert result.value == "110001" and rules(result) == ["identifier_float_suffix_removed"]
    assert coerce_identifier("12.5").value == "12.5"   # a real decimal is left alone
    for raw in ("", "NA", "-", "null"):
        assert coerce_identifier(raw).value is None
    assert coerce_identifier(None).steps == ()


def test_identifier_pattern_refuses_rather_than_repairs():
    import re

    assert coerce_identifier("AB12", pattern=re.compile(r"[A-Z]{2}\d{2}")).value == "AB12"
    result = coerce_identifier("ab12", pattern=r"[A-Z]{2}\d{2}")
    assert result.failed and result.value is None and result.issue.rule == "identifier_invalid"
    assert coerce_identifier(1.5).failed and coerce_identifier(True).failed


@pytest.mark.parametrize("raw", ["226001", " 110001 ", "781001", 560001, "400001.0"])
def test_good_pincodes_are_strings(raw):
    result = coerce_pincode(raw)
    assert isinstance(result.value, str) and len(result.value) == 6 and not result.failed


@pytest.mark.parametrize("raw", ["22600", "2260011", "011001", "000000", "12345A", "110 001", "11000.5", 11000, 1.0])
def test_bad_pincodes_fail_and_are_not_padded_or_truncated(raw):
    result = coerce_pincode(raw)
    assert result.failed and result.value is None and result.issue.rule == "identifier_invalid"


def test_pincode_null_markers():
    for raw in ("NA", "", "-"):
        result = coerce_pincode(raw)
        assert result.value is None and not result.failed


# --- housekeeping --------------------------------------------------------------

def test_coercers_are_pure():
    assert coerce_float("1,23,456.50") == coerce_float("1,23,456.50")
    assert coerce_date("05/01/2024") == coerce_date("05/01/2024")


def test_every_rule_a_coercer_can_emit_has_a_label():
    import re as _re
    from pathlib import Path

    import bharatdata.clean as pkg

    source = "".join(p.read_text(encoding="utf-8") for p in Path(pkg.__file__).parent.rglob("*.py"))
    step_rules = set(_re.findall(r'Step\(\s*"([a-z_]+)"', source))
    issue_rules = set(_re.findall(r'(?:fail|Issue)\(\s*(?:f?")([a-z_]+)"', source)) - {"{what}_unknown"}
    assert step_rules and issue_rules
    assert step_rules <= set(RULES), step_rules - set(RULES)
    assert {r for r in issue_rules if not r.startswith("{")} <= set(ISSUE_RULES)
