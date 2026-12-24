"""The public JSON API (/v1): real Postgres, real Parquet snapshots, real DuckDB. Nothing mocked.

Data = each connector's golden cleaned output, written through the real snapshot engine.
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import math
import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from api_helpers import AQI, MANDI, OUT_OF_SCOPE, aqi_rows, golden_clean, real_entry, seed_golden, seed_snapshot
from conftest import REGISTRY_DIR, make_entry
from bharatdata.api import cursor as cursor_codec
from bharatdata.api import deps
from bharatdata.api.main import app
from bharatdata.api.v1 import freshest_first
from bharatdata.store.content import prepare
from bharatdata.store.query import RowFilter
from bharatdata.store.snapshots import Snapshot

MANDI_SCHEMA = real_entry(MANDI).expected_schema
AQI_SCHEMA = real_entry(AQI).expected_schema
MANDI_ROWS = prepare(golden_clean(MANDI), MANDI_SCHEMA).records  # in the order the API must return them


@pytest.fixture
def env(tmp_path, monkeypatch, pg_dsn, pg_conn):
    monkeypatch.setenv("DATABASE_URL", pg_dsn)
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path / "clean"))
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    return SimpleNamespace(conn=pg_conn, clean=tmp_path / "clean", tmp=tmp_path)


@pytest.fixture
def client(env):
    return TestClient(app)


@pytest.fixture
def seeded(env):
    """Both datasets published with their golden data: mandi A -> B -> A (3 snapshots), AQI once."""
    a = seed_golden(env.conn, MANDI, env.clean)
    moved = [dict(r) for r in golden_clean(MANDI)]
    moved[0]["min_price"] = 1210.0
    b = seed_snapshot(env.conn, real_entry(MANDI), moved, env.clean)
    a_again = seed_golden(env.conn, MANDI, env.clean)
    aqi = seed_golden(env.conn, AQI, env.clean)
    return SimpleNamespace(mandi=[a, b, a_again], aqi=aqi)


def rows_url(slug=MANDI):
    return f"/v1/datasets/{slug}/rows"


def walk(client, slug=MANDI, **params):
    """Follow next_cursor to the end; returns (all rows, the pages)."""
    rows, pages, cursor = [], [], None
    for _ in range(1000):
        query = dict(params, **({"cursor": cursor} if cursor else {}))
        response = client.get(rows_url(slug), params=query)
        assert response.status_code == 200, response.text
        page = response.json()
        pages.append(page)
        rows.extend(page["rows"])
        cursor = page["next_cursor"]
        if cursor is None:
            return rows, pages
    raise AssertionError("pagination never ended")


def keys_of(rows):
    return Counter(json.dumps(r, sort_keys=True) for r in rows)


def assert_attributed(body: dict, entry=None):
    """The three fields every response carries, and what they must say."""
    assert {"source", "licence", "attribution"} <= set(body), sorted(body)
    assert body["licence"]["id"] == "GODL-India"
    assert body["licence"]["name"] == "Government Open Data License – India (GODL)"
    assert "GODL" in body["attribution"] and "not a Government of India product" in body["attribution"]
    assert body["source"]["name"] and body["source"]["publisher"] and body["source"]["url"].startswith("https://")
    assert isinstance(body["source"]["resource_id_verified"], bool)
    if entry is not None:
        assert body["attribution"] == entry.attribution
        assert body["source"]["publisher"] == entry.ministry


# --- GET /v1/datasets -------------------------------------------------------------

def test_list_has_exactly_the_two_in_scope_datasets(client, seeded):
    body = client.get("/v1/datasets").json()
    assert [d["slug"] for d in body["datasets"]] == [AQI, MANDI] and body["count"] == 2
    leaked = {OUT_OF_SCOPE[0], OUT_OF_SCOPE[1], OUT_OF_SCOPE[2]} & {d["slug"] for d in body["datasets"]}
    assert not leaked


def test_list_response_and_every_item_carry_source_licence_attribution(client, seeded):
    body = client.get("/v1/datasets").json()
    assert_attributed(body)  # the catalogue-level statement
    for item in body["datasets"]:
        assert_attributed(item, real_entry(item["slug"]))  # and each dataset's own


def test_list_items_describe_the_dataset_and_its_current_version(client, seeded):
    items = {d["slug"]: d for d in client.get("/v1/datasets").json()["datasets"]}
    mandi = items[MANDI]
    assert mandi["title"] == "Daily Mandi Prices (Agmarknet)" and mandi["sector"] == "agriculture"
    assert mandi["refresh_cron"] == "30 1 * * *"
    assert mandi["latest_snapshot"]["id"] == seeded.mandi[2].id and mandi["latest_snapshot"]["row_count"] == 8
    assert mandi["latest_snapshot"]["content_hash"] == seeded.mandi[0].content_hash  # A -> B -> A: latest == A
    assert mandi["last_checked_at"] is not None
    assert items[AQI]["latest_snapshot"]["row_count"] == 11


def test_list_before_any_data_still_lists_both_datasets_with_no_snapshot(client, env):
    body = client.get("/v1/datasets").json()
    assert body["count"] == 2
    assert all(d["latest_snapshot"] is None and d["last_checked_at"] is None for d in body["datasets"])


# --- the catalogue order: freshest first ---------------------------------------------------------

def listed(client) -> list[str]:
    return [d["slug"] for d in client.get("/v1/datasets").json()["datasets"]]


def test_the_list_is_freshest_first_and_follows_the_data_not_a_hard_coded_order(client, env):
    assert listed(client) == [MANDI, AQI]  # nothing fetched yet: no dataset has a version, so by slug

    seed_golden(env.conn, AQI, env.clean)
    assert listed(client) == [AQI, MANDI]  # only AQI has data: it is listed first

    seed_golden(env.conn, MANDI, env.clean)
    assert listed(client) == [MANDI, AQI]  # mandi's data changed most recently

    seed_golden(env.conn, AQI, env.clean)  # AQI is fetched again - the data is UNCHANGED: no new version ...
    assert listed(client) == [MANDI, AQI]  # ... so being checked later does not move it

    moved = [dict(r) for r in golden_clean(AQI)]
    moved[0]["pollutant_avg"] = 311.0
    seed_snapshot(env.conn, real_entry(AQI), moved, env.clean)  # AQI's data really changed
    assert listed(client) == [AQI, MANDI]


def test_the_order_can_be_read_off_the_response_itself(client, seeded):
    items = client.get("/v1/datasets").json()["datasets"]
    stamps = [datetime.fromisoformat(d["latest_snapshot"]["created_at"]) for d in items]
    assert stamps == sorted(stamps, reverse=True) and len(stamps) == 2


def test_a_dataset_with_no_snapshot_follows_those_that_have_one(client, env):
    seed_golden(env.conn, MANDI, env.clean)
    assert listed(client) == [MANDI, AQI]
    other = client.get("/v1/datasets").json()["datasets"]
    assert other[0]["latest_snapshot"] is not None and other[1]["latest_snapshot"] is None


def _snapshot(snapshot_id: int, created_at: datetime) -> Snapshot:
    return Snapshot(id=snapshot_id, dataset_id=snapshot_id, content_hash="0" * 64, row_count=1,
                    parquet_path="x/x.parquet", fetch_run_id=None, created_at=created_at)


def test_freshest_first_is_a_total_deterministic_order_whatever_order_it_is_given():
    noon = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    a, b, c, d, e = (make_entry(slug=f"{letter}-set") for letter in "abcde")
    latest = {
        "a-set": _snapshot(1, noon),
        "b-set": _snapshot(2, noon + timedelta(hours=1)),   # newest
        "c-set": _snapshot(3, noon),                          # ties a-set on time: the higher snapshot id is later
    }                                                         # d-set and e-set have no snapshot
    expected = ["b-set", "c-set", "a-set", "d-set", "e-set"]
    for arrangement in itertools.permutations([a, b, c, d, e]):
        assert [x.slug for x in freshest_first(arrangement, latest)] == expected
    assert freshest_first([], {}) == []


# --- GET /v1/datasets/{slug} --------------------------------------------------------

@pytest.mark.parametrize("slug", [MANDI, AQI])
def test_dataset_detail(client, seeded, slug):
    entry = real_entry(slug)
    body = client.get(f"/v1/datasets/{slug}").json()
    assert_attributed(body, entry)
    assert (body["slug"], body["title"], body["description"]) == (slug, entry.title, entry.description)
    assert [(c["name"], c["type"]) for c in body["columns"]] == list(entry.expected_schema.items())
    assert body["latest_snapshot"]["id"] == (seeded.aqi.id if slug == AQI else seeded.mandi[2].id)
    assert body["source"]["resource_id"] is None and body["source"]["resource_id_verified"] is False  # honest: unverified


def test_dataset_detail_documents_the_filters_each_dataset_supports(client, seeded):
    mandi = client.get(f"/v1/datasets/{MANDI}").json()
    assert mandi["filters"]["exact_match"] == ["state", "district", "market", "commodity", "variety", "grade"]
    assert mandi["filters"]["date_column"] == "arrival_date"
    assert (mandi["filters"]["default_limit"], mandi["filters"]["max_limit"]) == (100, 1000)
    assert {c["name"] for c in mandi["columns"] if c["filterable"]} == set(mandi["filters"]["exact_match"])
    aqi = client.get(f"/v1/datasets/{AQI}").json()
    assert aqi["filters"]["exact_match"] == ["country", "state", "city", "station", "pollutant_id", "aqi_category"]
    assert aqi["filters"]["date_column"] == "last_update"


def test_last_checked_can_be_later_than_the_snapshot_when_the_data_did_not_change(client, env, seeded):
    from bharatdata.ingest import runlog

    before = client.get(f"/v1/datasets/{AQI}").json()
    with env.conn.cursor() as cur:
        cur.execute("SELECT id FROM datasets WHERE slug = %s", (AQI,))
        dataset_id = cur.fetchone()[0]
    run = runlog.start_run(env.conn, dataset_id)
    runlog.finish_succeeded(env.conn, run, raw_paths=[], records_fetched=11)  # a later check; nothing changed

    after = client.get(f"/v1/datasets/{AQI}").json()
    assert after["latest_snapshot"] == before["latest_snapshot"]
    assert after["last_checked_at"] > before["last_checked_at"]


# --- 404s: unknown and out-of-scope slugs -------------------------------------------

ENDPOINTS = ["/v1/datasets/{s}", "/v1/datasets/{s}/rows", "/v1/datasets/{s}/snapshots", "/datasets/{s}", "/datasets/{s}.csv"]
NOT_SERVED = [*OUT_OF_SCOPE, "no-such-dataset", "Mandi", "a.b", "%2e%2e", "x" * 300]


@pytest.mark.parametrize("slug", NOT_SERVED)
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_unknown_and_out_of_scope_slugs_are_a_clean_404_not_a_500(client, seeded, endpoint, slug):
    response = client.get(endpoint.format(s=slug))
    assert response.status_code == 404, (endpoint, slug, response.status_code, response.text[:200])
    assert "Traceback" not in response.text


def test_a_404_names_no_data_and_carries_no_attribution(client, seeded):
    body = client.get("/v1/datasets/imd-rainfall").json()
    assert body == {"detail": "dataset 'imd-rainfall' not found"}


def test_a_slug_with_a_file_suffix_is_not_a_dataset(client, seeded):
    assert client.get(f"/v1/datasets/{MANDI}.csv").status_code == 404  # .csv is a page-route suffix, not part of a slug
    assert client.get(f"/v1/datasets/{MANDI}.csv/rows").status_code == 404


def test_a_404_does_not_need_the_database(client, monkeypatch):
    monkeypatch.delenv("DATABASE_URL")
    for endpoint in ENDPOINTS:
        assert client.get(endpoint.format(s="imd-rainfall")).status_code == 404, endpoint
    assert client.get(f"/v1/datasets/{MANDI}").status_code == 503  # a real dataset does need it
    assert "DATABASE_URL" in client.get(f"/v1/datasets/{MANDI}").json()["detail"]


def test_the_out_of_scope_datasets_stay_untouched_in_the_registry():
    for slug in OUT_OF_SCOPE:
        entry = real_entry(slug)
        assert entry.published is False and entry.resource_id is None and entry.resource_id_status == "TODO_VERIFY"


# --- GET /v1/datasets/{slug}/rows ---------------------------------------------------

def test_rows_default_page_has_everything_for_a_small_dataset(client, seeded):
    body = client.get(rows_url()).json()
    assert body["dataset"] == MANDI and body["count"] == 8 and body["limit"] == 100 and body["next_cursor"] is None
    assert body["rows"] == MANDI_ROWS  # exactly the cleaned records, in canonical order, exact JSON types
    assert body["snapshot"]["id"] == seeded.mandi[2].id and body["snapshot"]["row_count"] == 8
    assert_attributed(body, real_entry(MANDI))


def test_every_row_has_exactly_the_schema_columns_with_json_native_types(client, seeded):
    for slug, schema in ((MANDI, MANDI_SCHEMA), (AQI, AQI_SCHEMA)):
        rows = client.get(rows_url(slug)).json()["rows"]
        assert rows
        for row in rows:
            assert list(row) == list(schema)
            for column, declared in schema.items():
                value = row[column]
                if value is None:
                    continue
                assert {"string": str, "float": float, "integer": int, "date": str, "datetime": str}[declared] is type(value)


@pytest.mark.parametrize("limit", [1, 2, 3, 7, 8, 9, 100, 1000])
def test_pagination_walks_every_row_exactly_once(client, seeded, limit):
    rows, pages = walk(client, limit=limit)
    assert rows == MANDI_ROWS  # all 8, none repeated, none skipped, in order (duplicates in the data stay duplicated)
    assert len(pages) == math.ceil(8 / limit)
    assert all(p["next_cursor"] for p in pages[:-1]) and pages[-1]["next_cursor"] is None
    assert all(p["count"] == len(p["rows"]) <= limit for p in pages)
    assert {p["snapshot"]["id"] for p in pages} == {seeded.mandi[2].id}


def test_pagination_with_a_page_size_that_divides_the_data_has_no_empty_last_page(client, seeded):
    rows, pages = walk(client, limit=4)
    assert [p["count"] for p in pages] == [4, 4] and len(rows) == 8


def test_pagination_over_a_larger_dataset(env, client):
    seed_snapshot(env.conn, real_entry(AQI), aqi_rows(2500), env.clean)
    rows, pages = walk(client, AQI, limit=1000)
    assert [p["count"] for p in pages] == [1000, 1000, 500] and len(rows) == 2500
    assert len({r["station"] for r in rows}) == 2500  # every station exactly once


def test_pagination_with_filters_walks_only_the_matching_rows_once(client, seeded):
    rows, pages = walk(client, state="Uttar Pradesh", limit=2)
    assert [p["count"] for p in pages] == [2, 1]
    assert keys_of(rows) == keys_of([r for r in MANDI_ROWS if r["state"] == "Uttar Pradesh"])


def test_limit_bounds(client, seeded):
    for bad in (0, -1, 1001, "abc", ""):
        assert client.get(rows_url(), params={"limit": bad}).status_code == 422, bad
    assert client.get(rows_url(), params={"limit": 1000}).status_code == 200
    assert client.get(rows_url(), params={"limit": 1}).json()["count"] == 1


# --- filters actually filter ---------------------------------------------------------

def states(rows):
    return Counter(r["state"] for r in rows)


def test_exact_match_filter_ignores_case_but_never_fuzzy_matches(client, seeded):
    lower = client.get(rows_url(), params={"state": "maharashtra"}).json()
    assert lower["count"] == 1 and lower["rows"][0]["state"] == "Maharashtra"
    assert client.get(rows_url(), params={"state": "MAHARASHTRA"}).json()["count"] == 1
    # the typo'd "Maharastra" row is a different value: not matched, not "fixed"
    assert client.get(rows_url(), params={"state": "Maharastra"}).json()["rows"][0]["market"] == "Kalamna"
    assert client.get(rows_url(), params={"state": "Maha"}).json()["count"] == 0  # no substring matching


def test_filter_results_are_exactly_the_matching_rows(client, seeded):
    cases = {
        ("state", "Uttar Pradesh"): lambda r: r["state"] == "Uttar Pradesh",
        ("commodity", "potato"): lambda r: r["commodity"].lower() == "potato",
        ("grade", "FAQ"): lambda r: r["grade"] == "FAQ",                      # rows with no grade are not "FAQ"
        ("district", "Lucknow"): lambda r: r["district"] == "Lucknow",
        ("market", "Kumily"): lambda r: r["market"] == "Kumily",
    }
    for (column, value), predicate in cases.items():
        got = client.get(rows_url(), params={column: value}).json()["rows"]
        assert keys_of(got) == keys_of([r for r in MANDI_ROWS if predicate(r)]), (column, value)
        assert 0 < len(got) < 8, (column, value)  # it filtered: neither everything nor nothing


def test_repeating_a_filter_is_or_and_different_filters_are_and(client, seeded):
    either = client.get(rows_url(), params=[("state", "Kerala"), ("state", "punjab")]).json()
    assert {r["state"] for r in either["rows"]} == {"Kerala", "Punjab"} and either["count"] == 2
    both = client.get(rows_url(), params={"state": "Uttar Pradesh", "commodity": "Onion"}).json()
    assert both["count"] == 1 and both["rows"][0]["market"] == "Sirathu"
    none = client.get(rows_url(), params={"state": "Kerala", "commodity": "Onion"}).json()
    assert none["count"] == 0 and none["rows"] == [] and none["next_cursor"] is None


def test_a_filter_matching_nothing_is_an_empty_page_not_an_error(client, seeded):
    body = client.get(rows_url(), params={"state": "Goa"}).json()
    assert (body["count"], body["rows"], body["next_cursor"]) == (0, [], None)
    assert_attributed(body)


def test_date_range_filters_on_the_date_column(client, seeded):
    def dates(**params):
        return sorted(r["arrival_date"] for r in client.get(rows_url(), params=params).json()["rows"])

    assert dates(**{"from": "2024-01-06", "to": "2024-01-07"}) == ["2024-01-06", "2024-01-07"]
    assert dates(**{"from": "2024-01-06"}) == ["2024-01-06", "2024-01-07"]
    assert dates(to="2024-01-05") == ["2024-01-05"] * 4                       # inclusive; undated rows are excluded
    assert dates(**{"from": "2024-01-05", "to": "2024-01-05"}) == ["2024-01-05"] * 4
    assert dates(**{"from": "2024-02-01"}) == [] and dates(to="2023-12-31") == []
    everything = client.get(rows_url()).json()["rows"]
    assert len(everything) == 8 and sum(r["arrival_date"] is not None for r in everything) == 6  # 2 rows have no date


def test_date_range_combines_with_exact_filters_and_pagination(client, seeded):
    rows, pages = walk(client, **{"state": "uttar pradesh", "from": "2024-01-05", "to": "2024-01-05", "limit": 2})
    assert len(rows) == 3 and [p["count"] for p in pages] == [2, 1]


def test_datetime_ranges_cover_whole_days(client, seeded):
    def count(**params):
        return client.get(rows_url(AQI), params=params).json()["count"]

    assert count() == 11
    assert count(**{"from": "2026-12-07", "to": "2026-12-07"}) == 7   # 4 rows have no timestamp; 22:00 is still "to" day
    assert count(**{"from": "2026-12-08"}) == 0
    assert count(to="2026-12-06") == 0
    assert count(to="2026-12-07") == 7


def test_aqi_filters(client, seeded):
    def got(**params):
        return client.get(rows_url(AQI), params=params).json()["rows"]

    assert {r["station"] for r in got(pollutant_id="pm2.5")} == {"Anand Vihar, Delhi - DPCC", "Ballygunge, Kolkata - WBPCB"}
    assert [r["station"] for r in got(aqi_category="very poor")] == ["Anand Vihar, Delhi - DPCC"]
    assert len(got(state="Delhi", city="delhi")) == 1
    assert got(state="Delhi", city="Mumbai") == []


@pytest.mark.parametrize(
    ("params", "needle"),
    [
        ({"stat": "UP"}, "unknown filter 'stat'"),                  # a typo must not return the whole dataset
        ({"min_price": "5"}, "unknown filter 'min_price'"),          # numeric columns are not filterable
        ({"arrival_date": "2024-01-05"}, "unknown filter 'arrival_date'"),  # use from / to
        ({"state": ""}, "non-empty value"),
        ({"state": "  "}, "non-empty value"),
        ({"from": "2024-01-07", "to": "2024-01-06"}, "after 'to'"),
    ],
)
def test_invalid_filters_are_422_with_a_reason_never_ignored(client, seeded, params, needle):
    response = client.get(rows_url(), params=params)
    assert response.status_code == 422 and needle in response.json()["detail"]


def test_the_unknown_filter_message_lists_the_valid_ones(client, seeded):
    detail = client.get(rows_url(), params={"stat": "UP"}).json()["detail"]
    for column in ("state", "district", "market", "commodity", "variety", "grade"):
        assert column in detail


def test_malformed_dates_are_422(client, seeded):
    for bad in ("2024-13-01", "05/01/2024", "yesterday", "2024-01-5x"):
        assert client.get(rows_url(), params={"from": bad}).status_code == 422, bad
        assert client.get(rows_url(), params={"to": bad}).status_code == 422, bad


def test_too_many_filter_values_are_refused(client, seeded):
    response = client.get(rows_url(), params=[("state", f"S{i}") for i in range(51)])
    assert response.status_code == 422 and "at most 50" in response.json()["detail"]


def test_filter_values_are_data_not_sql(client, seeded):
    for hostile in ("'; DROP TABLE snapshots; --", "x') OR 1=1 --", "%", "_", "a\"b", "*", "[a-z]"):
        response = client.get(rows_url(), params={"state": hostile})
        assert response.status_code == 200 and response.json()["count"] == 0, hostile
    assert client.get(rows_url()).json()["count"] == 8  # and everything is still there


# --- cursors ----------------------------------------------------------------------------

NO_FILTER = RowFilter().fingerprint()  # the fingerprint of a request with no filters at all


def forge(**fields):
    """A cursor as a hostile client could hand-craft it (same encoding the API uses)."""
    return base64.urlsafe_b64encode(json.dumps({"v": 1, **fields}).encode()).decode().rstrip("=")


def test_a_cursor_stays_on_its_snapshot_even_if_a_newer_one_lands_mid_walk(client, env, seeded):
    first = client.get(rows_url(), params={"limit": 3}).json()
    old_id = first["snapshot"]["id"]
    assert old_id == seeded.mandi[2].id

    changed = [dict(r) for r in golden_clean(MANDI)]
    for row in changed:
        row["modal_price"] = 9999.0  # a different version of every row
    new = seed_snapshot(env.conn, real_entry(MANDI), changed, env.clean)

    rest, cursor = [], first["next_cursor"]
    while cursor:
        page = client.get(rows_url(), params={"limit": 3, "cursor": cursor}).json()
        assert page["snapshot"]["id"] == old_id          # still the version the walk started on
        rest.extend(page["rows"])
        cursor = page["next_cursor"]
    assert first["rows"] + rest == MANDI_ROWS             # a consistent walk: nothing skipped or repeated
    fresh = client.get(rows_url()).json()
    assert fresh["snapshot"]["id"] == new.id and {r["modal_price"] for r in fresh["rows"]} == {9999.0}


@pytest.mark.parametrize(
    "cursor",
    [
        "not-a-cursor!!", "", "e30", "bm90LWpzb24",                      # not base64 / empty / "{}" / "not-json"
        forge(k="rows", s=1, r=0, f="x"),                                # right shape, wrong filter fingerprint
        forge(k="snapshots", b=3),                                       # a snapshots cursor on the rows endpoint
        forge(k="rows", s=True, r=0, f=NO_FILTER), forge(k="rows", s="1", r=0, f=NO_FILTER),   # ints only
        forge(k="rows", s=1, r=-5, f=NO_FILTER), forge(k="rows", s=2 ** 70, r=0, f=NO_FILTER),  # in range only
        forge(k="rows", s=0, r=0, f=NO_FILTER), forge(k="rows", r=0, f=NO_FILTER),              # snapshot ids start at 1
        forge(v=2, k="rows", s=1, r=0, f=NO_FILTER),                     # an unknown cursor version
    ],
)
def test_bad_cursors_are_400(client, seeded, cursor):
    response = client.get(rows_url(), params={"cursor": cursor})
    assert response.status_code == 400 and "cursor" in response.json()["detail"]


def test_a_cursor_for_another_snapshot_id_or_dataset_is_refused(client, seeded):
    page = client.get(rows_url(), params={"limit": 2}).json()
    cursor = page["next_cursor"]
    # the same cursor on the AQI dataset: that snapshot id belongs to mandi
    assert client.get(rows_url(AQI), params={"cursor": cursor}).status_code == 400
    # a hand-edited snapshot id that exists nowhere
    fp = cursor_codec.decode(cursor)["f"]
    assert client.get(rows_url(), params={"cursor": forge(k="rows", s=99999, r=0, f=fp)}).status_code == 400


def test_a_cursor_cannot_be_reused_with_different_filters(client, seeded):
    cursor = client.get(rows_url(), params={"limit": 2, "state": "Uttar Pradesh"}).json()["next_cursor"]
    assert cursor
    same = client.get(rows_url(), params={"limit": 2, "state": "uttar pradesh", "cursor": cursor})
    assert same.status_code == 400  # even a re-cased value is a different filter text
    other = client.get(rows_url(), params={"limit": 2, "state": "Kerala", "cursor": cursor})
    assert other.status_code == 400 and "different filters" in other.json()["detail"]
    none = client.get(rows_url(), params={"limit": 2, "cursor": cursor})
    assert none.status_code == 400
    ok = client.get(rows_url(), params={"limit": 2, "state": "Uttar Pradesh", "cursor": cursor})
    assert ok.status_code == 200


# --- before the first successful run ------------------------------------------------------

def test_a_dataset_with_no_snapshot_yet_is_an_honest_empty_answer(client, env):
    rows = client.get(rows_url()).json()
    assert rows["snapshot"] is None and rows["rows"] == [] and rows["count"] == 0 and rows["next_cursor"] is None
    assert_attributed(rows, real_entry(MANDI))
    history = client.get(f"/v1/datasets/{MANDI}/snapshots").json()
    assert history["count"] == 0 and history["snapshots"] == []
    assert_attributed(history, real_entry(MANDI))
    detail = client.get(f"/v1/datasets/{MANDI}").json()
    assert detail["latest_snapshot"] is None
    assert_attributed(detail, real_entry(MANDI))


def test_a_known_dataset_row_in_the_catalogue_without_snapshots_behaves_the_same(client, env):
    from api_helpers import dataset_id_of

    dataset_id_of(env.conn, real_entry(MANDI))  # catalogue row exists, no snapshot
    assert client.get(rows_url()).json()["rows"] == []


# --- GET /v1/datasets/{slug}/snapshots -------------------------------------------------------

def test_snapshot_history_lists_every_version_newest_first(client, seeded):
    body = client.get(f"/v1/datasets/{MANDI}/snapshots").json()
    a, b, a_again = seeded.mandi
    assert [s["id"] for s in body["snapshots"]] == [a_again.id, b.id, a.id] and body["count"] == 3
    assert [s["is_latest"] for s in body["snapshots"]] == [True, False, False]
    assert [s["content_hash"] for s in body["snapshots"]] == [a.content_hash, b.content_hash, a.content_hash]
    assert all(s["row_count"] == 8 for s in body["snapshots"])
    assert body["next_cursor"] is None
    assert_attributed(body, real_entry(MANDI))


def test_snapshot_entries_expose_no_server_paths(client, seeded):
    body = client.get(f"/v1/datasets/{MANDI}/snapshots").json()
    assert all(set(s) == {"id", "content_hash", "row_count", "created_at", "is_sample", "is_latest"} for s in body["snapshots"])
    assert "parquet" not in json.dumps(body) and str(seeded.mandi[0].parquet_path) not in json.dumps(body)


def test_snapshot_history_paginates(client, seeded):
    first = client.get(f"/v1/datasets/{MANDI}/snapshots", params={"limit": 2}).json()
    assert first["count"] == 2 and first["next_cursor"]
    second = client.get(f"/v1/datasets/{MANDI}/snapshots", params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert second["count"] == 1 and second["next_cursor"] is None
    assert [s["id"] for s in first["snapshots"] + second["snapshots"]] == [s.id for s in reversed(seeded.mandi)]
    assert second["snapshots"][0]["is_latest"] is False


def test_snapshot_history_is_per_dataset(client, seeded):
    assert [s["id"] for s in client.get(f"/v1/datasets/{AQI}/snapshots").json()["snapshots"]] == [seeded.aqi.id]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 501}, {"limit": "x"}])
def test_snapshot_limit_bounds(client, seeded, params):
    assert client.get(f"/v1/datasets/{MANDI}/snapshots", params=params).status_code == 422


@pytest.mark.parametrize("cursor", ["garbage!!", forge(k="rows", s=1, r=0, f="x"), forge(k="snapshots", b=0),
                                    forge(k="snapshots", b="3")])
def test_bad_snapshot_cursors_are_400(client, seeded, cursor):
    assert client.get(f"/v1/datasets/{MANDI}/snapshots", params={"cursor": cursor}).status_code == 400


# --- provenance on every response shape --------------------------------------------------------

def test_source_licence_and_attribution_are_present_in_every_response_shape(client, seeded):
    shapes = {
        "list": client.get("/v1/datasets"),
        "detail": client.get(f"/v1/datasets/{AQI}"),
        "rows": client.get(rows_url(AQI)),
        "rows-empty-filter": client.get(rows_url(AQI), params={"state": "Goa"}),
        "rows-page-2": None,
        "snapshots": client.get(f"/v1/datasets/{AQI}/snapshots"),
    }
    first = client.get(rows_url(AQI), params={"limit": 4}).json()
    shapes["rows-page-2"] = client.get(rows_url(AQI), params={"limit": 4, "cursor": first["next_cursor"]})
    for name, response in shapes.items():
        assert response.status_code == 200, name
        assert_attributed(response.json())
    assert real_entry(AQI).attribution == shapes["detail"].json()["attribution"]


def test_the_openapi_schema_requires_the_three_fields_on_every_success_model(client):
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    for name in ("DatasetList", "DatasetDetail", "DatasetSummary", "RowsResponse", "SnapshotList"):
        required = set(schemas[name]["required"])
        assert {"source", "licence", "attribution"} <= required, name


# --- failure modes: a bad snapshot file is a 503, never a 500 or a wrong answer -----------------

def test_a_missing_snapshot_file_is_a_503_with_a_generic_message(client, env, seeded):
    for path in env.clean.rglob("*.parquet"):
        path.unlink()
    for url in (rows_url(), f"/datasets/{MANDI}", f"/datasets/{MANDI}.csv"):
        response = client.get(url)
        assert response.status_code == 503, url
        assert "temporarily unavailable" in response.json()["detail"]
        assert str(env.clean) not in response.text  # no server paths in public errors


def test_a_corrupt_snapshot_file_is_a_503(client, env, seeded):
    for path in env.clean.rglob("*.parquet"):
        path.write_bytes(b"this is not parquet")
    assert client.get(rows_url()).status_code == 503
    assert client.get(f"/datasets/{MANDI}.csv").status_code == 503


def test_a_poisoned_snapshot_path_cannot_read_outside_the_clean_zone(client, env, seeded):
    outside = env.tmp / "secret.parquet"
    shutil.copy(next(env.clean.rglob("*.parquet")), outside)
    with env.conn.cursor() as cur:
        cur.execute("UPDATE snapshots SET parquet_path = %s", ("../secret.parquet",))
    env.conn.commit()
    assert client.get(rows_url()).status_code == 503
    assert client.get(f"/datasets/{MANDI}.csv").status_code == 503


# One failure contract on EVERY path that reads a snapshot file (rows via DuckDB, the page via DuckDB, the CSV
# via pyarrow): the same 503, the same fixed body, nothing from the library or the server in it.
SNAPSHOT_DAMAGE = {
    "garbage": lambda path: path.write_bytes(b"this is not parquet"),
    "empty": lambda path: path.write_bytes(b""),
    "truncated": lambda path: path.write_bytes(path.read_bytes()[: path.stat().st_size // 2]),
    "wrong-columns": lambda path: pq.write_table(pa.table({"unrelated": [1, 2, 3]}), path),  # valid Parquet, wrong dataset
    "deleted": lambda path: path.unlink(),
}
READ_PATHS = {"v1-rows": f"/v1/datasets/{MANDI}/rows", "html-page": f"/datasets/{MANDI}", "csv-download": f"/datasets/{MANDI}.csv"}


def damage_every_snapshot_file(env, kind: str) -> None:
    files = list(env.clean.rglob("*.parquet"))
    assert files
    for file in files:
        SNAPSHOT_DAMAGE[kind](file)


@pytest.mark.parametrize("read_path", sorted(READ_PATHS))
@pytest.mark.parametrize("damage", sorted(SNAPSHOT_DAMAGE))
def test_every_read_path_answers_503_for_every_kind_of_damaged_snapshot(client, env, seeded, damage, read_path):
    damage_every_snapshot_file(env, damage)
    response = client.get(READ_PATHS[read_path])
    assert response.status_code == 503
    assert response.json() == {"detail": "this dataset's data is temporarily unavailable"}  # one fixed body, whatever broke
    for internal in (str(env.clean), ".parquet", "arrow", "duckdb", "magic", "footer", "Traceback"):
        assert internal.lower() not in response.text.lower(), internal


def test_an_unreadable_snapshot_is_logged_with_the_dataset_and_the_real_cause_once_per_request(client, env, seeded, caplog):
    damage_every_snapshot_file(env, "garbage")
    with caplog.at_level(logging.ERROR, logger="bharatdata.api.deps"):
        for url in READ_PATHS.values():
            assert client.get(url).status_code == 503
    records = [r for r in caplog.records if r.name == "bharatdata.api.deps" and r.levelno == logging.ERROR]
    assert len(records) == len(READ_PATHS)  # nothing swallowed, nothing logged twice
    for record in records:
        assert MANDI in record.getMessage() and "SnapshotUnavailable" in record.getMessage()
        assert ".parquet" in record.getMessage()  # the file the operator has to look at


def test_a_cursor_into_a_snapshot_whose_file_is_damaged_is_a_503_too(client, env, seeded):
    first = client.get(rows_url(), params={"limit": 3}).json()
    assert first["next_cursor"]
    damage_every_snapshot_file(env, "truncated")
    assert client.get(rows_url(), params={"limit": 3, "cursor": first["next_cursor"]}).status_code == 503


def test_damage_to_an_old_snapshot_does_not_touch_the_latest(client, env, seeded):
    (env.clean / seeded.mandi[0].parquet_path).write_bytes(b"this is not parquet")  # the oldest of the three
    assert client.get(rows_url()).status_code == 200
    assert client.get(f"/datasets/{MANDI}").status_code == 200
    assert client.get(f"/datasets/{MANDI}.csv").status_code == 200


def test_an_unreachable_database_is_a_503_that_leaks_no_connection_details(client, env, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secretuser:secretpw@127.0.0.1:1/secretdb")
    for url in (rows_url(), "/v1/datasets", f"/v1/datasets/{MANDI}/snapshots", f"/datasets/{MANDI}", f"/datasets/{MANDI}.csv"):
        response = client.get(url)
        assert response.status_code == 503, url
        assert "temporarily unavailable" in response.text
        assert not {"secretuser", "secretpw", "secretdb", "127.0.0.1"} & set(response.text.replace('"', " ").split())
        assert "secretpw" not in response.text and "secretdb" not in response.text
    assert client.get("/health").status_code == 200  # liveness does not depend on the database


# --- the registry the API reads ----------------------------------------------------------------

@pytest.fixture
def registry_copy(env, monkeypatch):
    target = env.tmp / "registry"
    shutil.copytree(REGISTRY_DIR, target)
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(target))
    return target


def test_an_edit_to_the_registry_is_picked_up_without_a_restart(client, registry_copy):
    assert client.get(f"/v1/datasets/{AQI}").json()["title"] == "Real-time Air Quality by Station"
    path = registry_copy / f"{AQI}.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("title: Real-time Air Quality by Station",
                                                              "title: Air Quality, Station by Station"), encoding="utf-8")
    assert client.get(f"/v1/datasets/{AQI}").json()["title"] == "Air Quality, Station by Station"


def test_unpublishing_a_dataset_takes_it_off_the_api(client, registry_copy):
    assert client.get(f"/v1/datasets/{AQI}").status_code == 200
    path = registry_copy / f"{AQI}.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("published: true", "published: false"), encoding="utf-8")
    assert client.get(f"/v1/datasets/{AQI}").status_code == 404
    assert [d["slug"] for d in client.get("/v1/datasets").json()["datasets"]] == [MANDI]


def test_publishing_a_dataset_exposes_it(client, registry_copy):
    path = registry_copy / "pincode-directory.yaml"
    assert client.get("/v1/datasets/pincode-directory").status_code == 404
    path.write_text(path.read_text(encoding="utf-8").replace("licence: GODL-India", "published: true\nlicence: GODL-India"),
                    encoding="utf-8")
    assert client.get("/v1/datasets/pincode-directory").status_code == 200


def test_a_broken_registry_is_a_503_with_no_internals_and_recovers(client, registry_copy):
    path = registry_copy / f"{MANDI}.yaml"
    good = path.read_text(encoding="utf-8")
    path.write_text("slug: not-the-file-name\n", encoding="utf-8")
    for url in ("/v1/datasets", f"/v1/datasets/{MANDI}", f"/datasets/{MANDI}"):
        response = client.get(url)
        assert response.status_code == 503, url
        assert "catalogue is temporarily unavailable" in response.text and "not-the-file-name" not in response.text
    path.write_text(good, encoding="utf-8")
    assert client.get(f"/v1/datasets/{MANDI}").status_code == 200


def test_the_registry_cache_is_keyed_by_content_not_just_by_directory(registry_copy):
    first = deps.get_registry()
    assert deps.get_registry() is first  # unchanged files: the very same loaded registry, no re-parse
    path = registry_copy / f"{AQI}.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "\n# touched\n", encoding="utf-8")
    assert deps.get_registry() is not first


# --- the whole product loop, from mocked fetch to API response ------------------------------------

def test_end_to_end_mocked_fetch_clean_snapshot_then_serve(env, client, mocked_http, monkeypatch):
    import responses

    from conftest import FIXTURE_RESOURCE_ID, FIXTURE_URL_RE
    from bharatdata.ingest.worker import run_logged_fetch

    monkeypatch.setenv("BHARATDATA_RAW_DIR", str(env.tmp / "raw"))
    monkeypatch.setenv("DATA_GOV_IN_API_KEY", "test-key-not-real")
    entry = real_entry(AQI).model_copy(update={"resource_id": FIXTURE_RESOURCE_ID, "resource_id_status": "VERIFIED"})
    raw = json.loads((REGISTRY_DIR.parent / "tests" / "golden" / AQI / "raw.json").read_text(encoding="utf-8"))
    mocked_http.add(responses.GET, FIXTURE_URL_RE, body=json.dumps(raw).encode())

    run_logged_fetch(env.conn, entry)  # fetch -> raw zone -> clean -> snapshot

    body = client.get(rows_url(AQI), params={"state": "uttar pradesh"}).json()
    assert body["count"] == 1 and body["rows"][0]["pollutant_id"] == "NO2"           # cleaned: "UP" -> Uttar Pradesh, "no2" -> NO2
    assert body["rows"][0]["last_update"] == "2026-12-07T10:00:00"                   # cleaned: "07-12-2026 10:00:00"
    assert client.get(rows_url(AQI)).json()["count"] == 11
    assert_attributed(body, real_entry(AQI))
