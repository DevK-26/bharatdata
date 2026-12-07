"""Golden tests: raw fixture in -> expected cleaned records AND expected fix list out, asserted exactly.

No connector ships without one (CLAUDE.md). The expected_*.json files were written by hand
from the raw fixture, not dumped from the code's output.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import bharatdata.clean.coercers as coercers_module
from bharatdata.clean import UnrecordedChange, clean_dataset, registered_slugs
from bharatdata.clean.connectors import daily_mandi_prices_agmarknet as mandi_module
from bharatdata.clean.connectors import realtime_aqi_by_station as aqi_module
from bharatdata.clean.types import Coerced, Step
from bharatdata.registry import load_registry
from clean_audit import audit
from conftest import REPO_ROOT

GOLDEN = Path(__file__).parent / "golden"
SLUGS = ["daily-mandi-prices-agmarknet", "pincode-directory", "realtime-aqi-by-station"]
AQI = "realtime-aqi-by-station"


def load(slug):
    folder = GOLDEN / slug
    raw = json.loads((folder / "raw.json").read_text(encoding="utf-8"))
    clean = json.loads((folder / "expected_clean.json").read_text(encoding="utf-8"))
    fixes = json.loads((folder / "expected_fixes.json").read_text(encoding="utf-8"))
    return raw, clean, fixes


def fix_dicts(rows):
    return [dict(zip(("record", "field", "rule", "before", "after"), r)) for r in rows]


def issue_dicts(rows):
    return [dict(zip(("record", "field", "rule", "value", "reason"), r)) for r in rows]


def test_every_registered_connector_has_a_golden_test_and_a_registry_entry():
    registry = load_registry()
    for slug in registered_slugs():
        assert slug in registry, f"{slug}: connector without registry/{slug}.yaml"
        for name in ("raw.json", "expected_clean.json", "expected_fixes.json"):
            assert (GOLDEN / slug / name).is_file(), f"{slug}: no golden file {name}"
        assert slug in SLUGS, f"{slug}: has fixtures but is not exercised by test_golden.py"
    assert set(SLUGS) <= set(registered_slugs())


@pytest.mark.parametrize("slug", SLUGS)
def test_golden_cleaned_records_match_exactly(slug):
    raw, expected_clean, _ = load(slug)
    result = clean_dataset(slug, raw)
    assert result.records == expected_clean
    # Types matter, not just equality: 1500 == 1500.0 in Python, a golden must not hide that.
    assert [{k: type(v).__name__ for k, v in r.items()} for r in result.records] == [
        {k: type(v).__name__ for k, v in r.items()} for r in expected_clean
    ]


@pytest.mark.parametrize("slug", SLUGS)
def test_golden_fix_list_matches_exactly(slug):
    raw, _, expected = load(slug)
    report = clean_dataset(slug, raw).fixes
    assert report.records_in == expected["records_in"] and report.records_out == expected["records_out"]
    assert [vars(f) for f in report.fixes] == fix_dicts(expected["fixes"])
    assert report.counts == expected["counts"]
    assert [vars(i) for i in report.issues] == issue_dicts(expected["issues"])
    assert report.issue_counts == expected["issue_counts"]
    assert report.dropped_fields == expected["dropped_fields"]
    assert report.entries_truncated is expected["entries_truncated"]
    assert sum(report.counts.values()) == len(expected["fixes"])


@pytest.mark.parametrize("slug", SLUGS)
def test_fix_report_accounts_for_every_change_exactly(slug):
    """The mutation-style invariant: the fix list is exactly the set of changes that happened."""
    raw, _, _ = load(slug)
    result = clean_dataset(slug, raw)
    columns = list(load_registry()[slug].expected_schema)
    assert audit(raw["records"], result.records, result.fixes, columns) == []


@pytest.mark.parametrize("slug", SLUGS)
def test_audit_catches_a_report_that_lost_a_fix(slug):
    raw, _, _ = load(slug)
    result = clean_dataset(slug, raw)
    columns = list(load_registry()[slug].expected_schema)
    report = result.fixes
    assert audit(raw["records"], result.records, report, columns) == []

    dropped = report.fixes.pop(0)                    # a coercer "stopped recording" one fix
    problems = audit(raw["records"], result.records, report, columns)
    assert problems, "the audit must notice a missing fix entry"
    report.fixes.insert(0, dropped)

    report.counts[dropped.rule] -= 1                 # or the counter drifted from the entries
    assert any("fix counts" in p for p in audit(raw["records"], result.records, report, columns))
    report.counts[dropped.rule] += 1
    assert audit(raw["records"], result.records, report, columns) == []


def test_a_coercer_that_stops_recording_a_fix_breaks_the_run(monkeypatch):
    """Mutation: make the date coercer change values silently. The run must fail loudly."""
    real = coercers_module.coerce_date

    def silent(value, **kw):
        result = real(value, **kw)
        return Coerced(result.value, (), result.issue)   # same value, no steps recorded

    monkeypatch.setattr(mandi_module, "coerce_date", silent)
    raw, _, _ = load("daily-mandi-prices-agmarknet")
    with pytest.raises(UnrecordedChange, match="arrival_date"):
        clean_dataset("daily-mandi-prices-agmarknet", raw)


def test_whitespace_steps_cannot_be_dropped_either(monkeypatch):
    real = coercers_module._tidy
    monkeypatch.setattr(coercers_module, "_tidy", lambda text: (real(text)[0], []))
    raw, _, _ = load("daily-mandi-prices-agmarknet")
    with pytest.raises(UnrecordedChange):
        clean_dataset("daily-mandi-prices-agmarknet", raw)


def test_a_guessing_normaliser_would_be_caught_by_the_golden(monkeypatch):
    """Mutation: a state normaliser that "helpfully" fixes the typo 'Maharastra' must fail the golden."""
    real = mandi_module.normalise_state

    def guessing(value):
        if value == "Maharastra":  # records its step honestly, so only the golden can object
            return Coerced("Maharashtra", (Step("state_spelling_corrected", value, "Maharashtra"),))
        return real(value)

    monkeypatch.setattr(mandi_module, "normalise_state", guessing)
    raw, expected_clean, expected = load("daily-mandi-prices-agmarknet")
    result = clean_dataset("daily-mandi-prices-agmarknet", raw)
    assert result.records != expected_clean
    assert [vars(i) for i in result.fixes.issues] != issue_dicts(expected["issues"])


# --- hand-checked behaviour that the golden files pin down ----------------------

def test_mandi_golden_never_guesses():
    raw, expected_clean, _ = load("daily-mandi-prices-agmarknet")
    out = clean_dataset("daily-mandi-prices-agmarknet", raw).records
    assert out[4]["arrival_date"] is None          # 01/13/2024: not swapped to 13 Jan
    assert out[5]["state"] == "Maharastra"         # unknown state kept as received
    assert out[5]["min_price"] is None and out[5]["modal_price"] is None  # never 0
    assert out[6]["max_price"] == 123456.5         # Indian grouping


def test_aqi_golden_never_guesses():
    raw, _, _ = load(AQI)
    out = clean_dataset(AQI, raw).records
    assert [r["last_update"] for r in out[6:10]] == [None] * 4   # 31-02, hour 25, date-only, "... IST": all refused
    assert out[6]["pollutant_min"] is None                       # "-5": refused, not clamped to 0 or flipped to 5
    assert out[6]["pollutant_max"] is None                       # "12,34" is not read as 12.34
    assert out[6]["aqi"] is None                                 # 612 is outside 0-500: not clamped to 500
    assert out[1]["pollutant_min"] is None and out[1]["aqi"] is None   # "NA" is missing, never 0
    assert (out[5]["state"], out[5]["pollutant_id"], out[5]["aqi_category"]) == ("Maharastra", "PM1", "Hazardous")
    assert out[7]["aqi_category"] is None                        # absent: NOT derived from aqi 41 ("Good")
    assert out[5]["aqi"] == 487 and out[5]["aqi_category"] == "Hazardous"   # a category is not "corrected" to the number
    assert out[9]["city"] is None and out[9]["station"] is None  # blank text is missing, not ""
    assert out[2]["pollutant_max"] == 1023.5                     # grouping removed
    assert out[4]["last_update"] == "2026-12-07T22:00:00"        # 10 PM is 22:00, no zone attached


def test_aqi_golden_json_numbers_pass_through_without_a_fix_entry():
    raw, _, _ = load(AQI)
    report = clean_dataset(AQI, raw).fixes
    cells = {(f.record, f.field) for f in report.fixes}
    assert not {(10, "pollutant_min"), (10, "pollutant_max"), (10, "pollutant_avg"), (10, "aqi")} & cells
    assert report.dropped_fields == {"pollutant_unit": 1}


def test_a_datetime_coercer_that_stops_recording_a_fix_breaks_the_run(monkeypatch):
    real = aqi_module.coerce_datetime

    def silent(value, **kw):
        result = real(value, **kw)
        return Coerced(result.value, (), result.issue)           # same value, no steps recorded

    monkeypatch.setattr(aqi_module, "coerce_datetime", silent)
    raw, _, _ = load(AQI)
    with pytest.raises(UnrecordedChange, match="last_update"):
        clean_dataset(AQI, raw)


def test_a_guessing_pollutant_normaliser_would_be_caught_by_the_golden(monkeypatch):
    """Mutation: "helpfully" read the unlisted 'PM1' as PM2.5 (and say so honestly) -> the golden must object."""
    real = aqi_module.normalise_pollutant

    def guessing(value):
        if value == "PM1":
            return Coerced("PM2.5", (Step("pollutant_name_normalised", value, "PM2.5"),))
        return real(value)

    monkeypatch.setattr(aqi_module, "normalise_pollutant", guessing)
    raw, expected_clean, expected = load(AQI)
    result = clean_dataset(AQI, raw)
    assert result.records != expected_clean
    assert [vars(i) for i in result.fixes.issues] != issue_dicts(expected["issues"])


def test_pincode_golden_keeps_identifiers_as_strings():
    raw, _, _ = load("pincode-directory")
    out = clean_dataset("pincode-directory", raw).records
    assert all(r["pincode"] is None or isinstance(r["pincode"], str) for r in out)
    assert out[1]["pincode"] == "110001"          # arrived as the JSON number 110001
    assert out[4]["pincode"] is None              # "011001": not zero-stripped, not repaired
    assert out[7]["pincode"] is None              # "22600": not zero-padded


# --- quality report attached to the result ---------------------------------------

def _issue_summary(quality):
    return {c["name"]: [(i["code"], i["count"]) for i in c["issues"]] for c in quality["columns"]}


def test_mandi_quality_report_matches_a_hand_calculation():
    # 8 rows x 10 columns = 80 cells; 10 are missing (12.5%). Penalty min(12.5*1.5, 25) = 18.75.
    # Row 7 repeats row 0: 1 duplicate of 8 = 12.5%; penalty min(12.5*2, 20) = 20.
    # No constant/empty columns. 100 - 18.75 - 20 = 61.25 -> 61.
    raw, _, _ = load("daily-mandi-prices-agmarknet")
    q = clean_dataset("daily-mandi-prices-agmarknet", raw).quality
    assert (q["score"], q["rows"], q["cols"], q["missing_pct"], q["duplicate_rows"]) == (61, 8, 10, 12.5, 1)
    assert q["reasons"] == ["missing values: 12.5% of cells (-19)", "duplicate rows: 12.5% (-20)"]
    assert _issue_summary(q) == {
        "state": [("state_unknown", 1)],
        "district": [("district_unknown", 1)],
        "market": [],
        "commodity": [],
        "variety": [("missing_values", 1)],
        "grade": [("missing_values", 2), ("missing_field", 1)],
        "arrival_date": [("missing_values", 2), ("date_invalid", 1), ("date_unparseable", 1)],
        "min_price": [("missing_values", 1), ("number_unparseable", 1)],
        "max_price": [("missing_values", 2), ("number_unparseable", 1)],
        "modal_price": [("missing_values", 2), ("number_out_of_range", 1)],
    }


def test_pincode_quality_report_matches_a_hand_calculation():
    # 8 rows x 11 columns = 88 cells; 8 missing = 9.09%. Penalty 9.09*1.5 = 13.64. No duplicates,
    # no constant columns. 100 - 13.64 = 86.36 -> 86.
    raw, _, _ = load("pincode-directory")
    q = clean_dataset("pincode-directory", raw).quality
    assert (q["score"], q["rows"], q["cols"], q["missing_pct"], q["duplicate_rows"]) == (86, 8, 11, 9.09, 0)
    assert q["reasons"] == ["missing values: 9.09% of cells (-14)"]
    summary = _issue_summary(q)
    assert summary["pincode"] == [("missing_values", 2), ("identifier_invalid", 2)]
    assert summary["latitude"] == [("missing_values", 3), ("number_out_of_range", 1), ("number_unparseable", 1)]
    assert summary["longitude"] == [("missing_values", 2), ("number_out_of_range", 1)]
    assert summary["district"] == [("district_unknown", 5)]


def test_aqi_quality_report_matches_a_hand_calculation():
    # 11 rows x 11 columns = 121 cells; 15 are missing (12.4%): NA x5 in row 1, row 6 x4 (date-time, min, max, aqi),
    # row 7 x2 (date-time, absent category), row 8 x1 (date-time), row 9 x3 (city, station, date-time).
    # Penalty min(12.4 * 1.5, 25) = 18.6. No duplicate rows. `country` is "India" in every row: one
    # constant column, -4. 100 - 18.6 - 4 = 77.4 -> 77.
    raw, _, _ = load(AQI)
    q = clean_dataset(AQI, raw).quality
    assert (q["score"], q["rows"], q["cols"], q["missing_pct"], q["duplicate_rows"]) == (77, 11, 11, 12.4, 0)
    assert q["reasons"] == ["missing values: 12.4% of cells (-19)", "constant/empty columns: country (-4)"]
    assert _issue_summary(q) == {
        "country": [("constant_column", 11)],
        "state": [("state_unknown", 1)],
        "city": [("missing_values", 1)],
        "station": [("missing_values", 1)],
        "last_update": [("missing_values", 4), ("datetime_invalid", 2), ("datetime_unparseable", 2)],
        "pollutant_id": [("pollutant_unknown", 1)],
        "pollutant_min": [("missing_values", 2), ("number_out_of_range", 1)],
        "pollutant_max": [("missing_values", 2), ("number_unparseable", 1)],
        "pollutant_avg": [("missing_values", 1)],
        "aqi": [("missing_values", 2), ("number_out_of_range", 1)],
        "aqi_category": [("missing_values", 2), ("aqi_category_unknown", 1), ("missing_field", 1)],
    }


def test_pincode_column_is_profiled_as_an_identifier_not_a_number():
    raw, _, _ = load("pincode-directory")
    pin = next(c for c in clean_dataset("pincode-directory", raw).quality["columns"] if c["name"] == "pincode")
    assert pin["type"] == "id" and "mean" not in pin and "max" not in pin


def test_result_is_json_serialisable():
    raw, _, _ = load("pincode-directory")
    json.dumps(clean_dataset("pincode-directory", raw).to_dict())


def test_golden_run_is_deterministic():
    raw, _, _ = load("daily-mandi-prices-agmarknet")
    a = clean_dataset("daily-mandi-prices-agmarknet", raw).to_dict()
    b = clean_dataset("daily-mandi-prices-agmarknet", raw).to_dict()
    assert a == b


def test_clean_does_not_mutate_the_raw_input():
    raw, _, _ = load("daily-mandi-prices-agmarknet")
    before = json.dumps(raw, sort_keys=True)
    clean_dataset("daily-mandi-prices-agmarknet", raw)
    assert json.dumps(raw, sort_keys=True) == before


def test_golden_fixture_dir_is_inside_the_repo():
    assert GOLDEN.is_relative_to(REPO_ROOT)
