"""realtime-aqi-by-station connector: the pollutant and AQI-category normalisers and the bounds it enforces.

The golden test (test_golden.py) pins the whole record-level behaviour; these pin each rule on its own.
"""

from __future__ import annotations

import json

import pytest

from bharatdata.clean import clean_dataset
from bharatdata.clean.connectors import realtime_aqi_by_station as aqi
from bharatdata.clean.types import ISSUE_RULES, RULES
from bharatdata.registry import load_registry

SLUG = "realtime-aqi-by-station"


def rules(result):
    return [s.rule for s in result.steps]


# --- pollutant names -----------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("pm2.5", "PM2.5"), ("PM 2.5", "PM2.5"), ("pm25", "PM2.5"), ("PM2_5", "PM2.5"), ("Pm-2.5", "PM2.5"),
        ("pm10", "PM10"), ("Pm 10", "PM10"), ("PM-10", "PM10"),
        ("no2", "NO2"), ("NO 2", "NO2"), ("Nitrogen Dioxide", "NO2"),
        ("so2", "SO2"), ("Sulphur Dioxide", "SO2"), ("sulfur dioxide", "SO2"),
        ("co", "CO"), ("Carbon Monoxide", "CO"),
        ("ozone", "OZONE"), ("Ozone", "OZONE"), ("O3", "OZONE"),
        ("nh3", "NH3"), ("Ammonia", "NH3"),
    ],
)
def test_pollutant_spellings_map_to_one_standard_id_and_say_so(raw, canonical):
    result = aqi.normalise_pollutant(raw)
    assert result.value == canonical and not result.failed
    assert [(s.rule, s.before, s.after) for s in result.steps] == [("pollutant_name_normalised", raw, canonical)]


@pytest.mark.parametrize("canonical", ["PM2.5", "PM10", "NO2", "SO2", "CO", "OZONE", "NH3"])
def test_a_standard_pollutant_id_is_left_alone_without_a_fix_entry(canonical):
    result = aqi.normalise_pollutant(canonical)
    assert result.value == canonical and result.steps == () and not result.failed


def test_whitespace_around_a_standard_id_is_a_trim_not_a_rename():
    result = aqi.normalise_pollutant("  PM10 ")
    assert result.value == "PM10" and rules(result) == ["string_trimmed"]


@pytest.mark.parametrize("raw", ["PM1", "TSP", "PM 2.50", "nitrogen", "O2", "Lead"])
def test_unlisted_pollutants_are_kept_as_received_and_flagged_never_guessed(raw):
    result = aqi.normalise_pollutant(raw)
    assert result.value == raw and result.steps == ()
    assert result.issue.rule == "pollutant_unknown" and raw in result.issue.reason


@pytest.mark.parametrize("raw", ["NA", "n/a", "", "-", "null"])
def test_pollutant_null_markers_are_missing_not_unknown(raw):
    result = aqi.normalise_pollutant(raw)
    assert result.value is None and not result.failed and rules(result)[-1] == "null_marker"


def test_pollutant_none_and_non_text():
    assert aqi.normalise_pollutant(None).value is None and aqi.normalise_pollutant(None).steps == ()
    for bad in (25, 2.5, True, ["PM10"]):
        result = aqi.normalise_pollutant(bad)
        assert result.value is None and result.issue.rule == "pollutant_unknown"
        assert "expected text" in result.issue.reason


# --- AQI categories ------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("good", "Good"), ("GOOD", "Good"),
        ("satisfactory", "Satisfactory"), ("SATISFACTORY", "Satisfactory"),
        ("moderate", "Moderate"), ("Moderately Polluted", "Moderate"),
        ("poor", "Poor"), ("POOR", "Poor"),
        ("very poor", "Very Poor"), ("VERY POOR", "Very Poor"), ("Very_Poor", "Very Poor"), ("verypoor", "Very Poor"),
        ("severe", "Severe"),
    ],
)
def test_category_spellings_map_to_the_cpcb_names(raw, canonical):
    result = aqi.normalise_aqi_category(raw)
    assert result.value == canonical and not result.failed
    assert [(s.rule, s.before, s.after) for s in result.steps] == [("aqi_category_normalised", raw, canonical)]


@pytest.mark.parametrize("canonical", ["Good", "Satisfactory", "Moderate", "Poor", "Very Poor", "Severe"])
def test_a_cpcb_category_is_left_alone(canonical):
    result = aqi.normalise_aqi_category(canonical)
    assert result.value == canonical and result.steps == ()


@pytest.mark.parametrize("raw", ["Hazardous", "Unhealthy", "Very Good", "Moderately", "Poor+"])
def test_unlisted_categories_are_kept_and_flagged(raw):
    result = aqi.normalise_aqi_category(raw)
    assert result.value == raw and result.issue.rule == "aqi_category_unknown"


def test_category_null_marker_and_none():
    assert aqi.normalise_aqi_category("NA").value is None and not aqi.normalise_aqi_category("NA").failed
    assert aqi.normalise_aqi_category(None).steps == ()


