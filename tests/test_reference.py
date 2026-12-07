"""Canonical state list, state normaliser, district lookup: variants are mapped, unknowns are flagged."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from bharatdata.clean import canonical_states, normalise_district, normalise_state
from bharatdata.clean import reference
from bharatdata.clean.reference import ReferenceDataError, district_coverage, known_districts, match_key

EXPECTED_STATES = {
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa", "Gujarat", "Haryana",
    "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur",
    "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana",
    "Tripura", "Uttar Pradesh", "Uttarakhand", "West Bengal",
}
EXPECTED_UTS = {
    "Andaman and Nicobar Islands", "Chandigarh", "Dadra and Nagar Haveli and Daman and Diu", "Delhi",
    "Jammu and Kashmir", "Ladakh", "Lakshadweep", "Puducherry",
}


def test_canonical_list_is_28_states_and_8_union_territories():
    states = canonical_states()
    assert {s.name for s in states if s.kind == "state"} == EXPECTED_STATES
    assert {s.name for s in states if s.kind == "union_territory"} == EXPECTED_UTS
    assert len(states) == 36 and len({s.name for s in states}) == 36


def test_every_canonical_name_maps_to_itself_with_no_fix():
    for state in canonical_states():
        result = normalise_state(state.name)
        assert result.value == state.name and result.steps == () and not result.failed


@pytest.mark.parametrize(
    ("raw", "canonical", "rule"),
    [
        ("uttar pradesh", "Uttar Pradesh", "state_name_normalised"),     # case
        ("UTTAR PRADESH", "Uttar Pradesh", "state_name_normalised"),
        ("Uttar Pradesh.", "Uttar Pradesh", "state_name_normalised"),    # punctuation
        ("Tamil-Nadu", "Tamil Nadu", "state_name_normalised"),
        ("UP", "Uttar Pradesh", "state_abbreviation_expanded"),          # abbreviations
        ("U.P.", "Uttar Pradesh", "state_abbreviation_expanded"),
        ("up", "Uttar Pradesh", "state_abbreviation_expanded"),
        ("M.P.", "Madhya Pradesh", "state_abbreviation_expanded"),
        ("mp", "Madhya Pradesh", "state_abbreviation_expanded"),
        ("MH", "Maharashtra", "state_abbreviation_expanded"),
        ("J&K", "Jammu and Kashmir", "state_abbreviation_expanded"),
        ("Jammu & Kashmir", "Jammu and Kashmir", "state_name_normalised"),  # & == and
        ("A&N Islands", "Andaman and Nicobar Islands", "state_abbreviation_expanded"),
        ("Andaman & Nicobar", "Andaman and Nicobar Islands", "state_name_normalised"),
        ("Orissa", "Odisha", "state_renamed"),                           # old names
        ("ORISSA", "Odisha", "state_renamed"),
        ("Uttaranchal", "Uttarakhand", "state_renamed"),
        ("Pondicherry", "Puducherry", "state_renamed"),
        ("Daman and Diu", "Dadra and Nagar Haveli and Daman and Diu", "state_renamed"),
        ("Dadra & Nagar Haveli", "Dadra and Nagar Haveli and Daman and Diu", "state_renamed"),
        ("NCT of Delhi", "Delhi", "state_name_normalised"),
        ("Chattisgarh", "Chhattisgarh", "state_spelling_corrected"),     # listed misspellings
        ("Tamilnadu", "Tamil Nadu", "state_spelling_corrected"),
    ],
)
def test_state_variants_map_to_the_canonical_name(raw, canonical, rule):
    result = normalise_state(raw)
    assert result.value == canonical and not result.failed
    assert [(s.rule, s.before, s.after) for s in result.steps] == [(rule, raw, canonical)]


def test_whitespace_noise_on_a_canonical_name_reports_the_generic_string_rules():
    result = normalise_state("  Uttar   Pradesh  ")
    assert result.value == "Uttar Pradesh" and not result.failed
    assert [(s.rule, s.after) for s in result.steps] == [
        ("string_trimmed", "Uttar   Pradesh"), ("string_whitespace_collapsed", "Uttar Pradesh")]


@pytest.mark.parametrize("raw", ["UTTAR  PRADESH", "uttar-pradesh", "Uttar_Pradesh", "uttar/pradesh"])
def test_spacing_and_joiner_noise_inside_a_name_is_normalised(raw):
    result = normalise_state(raw)
    assert result.value == "Uttar Pradesh" and result.steps[-1].rule in ("state_name_normalised", "string_whitespace_collapsed")


@pytest.mark.parametrize(
    "raw",
    ["Maharastra", "Atlantis", "Uttar", "Pradesh", "India", "XX", "New Delhi", "Bombay", "Madras", "UPP", "12345"],
)
def test_unknown_states_pass_through_flagged_never_guessed(raw):
    result = normalise_state(raw)
    assert result.failed and result.issue.rule == "state_unknown"
    assert result.value == raw          # kept exactly as received
    assert result.steps == ()


def test_unknown_state_is_only_whitespace_tidied():
    result = normalise_state("  Atlantis  ")
    assert result.value == "Atlantis" and result.failed
    assert [s.rule for s in result.steps] == ["string_trimmed"]


def test_state_null_markers_and_bad_types():
    for raw in ("", "NA", "N/A", "-", "null", "  "):
        result = normalise_state(raw)
        assert result.value is None and not result.failed and result.steps[-1].rule == "null_marker"
    assert normalise_state(None).value is None and normalise_state(None).steps == ()
    assert normalise_state(123).failed and normalise_state(123).value is None


def test_match_key_ignores_case_punctuation_whitespace_and_reads_ampersand_as_and():
    assert match_key("  M.P. ") == match_key("mp") == "mp"
    assert match_key("Jammu & Kashmir") == match_key("jammu and kashmir")


# --- data integrity ------------------------------------------------------------

def test_no_alias_maps_to_two_states():
    raw = yaml.safe_load((Path(reference.__file__).parent / "data" / "states.yaml").read_text(encoding="utf-8"))
    seen: dict[str, str] = {}
    for entry in raw["states"]:
        for text in [entry["name"], *[a["alias"] for a in entry.get("aliases", [])]]:
            key = match_key(text)
            assert seen.setdefault(key, entry["name"]) == entry["name"], text


def test_every_alias_resolves_to_its_own_state():
    raw = yaml.safe_load((Path(reference.__file__).parent / "data" / "states.yaml").read_text(encoding="utf-8"))
    for entry in raw["states"]:
        for alias in entry.get("aliases", []):
            assert normalise_state(alias["alias"]).value == entry["name"], alias


def test_conflicting_alias_is_rejected_at_load(monkeypatch):
    bad = {"states": [
        {"name": "Alpha", "kind": "state", "aliases": [{"alias": "X", "kind": "abbreviation"}]},
        {"name": "Beta", "kind": "state", "aliases": [{"alias": "x.", "kind": "abbreviation"}]},
    ]}
    monkeypatch.setattr(reference, "_load_yaml", lambda name: bad)
    reference._states.cache_clear()
    try:
        with pytest.raises(ReferenceDataError, match="maps to both"):
            reference._states()
    finally:
        monkeypatch.undo()
        reference._states.cache_clear()
    assert len(canonical_states()) == 36


def test_districts_file_only_names_canonical_states_and_is_honest_about_coverage(monkeypatch):
    raw = yaml.safe_load((Path(reference.__file__).parent / "data" / "districts.yaml").read_text(encoding="utf-8"))
    names = {s.name for s in canonical_states()}
    assert set(raw["states"]) <= names
    # No state is claimed complete: that needs a check against LGD, which has not happened.
    assert {b["coverage"] for b in raw["states"].values()} == {"partial"}
    assert raw["verified_against"] == "TODO_VERIFY"
    # And the loader refuses a block for a name that is not a canonical state.
    monkeypatch.setattr(reference, "_load_yaml", lambda name: {"states": {"Orissa": {"coverage": "partial", "districts": []}}})
    reference._districts.cache_clear()
    try:
        with pytest.raises(ReferenceDataError, match="not a canonical state"):
            reference._districts()
    finally:
        monkeypatch.undo()
        reference._districts.cache_clear()


def test_districts_are_a_data_addition_not_a_code_change(monkeypatch):
    real = reference._load_yaml
    extra = {"states": {"Goa": {"coverage": "partial", "districts": [{"name": "North Goa", "aliases": ["N Goa"]}]}}}
    monkeypatch.setattr(reference, "_load_yaml", lambda name: extra if name == "districts.yaml" else real(name))
    reference._districts.cache_clear()
    try:
        result = normalise_district("n goa", "Goa")
        assert result.value == "North Goa" and result.steps[0].rule == "district_renamed"
    finally:
        monkeypatch.undo()
        reference._districts.cache_clear()
    assert normalise_district("n goa", "Goa").failed   # back to the shipped data: unknown


# --- districts -----------------------------------------------------------------

def test_coverage_is_reported_honestly():
    assert district_coverage("Uttar Pradesh") == "partial"
    assert district_coverage("Kerala") == "none"
    assert "Lucknow" in known_districts("Uttar Pradesh") and known_districts("Kerala") == frozenset()


@pytest.mark.parametrize(
    ("raw", "state", "canonical", "rule"),
    [
        ("LUCKNOW", "Uttar Pradesh", "Lucknow", "district_name_normalised"),
        ("  new   delhi ", "Delhi", "New Delhi", "district_name_normalised"),
        ("Allahabad", "Uttar Pradesh", "Prayagraj", "district_renamed"),
        ("Gurgaon", "Haryana", "Gurugram", "district_renamed"),
        ("Bangalore Urban", "Karnataka", "Bengaluru Urban", "district_renamed"),
        ("Khurda", "Odisha", "Khordha", "district_renamed"),
    ],
)
def test_known_districts_normalise_within_their_state(raw, state, canonical, rule):
    result = normalise_district(raw, state)
    assert result.value == canonical and not result.failed
    assert [(s.rule, s.after) for s in result.steps] == [(rule, canonical)]


def test_district_is_looked_up_per_state():
    # "Lucknow" is not a Maharashtra district: keyed by state, so it is flagged there.
    assert normalise_district("Lucknow", "Maharashtra").issue.rule == "district_unknown"
    assert normalise_district("Lucknow", "Uttar Pradesh").value == "Lucknow"


def test_unknown_district_passes_through_flagged_with_the_coverage_noted():
    partial = normalise_district("Nowhereganj", "Uttar Pradesh")
    assert partial.value == "Nowhereganj" and partial.failed and "coverage: partial" in partial.issue.reason
    none = normalise_district("Idukki", "Kerala")
    assert none.value == "Idukki" and none.failed and "coverage: none" in none.issue.reason


def test_district_is_unchecked_when_the_state_is_unknown_or_missing():
    for state in (None, "Atlantis"):
        result = normalise_district("  Lucknow ", state)
        assert result.value == "Lucknow" and not result.failed
        assert [s.rule for s in result.steps] == ["string_trimmed"]


def test_district_null_markers_and_bad_types():
    assert normalise_district("NA", "Uttar Pradesh").value is None
    assert normalise_district(None, "Uttar Pradesh").steps == ()
    assert normalise_district(5, "Uttar Pradesh").failed
