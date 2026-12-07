"""The CSV Doctor-derived quality scorer: ported rules keep their behaviour, additions are tested."""

from __future__ import annotations

import pandas as pd

from bharatdata.clean.quality import (
    assess_quality,
    classify_column,
    health_score,
    infer_types,
    profile_dataframe,
    records_to_frame,
)


def frame(**columns):
    return pd.DataFrame(columns, dtype=str)


# --- ported rules (same behaviour as csv-doctor's tests/test_profile.py) ----------

def test_type_inference_rules():
    df = frame(
        order_id=["A1", "A2", "A3", "A4"],
        amount=["10", "20", "30", "40"],
        when=["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"],
        region=["N", "S", "N", "S"],
        notes=["x", "x", "x", "x"],
        gap=["", "", "", ""],
    )
    types = infer_types(df)
    assert types["order_id"] == "id"        # ID-named columns never become numbers
    assert types["amount"] == "numeric"
    assert types["when"] == "datetime"
    assert types["region"] == "categorical"
    assert types["notes"] == "constant"
    assert types["gap"] == "empty"


def test_classify_column_boolean_and_text():
    s = pd.Series(["yes", "no", "yes"])
    assert classify_column("flag", 3, 2, {"yes", "no"}, s) == "boolean"
    many = pd.Series([f"value number {i}" for i in range(60)])
    assert classify_column("blurb", 60, 60, None, many) == "text"


def test_profile_counts_missing_and_duplicates():
    df = frame(a=["1", "1", "2", ""], b=["x", "x", "y", "z"])
    prof = profile_dataframe(df)
    assert prof["rows"] == 4 and prof["cols"] == 2
    assert prof["duplicate_rows"] == 1 and prof["duplicate_pct"] == 25.0
    assert prof["missing_pct"] == 12.5


def test_health_score_exact_deductions():
    # missing 12.5% -> -18.75 ; duplicates 25% -> -20 (cap) ; no dead columns. 100-18.75-20 = 61.25 -> 61
    prof = profile_dataframe(frame(a=["1", "1", "2", ""], b=["x", "x", "y", "z"]))
    score, reasons = health_score(prof)
    assert score == 61
    assert reasons == ["missing values: 12.5% of cells (-19)", "duplicate rows: 25.0% (-20)"]


def test_health_score_rewards_clean_and_punishes_dead_columns():
    clean = profile_dataframe(frame(a=["1", "2", "3", "4"], b=["x", "y", "x", "y"]))
    assert health_score(clean) == (100, [])
    dead = profile_dataframe(frame(a=["1", "2", "3", "4"], b=["k", "k", "k", "k"], c=["", "", "", ""]))
    score, reasons = health_score(dead)
    # missing 4/12 cells = 33.33% -> -25 (cap); two dead columns -> -8; no duplicates. 100-25-8 = 67
    assert score == 67
    assert reasons == ["missing values: 33.33% of cells (-25)", "constant/empty columns: b, c (-8)"]


def test_health_score_is_deterministic_and_floored_at_zero():
    prof = {"rows": 1, "cols": 1, "missing_pct": 100.0, "duplicate_pct": 100.0,
            "columns": [{"name": "price", "type": "text", "unique": 1}] * 9}
    assert health_score(prof) == health_score(prof)
    # missing -25 (cap), duplicates -20 (cap), nine price-named text columns -15 (cap); no dead columns
    assert health_score(prof)[0] == 100 - 25 - 20 - 15
    dead = {"rows": 1, "cols": 9, "missing_pct": 0.0, "duplicate_pct": 0.0,
            "columns": [{"name": f"c{i}", "type": "constant", "unique": 1} for i in range(9)]}
    assert health_score(dead)[0] == 100 - 12         # dead-column penalty is capped at 12
    worst = {**prof, "columns": prof["columns"] + dead["columns"]}
    assert health_score(worst)[0] == 100 - 25 - 20 - 15 - 12 == 28
    assert health_score({**worst, "missing_pct": 100.0, "duplicate_pct": 100.0})[0] >= 0


# --- BharatData additions --------------------------------------------------------

def test_none_becomes_a_blank_cell_and_bool_is_lowercase_text():
    df = records_to_frame([{"a": None, "b": True, "c": 1.5}, {"a": "x", "b": False, "c": None}], ["a", "b", "c"])
    assert df.to_dict("list") == {"a": ["", "x"], "b": ["true", "false"], "c": ["1.5", ""]}


def test_declared_string_column_that_looks_numeric_is_an_identifier():
    records = [{"pin": str(110000 + (i % 7)), "n": float(i % 5)} for i in range(25)]
    declared = assess_quality(records, {"pin": "string", "n": "float"})
    pin = next(c for c in declared["columns"] if c["name"] == "pin")
    assert pin["type"] == "id" and "mean" not in pin
    # a declared-float column keeps its numeric statistics
    n = next(c for c in declared["columns"] if c["name"] == "n")
    assert n["type"] == "numeric" and n["mean"] == 2.0 and n["max"] == 4.0


def test_pincode_with_repeats_would_be_numeric_without_the_declared_type():
    records = [{"pin": str(110000 + (i % 3))} for i in range(12)]
    assert next(c for c in assess_quality(records, {"pin": "float"})["columns"])["type"] == "numeric"
    out = next(c for c in assess_quality(records, {"pin": "string"})["columns"])
    assert out["type"] == "id" and "mean" not in out


def test_no_records_gives_no_score_not_a_perfect_one():
    q = assess_quality([], {"a": "string"})
    assert q["score"] is None and q["rows"] == 0 and q["reasons"] == ["no records to score"]


def test_column_issues_combine_profile_findings_and_cleaning_issues():
    records = [{"a": 1.0, "b": None, "c": "k", "d": -2.0}, {"a": 2.0, "b": None, "c": "k", "d": 3.0},
               {"a": 3.0, "b": None, "c": "k", "d": 4.0}, {"a": None, "b": None, "c": "k", "d": 5.0}]
    schema = {"a": "float", "b": "string", "c": "string", "d": "float"}
    q = assess_quality(records, schema, {"a": {"number_unparseable": 1}})
    codes = {c["name"]: [(i["code"], i["count"]) for i in c["issues"]] for c in q["columns"]}
    assert codes["a"] == [("missing_values", 1), ("number_unparseable", 1)]
    assert codes["b"] == [("empty_column", 4)]
    assert codes["c"] == [("constant_column", 4)]
    assert codes["d"] == [("negative_values", 1)]
    assert q["reasons"][-1].startswith("constant/empty columns: b, c")


def test_declared_numeric_column_that_reads_as_text_is_flagged():
    records = [{"p": f"item {i} of the lot"} for i in range(30)]
    q = assess_quality(records, {"p": "float"})
    assert ("type_mismatch", 1) in [(i["code"], i["count"]) for i in q["columns"][0]["issues"]]


def test_score_is_a_pure_function_of_the_records():
    records = [{"a": float(i), "b": "x" if i % 2 else "y"} for i in range(20)]
    schema = {"a": "float", "b": "string"}
    assert assess_quality(records, schema) == assess_quality(list(records), dict(schema))
