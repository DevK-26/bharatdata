"""fetch -> raw zone -> clean() -> snapshot, recorded in ONE fetch_runs row.

Real connectors on their golden raw pages, served through mocked HTTP; real Postgres; real Parquet.
Run-log semantics for plain fetch failures are pinned in test_runlog.py and are unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import responses
import yaml

from conftest import FIXTURE_RESOURCE_ID, FIXTURE_URL_RE, REGISTRY_DIR, make_entry
from bharatdata.clean import dispatch
from bharatdata.clean.dispatch import ContractError
from bharatdata.ingest import pipeline, runlog
from bharatdata.ingest.fetcher import FetchRetriesExhausted
from bharatdata.ingest.worker import fetch_dataset_task, run_logged_fetch
from bharatdata.registry import load_registry
from bharatdata.store import parquet, snapshots
from bharatdata.store.content import prepare

GOLDEN = Path(__file__).parent / "golden"
MANDI = "daily-mandi-prices-agmarknet"
AQI = "realtime-aqi-by-station"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("BHARATDATA_RAW_DIR", str(tmp_path / "raw"))
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path / "clean"))
    monkeypatch.setenv("DATA_GOV_IN_API_KEY", "test-key-not-real")


def published(slug: str):
    """The REAL registry entry (real schema, real connector) with the obviously-fake test resource id."""
    real = load_registry(REGISTRY_DIR)[slug]
    assert real.published
    return real.model_copy(update={"resource_id": FIXTURE_RESOURCE_ID, "resource_id_status": "VERIFIED"})


def golden_raw(slug: str) -> dict:
    return json.loads((GOLDEN / slug / "raw.json").read_text(encoding="utf-8"))


def serve(mocked_http, body: dict | bytes, status: int = 200) -> None:
    mocked_http.reset()
    payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    mocked_http.add(responses.GET, FIXTURE_URL_RE, body=payload, status=status)


def runs(conn):
    out = runlog.list_runs(conn, limit=100)
    conn.rollback()
    return out


def snapshot_rows(conn, slug):
    dataset_id = snapshots.dataset_id_for_slug(conn, slug)
    out = snapshots.list_snapshots(conn, dataset_id) if dataset_id else []
    conn.rollback()
    return out


def parquet_files(tmp_path):
    clean = tmp_path / "clean"
    return sorted(clean.rglob("*.parquet")) if clean.exists() else []


# --- success: the chain makes a snapshot -----------------------------------------

@pytest.mark.parametrize("slug", [MANDI, AQI])
def test_successful_chain_creates_a_snapshot_that_holds_the_cleaned_records(
    slug, pg_conn, mocked_http, tmp_path
):
    entry = published(slug)
    serve(mocked_http, golden_raw(slug))
    expected_clean = json.loads((GOLDEN / slug / "expected_clean.json").read_text(encoding="utf-8"))

    result = run_logged_fetch(pg_conn, entry)

    (run,) = runs(pg_conn)
    assert run["status"] == "succeeded" and run["error"] is None
    assert run["records_fetched"] == len(expected_clean) and len(run["raw_paths"]) == 1
    assert result["snapshot"]["status"] == "created"
    (row,) = snapshot_rows(pg_conn, slug)
    assert (row.row_count, row.fetch_run_id, row.id) == (len(expected_clean), run["id"], result["snapshot"]["id"])
    assert row.content_hash == prepare(expected_clean, entry.expected_schema).content_hash  # the golden's hash
    (file,) = parquet_files(tmp_path)
    assert file == tmp_path / "clean" / row.parquet_path
    assert parquet.read_records(file, entry.expected_schema) == prepare(expected_clean, entry.expected_schema).records
    snapshots.verify_snapshot_file(row, entry, tmp_path / "clean")
    assert Path(run["raw_paths"][0]).is_file()  # the raw page is still there, untouched


def test_the_result_reports_what_cleaning_did(pg_conn, mocked_http):
    serve(mocked_http, golden_raw(MANDI))
    result = run_logged_fetch(pg_conn, published(MANDI))
    expected = json.loads((GOLDEN / MANDI / "expected_fixes.json").read_text(encoding="utf-8"))
    clean = result["clean"]
    assert (clean["records_in"], clean["records_out"]) == (8, 8)
    assert clean["fix_counts"] == expected["counts"] and clean["issue_counts"] == expected["issue_counts"]
    assert clean["dropped_fields"] == {"commodity_code": 2} and clean["quality_score"] == 61
    json.dumps(result)  # JSON-safe: it is what the Celery task returns


# --- no change: no second snapshot ------------------------------------------------

def test_unchanged_data_creates_no_second_snapshot(pg_conn, mocked_http, tmp_path):
    entry = published(MANDI)
    serve(mocked_http, golden_raw(MANDI))

    first = run_logged_fetch(pg_conn, entry)
    second = run_logged_fetch(pg_conn, entry)

    assert (first["snapshot"]["status"], second["snapshot"]["status"]) == ("created", "unchanged")
    assert second["snapshot"]["id"] == first["snapshot"]["id"] and second["snapshot"]["content_hash"] == first["snapshot"]["content_hash"]
    assert [r["status"] for r in runs(pg_conn)] == ["succeeded", "succeeded"]  # both runs are logged and succeeded
    assert len(snapshot_rows(pg_conn, MANDI)) == 1 and len(parquet_files(tmp_path)) == 1
    assert len(list((tmp_path / "raw" / MANDI).glob("*.json"))) == 4  # but the raw zone grew: 2 pages + 2 sidecars


def test_a_changed_price_makes_a_second_snapshot_and_the_first_stays_intact(pg_conn, mocked_http, tmp_path):
    entry = published(MANDI)
    serve(mocked_http, golden_raw(MANDI))
    first = run_logged_fetch(pg_conn, entry)

    moved = golden_raw(MANDI)
    moved["records"][0]["min_price"] = "1210"  # one cell moves at the source
    serve(mocked_http, moved)
    second = run_logged_fetch(pg_conn, entry)

    assert second["snapshot"]["status"] == "created" and second["snapshot"]["id"] > first["snapshot"]["id"]
    rows = snapshot_rows(pg_conn, MANDI)
    assert [r.id for r in rows] == [second["snapshot"]["id"], first["snapshot"]["id"]]
    assert len(parquet_files(tmp_path)) == 2
    for row in rows:  # history is downloadable and still verifies against its own hash
        snapshots.verify_snapshot_file(row, entry, tmp_path / "clean")


def test_a_to_b_to_a_through_the_pipeline_is_three_snapshots(pg_conn, mocked_http):
    entry = published(MANDI)
    changed = golden_raw(MANDI)
    changed["records"][0]["modal_price"] = "1400"
    statuses = []
    for body in (golden_raw(MANDI), changed, golden_raw(MANDI)):
        serve(mocked_http, body)
        statuses.append(run_logged_fetch(pg_conn, entry)["snapshot"]["status"])
    assert statuses == ["created", "created", "created"]
    assert len(snapshot_rows(pg_conn, MANDI)) == 3


def test_a_dirty_but_equivalent_source_is_not_a_change(pg_conn, mocked_http):
    """The hash is of CLEANED data: the source re-spelling a value the cleaner maps to the same thing changes nothing."""
    entry = published(MANDI)
    serve(mocked_http, golden_raw(MANDI))
    run_logged_fetch(pg_conn, entry)

    respelled = golden_raw(MANDI)
    respelled["records"][0]["min_price"] = "1,200"     # was "1200"
    respelled["records"][0]["arrival_date"] = "05/01/2024"  # was "2024-01-05"
    respelled["records"].reverse()                      # and the pages came back in another order
    serve(mocked_http, respelled)
    assert run_logged_fetch(pg_conn, entry)["snapshot"]["status"] == "unchanged"


# --- failure: loud, in the run log, never silent -----------------------------------

def test_cleaning_failure_is_logged_as_failed_with_the_error_text(pg_conn, mocked_http, tmp_path):
    entry = published(MANDI)
    serve(mocked_http, {"total": 2, "records": [{"state": "Kerala"}, "this is not a record object"]})

    with pytest.raises(ContractError, match="record 1 is str"):
        run_logged_fetch(pg_conn, entry)

    (run,) = runs(pg_conn)
    assert run["status"] == "failed" and run["finished_at"] is not None
    assert run["error"].startswith("cleaning failed: ContractError:") and "record 1 is str" in run["error"]
    assert run["records_fetched"] == 2 and len(run["raw_paths"]) == 1
    assert Path(run["raw_paths"][0]).is_file()           # the raw page is kept so it can be re-cleaned
    assert snapshot_rows(pg_conn, MANDI) == [] and parquet_files(tmp_path) == []


def test_a_connector_that_raises_is_a_cleaning_failure_too(pg_conn, mocked_http, monkeypatch):
    def broken(records, ctx):
        raise RuntimeError("connector bug on record 3")

    monkeypatch.setitem(dispatch._CONNECTORS, MANDI, broken)
    serve(mocked_http, golden_raw(MANDI))
    with pytest.raises(RuntimeError, match="connector bug"):
        run_logged_fetch(pg_conn, published(MANDI))
    (run,) = runs(pg_conn)
    assert run["status"] == "failed" and run["error"] == "cleaning failed: RuntimeError: connector bug on record 3"


def test_a_published_dataset_without_a_connector_fails_loudly(pg_conn, mocked_http):
    entry = make_entry(slug="no-connector-yet", published=True)
    serve(mocked_http, {"total": 1, "records": [{"id": 1, "name": "x"}]})
    with pytest.raises(ContractError, match="no connector registered for 'no-connector-yet'"):
        run_logged_fetch(pg_conn, entry)
    (run,) = runs(pg_conn)
    assert run["status"] == "failed" and run["error"].startswith("cleaning failed: ContractError")


def test_snapshot_failure_is_logged_as_failed_with_the_error_text(pg_conn, mocked_http, tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("a file where the clean zone should be", encoding="utf-8")
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(blocker))  # cannot create <file>/<slug>/ -> the write fails
    serve(mocked_http, golden_raw(MANDI))

    with pytest.raises(OSError):
        run_logged_fetch(pg_conn, published(MANDI))

    (run,) = runs(pg_conn)
    assert run["status"] == "failed" and run["error"].startswith("snapshot failed: ")
    assert run["records_fetched"] == 8 and len(run["raw_paths"]) == 1
    assert snapshot_rows(pg_conn, MANDI) == []  # the half-done row was rolled back
    # and the connection is still usable: the next good run goes through
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path / "clean"))
    assert run_logged_fetch(pg_conn, published(MANDI))["snapshot"]["status"] == "created"


def test_an_empty_result_fails_the_run_instead_of_replacing_good_data_with_nothing(pg_conn, mocked_http):
    entry = published(MANDI)
    serve(mocked_http, golden_raw(MANDI))
    good = run_logged_fetch(pg_conn, entry)

    serve(mocked_http, {"total": 0, "records": []})  # upstream glitch: HTTP 200 with nothing in it
    with pytest.raises(snapshots.SnapshotError, match="refusing to snapshot 0 records"):
        run_logged_fetch(pg_conn, entry)

    latest, failed = runs(pg_conn)
    assert failed["status"] == "succeeded" and latest["status"] == "failed"  # newest first
    assert latest["error"].startswith("snapshot failed: SnapshotError")
    (only,) = snapshot_rows(pg_conn, MANDI)
    assert only.id == good["snapshot"]["id"]  # the good version is still the latest


def test_a_partial_fetch_is_never_published(pg_conn, mocked_http, tmp_path):
    page = golden_raw(MANDI)
    page["records"] = page["records"][:3]  # what a server honouring limit=3 returns; it still reports total=8
    assert page["total"] == 8
    serve(mocked_http, page)
    with pytest.raises(snapshots.SnapshotError, match="fetch was incomplete"):
        run_logged_fetch(pg_conn, published(MANDI), max_records=3)
    (run,) = runs(pg_conn)
    assert run["status"] == "failed" and run["error"].startswith("snapshot failed: SnapshotError")
    assert "max_records=3" in run["error"] and len(run["raw_paths"]) == 1
    assert snapshot_rows(pg_conn, MANDI) == [] and parquet_files(tmp_path) == []


def test_a_fetch_failure_keeps_its_original_error_text_without_a_stage_prefix(pg_conn, mocked_http, no_sleep):
    mocked_http.add(responses.GET, FIXTURE_URL_RE, status=500)
    with pytest.raises(FetchRetriesExhausted):
        run_logged_fetch(pg_conn, published(MANDI), sleep=no_sleep, max_retries=1)
    (run,) = runs(pg_conn)
    assert run["status"] == "failed" and run["error"].startswith("FetchRetriesExhausted: ")
    assert "failed:" not in run["error"].split(":")[0]


# --- scope: only published datasets go past the raw zone ---------------------------

def test_an_unpublished_dataset_stays_raw_only_and_says_so(pg_conn, mocked_http, tmp_path):
    entry = make_entry()  # published defaults to False
    serve(mocked_http, {"total": 1, "records": [{"id": 1, "name": "x"}]})

    result = run_logged_fetch(pg_conn, entry)

    assert result["clean"] is None
    assert result["snapshot"] == {"status": "skipped", "reason": pipeline.NOT_PUBLISHED_REASON}
    (run,) = runs(pg_conn)
    assert run["status"] == "succeeded" and run["records_fetched"] == 1
    assert snapshot_rows(pg_conn, "fixture-dataset") == [] and parquet_files(tmp_path) == []


def test_the_pincode_connector_exists_but_its_dataset_is_not_served():
    from bharatdata.clean import registered_slugs

    assert "pincode-directory" in registered_slugs()
    assert load_registry(REGISTRY_DIR)["pincode-directory"].published is False


# --- through the actual Celery task ------------------------------------------------

def _registry_dir(tmp_path, slug: str) -> Path:
    """A one-file registry: the real entry for ``slug`` with the fake test resource id set."""
    fields = yaml.safe_load((REGISTRY_DIR / f"{slug}.yaml").read_text(encoding="utf-8"))
    fields.update(resource_id=FIXTURE_RESOURCE_ID, resource_id_status="VERIFIED")
    directory = tmp_path / "registry"
    directory.mkdir()
    (directory / f"{slug}.yaml").write_text(yaml.safe_dump(fields, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return directory


@pytest.fixture
def celery_env(tmp_path, monkeypatch, pg_dsn):
    monkeypatch.setenv("DATABASE_URL", pg_dsn)
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(_registry_dir(tmp_path, AQI)))


def test_celery_task_runs_the_whole_chain_and_a_second_run_changes_nothing(celery_env, pg_conn, mocked_http, tmp_path):
    serve(mocked_http, golden_raw(AQI))

    first = fetch_dataset_task.apply(args=[AQI])
    second = fetch_dataset_task.apply(args=[AQI])

    assert first.successful() and second.successful(), (first.result, second.result)
    assert first.result["snapshot"]["status"] == "created" and second.result["snapshot"]["status"] == "unchanged"
    assert first.result["snapshot"]["row_count"] == 11
    assert [r["status"] for r in runs(pg_conn)] == ["succeeded", "succeeded"]
    assert len(snapshot_rows(pg_conn, AQI)) == 1 and len(parquet_files(tmp_path)) == 1


def test_celery_task_marks_itself_failed_when_cleaning_fails(celery_env, pg_conn, mocked_http):
    serve(mocked_http, {"total": 1, "records": ["not an object"]})

    outcome = fetch_dataset_task.apply(args=[AQI])

    assert outcome.failed() and isinstance(outcome.result, ContractError)
    (run,) = runs(pg_conn)
    assert run["status"] == "failed" and run["error"].startswith("cleaning failed: ContractError")
