"""The clean() contract: registration/dispatch, output validation, the fix log, raw-zone input."""

from __future__ import annotations

import json
import re

import pytest

from bharatdata.clean import (
    CleanContext,
    ContractError,
    UnrecordedChange,
    clean_dataset,
    coerce_float,
    coerce_string,
    extract_records,
    get_connector,
    read_raw_files,
    register,
    registered_slugs,
)
from bharatdata.clean import dispatch
from bharatdata.clean.types import Coerced, Step
from bharatdata.ingest.fetcher import fetch_dataset
from clean_audit import audit
from conftest import REPO_ROOT, make_entry

SLUG = "fixture-dataset"
SCHEMA = {"name": "string", "price": "float", "qty": "integer"}


@pytest.fixture
def connector():
    """Register a throwaway connector for the fixture dataset; always unregistered afterwards."""
    @register(SLUG)
    def clean(records, ctx):
        return [
            {
                "name": ctx.field(i, r, "name", lambda v: coerce_string(v, empty_like_to_none=True)),
                "price": ctx.field(i, r, "price", coerce_float),
                "qty": ctx.field(i, r, "qty", lambda v: Coerced(v) if v is None else Coerced(int(v), (Step("number_type_coerced", v, int(v)),))),
            }
            for i, r in enumerate(records)
        ]

    yield clean
    dispatch.unregister(SLUG)


def entry():
    return make_entry(expected_schema=SCHEMA)


RAW = {"records": [
    {"name": " Wheat ", "price": "1,500", "qty": "3"},
    {"name": "Rice", "price": "NA", "qty": None},
]}


# --- registration / dispatch ---------------------------------------------------

def test_register_and_dispatch_without_touching_framework_code(connector):
    result = clean_dataset(SLUG, RAW, entry=entry())
    assert result.records == [
        {"name": "Wheat", "price": 1500.0, "qty": 3},
        {"name": "Rice", "price": None, "qty": None},
    ]
    assert SLUG in registered_slugs() and get_connector(SLUG) is connector


def test_duplicate_registration_is_refused(connector):
    with pytest.raises(ContractError, match="already registered"):
        register(SLUG)(lambda records, ctx: [])


def test_unknown_slug_names_the_known_ones():
    with pytest.raises(ContractError, match="no connector registered for 'nope'.*daily-mandi"):
        clean_dataset("nope", {"records": []})


def test_the_entry_must_belong_to_the_slug(connector):
    with pytest.raises(ContractError, match="entry is for 'other'"):
        clean_dataset(SLUG, RAW, entry=make_entry(slug="other", expected_schema=SCHEMA))


def test_connector_without_a_registry_file_is_refused(connector):
    with pytest.raises(ContractError, match="no registry/fixture-dataset.yaml"):
        clean_dataset(SLUG, RAW)


def test_real_connectors_are_discovered_automatically():
    assert {"daily-mandi-prices-agmarknet", "pincode-directory", "realtime-aqi-by-station"} <= set(registered_slugs())


# --- output contract -----------------------------------------------------------

def _run_with(output):
    @register(SLUG)
    def clean(records, ctx):
        return output(records) if callable(output) else output

    try:
        return clean_dataset(SLUG, RAW, entry=entry())
    finally:
        dispatch.unregister(SLUG)


def test_wrong_number_of_records_is_a_contract_error():
    with pytest.raises(ContractError, match="returned 1 records for 2 inputs"):
        _run_with([{"name": "x", "price": None, "qty": None}])
    with pytest.raises(ContractError, match="returned dict"):
        _run_with({})


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"name": "x", "price": None}, "missing columns \\['qty'\\]"),
        ({"name": "x", "price": None, "qty": None, "extra": 1}, "extra columns \\['extra'\\]"),
        ({"name": "x", "price": "12", "qty": None}, "'12' is not a valid float"),
        ({"name": "x", "price": 1, "qty": None}, "1 is not a valid float"),
        ({"name": "x", "price": 1.0, "qty": 2.0}, "2.0 is not a valid integer"),
        ({"name": "x", "price": 1.0, "qty": True}, "True is not a valid integer"),
        ({"name": 5, "price": 1.0, "qty": 1}, "5 is not a valid string"),
    ],
)
def test_output_that_breaks_the_declared_schema_is_rejected(bad, message):
    with pytest.raises(ContractError, match=message):
        _run_with(lambda records: [bad for _ in records])