def test_the_lookup_tables_cannot_hide_an_alias_that_means_two_things():
    with pytest.raises(ValueError, match="maps to two different names"):
        aqi._index({"A": ("shared",), "B": ("shared",)})
    # the real tables load (this module imported) and every canonical name resolves to itself
    assert all(aqi._POLLUTANT_INDEX[aqi._key(name)] == name for name in aqi.POLLUTANTS)
    assert all(aqi._CATEGORY_INDEX[aqi._key(name)] == name for name in aqi.AQI_CATEGORIES)


# --- numbers: concentration and AQI --------------------------------------------

@pytest.mark.parametrize(
    ("raw", "value", "rule"),
    [
        ("180", 180.0, "number_type_coerced"),
        ("0.4", 0.4, "number_type_coerced"),
        ("1,023.5", 1023.5, "number_grouping_removed"),     # Western grouping
        ("1,02,345", 102345.0, "number_grouping_removed"),  # Indian (lakh) grouping
        ("0", 0.0, "number_type_coerced"),                  # zero is a real reading, not "missing"
    ],
)
def test_concentrations_read_grouped_and_plain_numbers(raw, value, rule):
    result = aqi._concentration(raw)
    assert result.value == value and isinstance(result.value, float) and rules(result) == [rule]


@pytest.mark.parametrize("raw", ["NA", "N/A", "-", "", "null"])
def test_concentration_na_is_missing_never_zero(raw):
    result = aqi._concentration(raw)
    assert result.value is None and not result.failed


@pytest.mark.parametrize("raw", ["-5", "-0.1"])
def test_negative_concentrations_are_refused_not_clamped(raw):
    result = aqi._concentration(raw)
    assert result.value is None and result.issue.rule == "number_out_of_range"


@pytest.mark.parametrize("raw", ["12,34", "abc", "1.2.3", "12%", "1e5"])
def test_unreadable_concentrations_fail_and_are_never_zero(raw):
    result = aqi._concentration(raw)
    assert result.value is None and result.issue.rule == "number_unparseable"


@pytest.mark.parametrize(("raw", "value"), [("0", 0), ("310", 310), ("500", 500), ("310.0", 310), (87, 87), (87.0, 87)])
def test_aqi_accepts_the_0_to_500_scale(raw, value):
    result = aqi._aqi(raw)
    assert result.value == value and type(result.value) is int and not result.failed


@pytest.mark.parametrize(("raw", "rule"), [("501", "number_out_of_range"), ("612", "number_out_of_range"),
                                           ("-1", "number_out_of_range"), ("310.5", "number_not_integer"),
                                           ("high", "number_unparseable"), (310.5, "number_not_integer")])
def test_aqi_outside_the_scale_or_fractional_is_refused_not_clamped_or_rounded(raw, rule):
    result = aqi._aqi(raw)
    assert result.value is None and result.issue.rule == rule


# --- the connector against the registry ----------------------------------------

def test_every_rule_the_connector_can_emit_is_labelled():
    assert {"pollutant_name_normalised", "aqi_category_normalised", "datetime_to_iso"} <= set(RULES)
    assert {"pollutant_unknown", "aqi_category_unknown", "datetime_unparseable", "datetime_invalid"} <= set(ISSUE_RULES)


def test_connector_columns_and_registry_schema_agree():
    entry = load_registry()[SLUG]
    assert list(entry.expected_schema) == [
        "country", "state", "city", "station", "last_update", "pollutant_id",
        "pollutant_min", "pollutant_max", "pollutant_avg", "aqi", "aqi_category",
    ]
    assert entry.expected_schema["last_update"] == "datetime" and entry.expected_schema["aqi"] == "integer"
    result = clean_dataset(SLUG, {"records": [{}]})  # an empty source record: every column is a visible issue
    assert list(result.records[0]) == list(entry.expected_schema)
    assert result.fixes.issue_counts == {"missing_field": len(entry.expected_schema)}
    assert all(v is None for v in result.records[0].values())


def test_a_renamed_source_key_is_a_missing_field_issue_not_a_silent_null():
    record = {"country": "India", "state": "Delhi", "city": "Delhi", "station": "S", "last_updated": "07-12-2026 10:00",
              "pollutant_id": "PM10", "pollutant_min": "1", "pollutant_max": "2", "pollutant_avg": "1", "aqi": "50",
              "aqi_category": "Good"}
    result = clean_dataset(SLUG, {"records": [record]})
    assert result.fixes.issue_counts == {"missing_field": 1}
    assert result.fixes.issues[0].field == "last_update" and result.records[0]["last_update"] is None
    assert result.fixes.dropped_fields == {"last_updated": 1}


def test_clean_does_not_mutate_its_input():
    record = {"state": " up ", "city": " X ", "last_update": "07-12-2026 10:00", "pollutant_id": "pm 10",
              "pollutant_min": "1,023", "aqi": "50", "aqi_category": "good"}
    before = json.dumps(record, sort_keys=True)
    clean_dataset(SLUG, {"records": [record]})
    assert json.dumps(record, sort_keys=True) == before
