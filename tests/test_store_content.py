"""The content hash: deterministic, order-independent, and sensitive to every real change."""

from __future__ import annotations

import copy
import hashlib
import json
import random
import re

import pytest

from bharatdata.store.content import HASH_FORMAT, canonical_row, content_hash, prepare

SCHEMA = {"name": "string", "price": "float", "qty": "integer", "day": "date", "seen": "datetime", "ok": "boolean"}
ROWS = [
    {"name": "Wheat", "price": 2275.0, "qty": 3, "day": "2026-12-01", "seen": "2026-12-01T10:00:00", "ok": True},
    {"name": "Rice", "price": 3100.5, "qty": None, "day": None, "seen": None, "ok": False},
    {"name": "Maize", "price": None, "qty": 7, "day": "2026-12-02", "seen": "2026-12-02T08:30:00", "ok": None},
]


def test_hash_is_64_lowercase_hex_and_stable():
    digest = content_hash(ROWS, SCHEMA)
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert content_hash(copy.deepcopy(ROWS), SCHEMA) == digest


def test_hash_is_pinned_to_the_documented_construction():
    """Recompute the hash from the module's written-down rules, independently of its code path."""
    rows = sorted(json.dumps(r, sort_keys=True, separators=(",", ":"), ensure_ascii=True) for r in ROWS)
    header = json.dumps({"columns": dict(sorted(SCHEMA.items())), "format": HASH_FORMAT},
                        sort_keys=True, separators=(",", ":"))
    expected = hashlib.sha256(("\n".join([header, *rows]) + "\n").encode("ascii")).hexdigest()
    assert content_hash(ROWS, SCHEMA) == expected
    assert HASH_FORMAT == "bharatdata-snapshot-v1"


def test_row_order_does_not_matter():
    base = content_hash(ROWS, SCHEMA)
    rng = random.Random(7)
    for _ in range(20):
        shuffled = ROWS[:]
        rng.shuffle(shuffled)
        assert content_hash(shuffled, SCHEMA) == base


def test_dict_key_order_and_column_order_in_the_schema_do_not_matter():
    base = content_hash(ROWS, SCHEMA)
    reordered_rows = [dict(reversed(list(r.items()))) for r in ROWS]
    reordered_schema = dict(reversed(list(SCHEMA.items())))
    assert content_hash(reordered_rows, reordered_schema) == base


def test_canonical_order_is_sorted_by_canonical_row_and_is_what_the_file_will_hold():
    content = prepare(ROWS, SCHEMA)
    columns = sorted(SCHEMA)
    lines = [canonical_row(r, columns) for r in content.records]
    assert lines == sorted(lines) and content.row_count == 3
    assert sorted(map(json.dumps, content.records)) == sorted(map(json.dumps, ROWS))  # same rows, nothing lost


@pytest.mark.parametrize(
    "mutate",
    [
        lambda rows: rows[0].update(price=2275.5),                       # one value
        lambda rows: rows[1].update(qty=0),                              # null -> 0 is a change
        lambda rows: rows[0].update(name="wheat"),                       # case is data
        lambda rows: rows[2].update(ok=False),                           # None -> False
        lambda rows: rows[0].update(day="2026-12-02"),
        lambda rows: rows.append(dict(rows[0])),                         # a duplicated row counts
        lambda rows: rows.pop(),                                         # a removed row
        lambda rows: rows[0].update(name="Wheat "),                      # whitespace is data
        lambda rows: rows[1].update(name="Ricé"),                  # no Unicode normalisation
    ],
)
def test_every_real_change_changes_the_hash(mutate):
    changed = copy.deepcopy(ROWS)
    mutate(changed)
    assert content_hash(changed, SCHEMA) != content_hash(ROWS, SCHEMA)


def test_the_declared_schema_is_part_of_the_content():
    narrower = {k: v for k, v in SCHEMA.items() if k != "ok"}
    assert content_hash(ROWS, narrower) != content_hash(ROWS, SCHEMA)
    retyped = {**SCHEMA, "qty": "float"}
    assert content_hash(ROWS, retyped) != content_hash(ROWS, SCHEMA)
    renamed = {("amount" if k == "qty" else k): v for k, v in SCHEMA.items()}
    renamed_rows = [{("amount" if k == "qty" else k): v for k, v in r.items()} for r in ROWS]
    assert content_hash(renamed_rows, renamed) != content_hash(ROWS, SCHEMA)


def test_two_copies_of_a_row_hash_differently_from_one_and_differently_from_two_distinct_rows():
    one = [ROWS[0]]
    two = [ROWS[0], ROWS[0]]
    assert content_hash(one, SCHEMA) != content_hash(two, SCHEMA)


def test_int_and_float_are_different_values():
    schema = {"v": "float"}
    assert content_hash([{"v": 1500.0}], schema) != content_hash([{"v": 1500}], schema)


def test_negative_zero_is_the_same_number_as_zero():
    schema = {"v": "float"}
    assert content_hash([{"v": -0.0}], schema) == content_hash([{"v": 0.0}], schema)
    assert canonical_row({"v": -0.0}, ["v"]) == '{"v":0.0}'


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_are_refused_loudly(bad):
    with pytest.raises(ValueError, match="not a finite number"):
        content_hash([{"v": bad}], {"v": "float"})


def test_values_outside_the_cleaned_contract_are_refused():
    with pytest.raises(TypeError, match="not a cleaned-contract value"):
        content_hash([{"v": {"nested": 1}}], {"v": "string"})
    with pytest.raises(KeyError):
        content_hash([{"other": 1}], {"v": "string"})


def test_canonical_row_is_ascii_compact_and_sorted():
    text = canonical_row({"b": "é", "a": 1.5, "c": None, "d": True}, ["b", "a", "c", "d"])
    assert text == '{"a":1.5,"b":"\\u00e9","c":null,"d":true}'
    assert text.isascii()


def test_an_empty_dataset_still_has_a_defined_hash_that_differs_by_schema():
    assert content_hash([], SCHEMA) != content_hash([], {"x": "string"})
    assert content_hash([], SCHEMA) == content_hash([], dict(reversed(list(SCHEMA.items()))))


def test_large_input_is_deterministic():
    rng = random.Random(1)
    rows = [{"name": f"n{rng.randint(0, 500)}", "price": rng.random(), "qty": rng.randint(0, 9),
             "day": "2026-12-01", "seen": None, "ok": None} for _ in range(5000)]
    shuffled = rows[:]
    rng.shuffle(shuffled)
    assert content_hash(rows, SCHEMA) == content_hash(shuffled, SCHEMA)