@pytest.mark.parametrize(
    ("declared", "good", "bad"),
    [
        ("date", "2024-01-05", "05/01/2024"),
        ("date", "2024-01-05", "2024-02-30"),
        ("datetime", "2024-01-05T10:30:00", "yesterday"),
        ("boolean", True, "true"),
        ("string", "x", 1),
    ],
)
def test_type_vocabulary_is_enforced(declared, good, bad):
    for value, ok in ((good, True), (bad, False), (None, True)):
        if ok:
            dispatch.validate_output([{"c": value}], {"c": declared})
        else:
            with pytest.raises(ContractError):
                dispatch.validate_output([{"c": value}], {"c": declared})


# --- raw input shapes ----------------------------------------------------------

def test_extract_records_accepts_page_pages_or_bare_records():
    page = {"total": 2, "records": [{"a": 1}, {"a": 2}]}
    assert extract_records(page) == [{"a": 1}, {"a": 2}]
    assert extract_records([page, {"records": [{"a": 3}]}]) == [{"a": 1}, {"a": 2}, {"a": 3}]
    assert extract_records([{"a": 1}]) == [{"a": 1}]
    assert extract_records([]) == [] and extract_records({"records": []}) == []
    for bad in ("text", 5, None, {"nope": []}, [1, 2], {"records": [1]}):
        with pytest.raises(ContractError):
            extract_records(bad)


def test_cleaning_the_raw_zone_files_the_fetcher_wrote(mocked_http, no_sleep, tmp_path, connector):
    """Fetch (mocked HTTP) into a real raw zone, then clean straight from those files."""
    from conftest import FIXTURE_URL_RE

    pages = [{"records": [RAW["records"][0]], "total": 2}, {"records": [RAW["records"][1]], "total": 2}]
    mocked_http.get(FIXTURE_URL_RE, json=pages[0])
    mocked_http.get(FIXTURE_URL_RE, json=pages[1])
    mocked_http.get(FIXTURE_URL_RE, json={"records": [], "total": 2})
    run = fetch_dataset(entry(), api_key="test-key", raw_dir=tmp_path, page_size=1, sleep=no_sleep)
    paths = list(run.raw_paths)
    assert len(paths) == 2

    result = clean_dataset(SLUG, read_raw_files(paths), entry=entry())
    assert [r["name"] for r in result.records] == ["Wheat", "Rice"]
    # The raw zone is untouched: cleaning only reads it.
    assert [json.loads(p.read_text())["records"] for p in paths] == [pages[0]["records"], pages[1]["records"]]
    assert all((p.parent / (p.stem + ".meta.json")).is_file() for p in paths)


# --- fix log -------------------------------------------------------------------

def test_fix_report_is_structured_and_counted(connector):
    report = clean_dataset(SLUG, RAW, entry=entry()).fixes.to_dict()
    assert report["counts"] == {
        "null_marker": 1, "number_grouping_removed": 1, "number_type_coerced": 1, "string_trimmed": 1}
    assert report["fixes"][0] == {"record": 0, "field": "name", "rule": "string_trimmed", "before": " Wheat ", "after": "Wheat"}
    assert all(set(f) == {"record", "field", "rule", "before", "after"} for f in report["fixes"])
    assert report["rule_labels"]["null_marker"].startswith("Empty-like value")
    assert report["issue_counts"] == {} and report["records_in"] == report["records_out"] == 2
    assert audit(RAW["records"], clean_dataset(SLUG, RAW, entry=entry()).records,
                 clean_dataset(SLUG, RAW, entry=entry()).fixes, list(SCHEMA)) == []


def test_missing_source_field_is_an_issue_not_a_silent_null(connector):
    report = clean_dataset(SLUG, {"records": [{"name": "A", "qty": "1"}]}, entry=entry()).fixes
    assert report.issue_counts == {"missing_field": 1}
    assert [(i.record, i.field) for i in report.issues] == [(0, "price")]


def test_fields_outside_the_schema_are_dropped_and_counted(connector):
    raw = {"records": [{"name": "A", "price": "1", "qty": "1", "junk": 1}, {"name": "B", "price": "1", "qty": "1", "junk": 2, "more": 3}]}
    report = clean_dataset(SLUG, raw, entry=entry()).fixes
    assert report.dropped_fields == {"junk": 2, "more": 1}


def test_entry_lists_are_capped_but_counts_stay_exact(connector):
    raw = {"records": [{"name": f" n{i} ", "price": "1", "qty": "1"} for i in range(20)]}
    report = clean_dataset(SLUG, raw, entry=entry(), max_entries=5).fixes
    assert len(report.fixes) == 5 and report.entries_truncated
    assert report.counts["string_trimmed"] == 20 and report.counts["number_type_coerced"] == 40
    assert report.to_dict()["entries_truncated"] is True


def test_issue_counts_by_field_are_exact_even_when_truncated(connector):
    raw = {"records": [{"name": "A", "price": "bad", "qty": "1"} for _ in range(10)]}
    result = clean_dataset(SLUG, raw, entry=entry(), max_entries=2)
    assert len(result.fixes.issues) == 2
    assert result.fixes.issue_counts == {"number_unparseable": 10}
    column = next(c for c in result.quality["columns"] if c["name"] == "price")
    assert {"code": "number_unparseable", "message": "values that could not be cleaned safely", "count": 10} in column["issues"]


# --- the "no silent change" guard ------------------------------------------------

def test_a_value_changed_without_a_step_raises():
    ctx = CleanContext()
    with pytest.raises(UnrecordedChange, match="no rule was recorded"):
        ctx.apply(0, "f", " x ", Coerced("x"))
    with pytest.raises(UnrecordedChange):
        ctx.apply(0, "f", "1500", Coerced(1500.0))      # type change without a rule
    with pytest.raises(UnrecordedChange):
        ctx.apply(0, "f", 1, Coerced(True))             # 1 is not True


def test_unchanged_values_need_no_step_and_int_float_equality_is_fine():
    ctx = CleanContext()
    assert ctx.apply(0, "f", "x", Coerced("x")) == "x"
    assert ctx.apply(0, "f", 1500, Coerced(1500.0)) == 1500.0
    assert ctx.report.counts == {}


def test_steps_must_end_at_the_returned_value():
    ctx = CleanContext()
    with pytest.raises(UnrecordedChange, match="last recorded step"):
        ctx.apply(0, "f", " x ", Coerced("y", (Step("string_trimmed", " x ", "x"),)))


def test_unlabelled_rules_are_refused_so_the_page_never_shows_a_bare_id():
    ctx = CleanContext()
    with pytest.raises(UnrecordedChange, match="not in RULES"):
        ctx.apply(0, "f", "a", Coerced("b", (Step("made_up_rule", "a", "b"),)))
    with pytest.raises(UnrecordedChange, match="not in ISSUE_RULES"):
        from bharatdata.clean.types import Issue
        ctx.apply(0, "f", "a", Coerced(None, (), Issue("made_up_issue", "x")))


def test_connectors_can_record_their_own_fix_with_a_known_rule():
    ctx = CleanContext()
    ctx.note(3, "f", "null_marker", "NA", None)
    assert ctx.report.counts == {"null_marker": 1} and ctx.report.fixes[0].record == 3


# --- independence from CSV Doctor -----------------------------------------------

def test_nothing_in_src_reaches_into_csv_doctor_or_hacks_sys_path():
    banned = re.compile(r"csv[-_]doctor|app\.engine|sys\.path|csvdoctor", re.IGNORECASE)
    offenders = []
    for path in (REPO_ROOT / "src").rglob("*.py"):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            # The quality module may NAME its origin in prose; it may not import from it.
            if banned.search(line) and (line.lstrip().startswith(("import ", "from ")) or "sys.path" in line):
                offenders.append(f"{path}:{number}: {line.strip()}")
    assert offenders == []


def test_clean_package_imports_work_with_only_this_repos_dependencies():
    import subprocess
    import sys

    code = "import sys; import bharatdata.clean as c; assert not any('csv' in m and 'doctor' in m for m in sys.modules); c.registered_slugs()"
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                         env={"PYTHONPATH": str(REPO_ROOT / "src"), "PATH": ""})
    assert out.returncode == 0, out.stderr
