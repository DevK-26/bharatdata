"""The sample-data seed: idempotent, self-healing on an ephemeral disk, never over real data, always labelled.

Real Postgres, real Parquet, real DuckDB; no network.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import psycopg2
import pytest
from fastapi.testclient import TestClient

from api_helpers import AQI, MANDI, OUT_OF_SCOPE, golden_clean, real_entry, seed_snapshot
from conftest import REGISTRY_DIR
from bharatdata import seed
from bharatdata.api.main import app
from bharatdata.api.models import SAMPLE_NOTICE
from bharatdata.registry import load_registry
from bharatdata.store.snapshots import (
    SnapshotError, count_snapshots, create_snapshot_if_changed, get_latest_snapshot, resolve_parquet_path,
    restore_snapshot_file, verify_snapshot_file,
)

PUBLISHED = sorted([AQI, MANDI])  # the order the seed (and the registry) uses: by slug


@pytest.fixture
def env(tmp_path, monkeypatch, pg_dsn, pg_conn):
    monkeypatch.setenv("DATABASE_URL", pg_dsn)
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path / "clean"))
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    return SimpleNamespace(conn=pg_conn, clean=tmp_path / "clean", dsn=pg_dsn, tmp=tmp_path, mp=monkeypatch)


def run_seed(env):
    return seed.seed_all(env.conn, load_registry(REGISTRY_DIR), clean_dir=env.clean)


def parquet_files(env):
    return sorted(p.relative_to(env.clean).as_posix() for p in env.clean.rglob("*.parquet"))


def dataset_id_of_slug(conn, slug):
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM datasets WHERE slug = %s", (slug,))
        found = cur.fetchone()[0]
    conn.rollback()  # the snapshot engine insists on an idle connection
    return found


def table_count(conn, table):
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {table}")
        found = cur.fetchone()[0]
    conn.rollback()
    return found


# --- the bundled sample files ------------------------------------------------------------------------------------------

def test_there_is_one_sample_file_per_published_dataset_and_each_says_it_is_sample():
    published = sorted(slug for slug, entry in load_registry(REGISTRY_DIR).items() if entry.published)
    assert published == PUBLISHED  # the scope: exactly these two
    assert sorted(p.stem for p in seed.SAMPLE_DIR.glob("*.json")) == PUBLISHED
    for slug in PUBLISHED:
        document = json.loads((seed.SAMPLE_DIR / f"{slug}.json").read_text(encoding="utf-8"))
        assert document["sample"] is True and "NOT published by the Government of India" in document["note"]
        assert seed.load_sample_records(slug, seed.SAMPLE_DIR) == document["records"] and document["records"]


def test_the_sample_files_are_valid_for_their_declared_schemas(env):
    for outcome in run_seed(env):  # validate_output runs inside: a bad file would raise SeedError
        assert outcome.status == "created"


def test_a_source_file_that_does_not_declare_itself_sample_is_refused(tmp_path):
    (tmp_path / f"{AQI}.json").write_text(json.dumps({"records": [{"x": 1}]}), encoding="utf-8")
    with pytest.raises(seed.SeedError, match='"sample": true'):
        seed.load_sample_records(AQI, tmp_path)
    (tmp_path / f"{AQI}.json").write_text(json.dumps({"sample": False, "records": [{"x": 1}]}), encoding="utf-8")
    with pytest.raises(seed.SeedError, match='"sample": true'):
        seed.load_sample_records(AQI, tmp_path)


@pytest.mark.parametrize("content", ["not json", "[]", '{"sample": true, "records": []}', '{"sample": true, "records": [1]}'])
def test_unusable_source_files_are_refused_with_a_clear_error(tmp_path, content):
    (tmp_path / f"{AQI}.json").write_text(content, encoding="utf-8")
    with pytest.raises(seed.SeedError):
        seed.load_sample_records(AQI, tmp_path)


def test_records_that_break_the_schema_change_nothing(env):
    bad = [{"country": "India"}]  # columns missing
    with pytest.raises(seed.SeedError, match="declared schema"):
        seed.seed_dataset(env.conn, real_entry(AQI), bad, env.clean)
    assert table_count(env.conn, "snapshots") == 0 and parquet_files(env) == []


def test_a_published_dataset_without_a_sample_file_is_skipped_and_the_rest_still_seed(env, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / f"{AQI}.json").write_text((seed.SAMPLE_DIR / f"{AQI}.json").read_text(encoding="utf-8"), encoding="utf-8")
    outcomes = {o.slug: o for o in seed.seed_all(env.conn, load_registry(REGISTRY_DIR), source, env.clean)}
    assert outcomes[AQI].status == "created" and outcomes[MANDI].status == "skipped"
    assert "no sample file" in outcomes[MANDI].detail


# --- loading, idempotency ------------------------------------------------------------------------------------------------

def test_seeding_an_empty_database_creates_one_flagged_snapshot_per_published_dataset(env):
    outcomes = run_seed(env)
    assert [(o.slug, o.status) for o in outcomes] == [(slug, "created") for slug in PUBLISHED]
    for slug in PUBLISHED:
        entry = real_entry(slug)
        dataset_id = dataset_id_of_slug(env.conn, slug)
        snapshot = get_latest_snapshot(env.conn, dataset_id)
        assert snapshot.is_sample is True and count_snapshots(env.conn, dataset_id) == 1
        assert snapshot.row_count == len(seed.load_sample_records(slug, seed.SAMPLE_DIR))
        verify_snapshot_file(snapshot, entry, env.clean)  # the file is there and hashes to what the row says
    # only the published datasets entered the catalogue: the out-of-scope ones are not even rows
    with env.conn.cursor() as cur:
        cur.execute("SELECT slug FROM datasets ORDER BY slug")
        assert [r[0] for r in cur.fetchall()] == PUBLISHED
        assert not set(OUT_OF_SCOPE) & set(PUBLISHED)


def test_running_the_seed_again_changes_nothing(env):
    run_seed(env)
    before = (table_count(env.conn, "snapshots"), table_count(env.conn, "datasets"), parquet_files(env))
    with env.conn.cursor() as cur:
        cur.execute("SELECT id, created_at FROM snapshots ORDER BY id")
        stamps = cur.fetchall()
    env.conn.rollback()
    for _ in range(2):
        outcomes = run_seed(env)
        assert {o.status for o in outcomes} == {"unchanged"}
    assert (table_count(env.conn, "snapshots"), table_count(env.conn, "datasets"), parquet_files(env)) == before
    with env.conn.cursor() as cur:
        cur.execute("SELECT id, created_at FROM snapshots ORDER BY id")
        assert cur.fetchall() == stamps  # same rows, not re-created look-alikes
    env.conn.rollback()


def test_a_wiped_disk_is_repaired_from_the_row_without_a_new_snapshot(env):
    run_seed(env)
    names = parquet_files(env)
    for file in env.clean.rglob("*.parquet"):
        file.unlink()
    outcomes = run_seed(env)
    assert {o.status for o in outcomes} == {"restored"}
    assert parquet_files(env) == names  # the very file names the rows record
    assert table_count(env.conn, "snapshots") == 2  # still one per dataset
    assert {o.status for o in run_seed(env)} == {"unchanged"}  # and the repair is itself idempotent


def test_restoring_refuses_records_that_are_not_what_the_row_recorded(env):
    run_seed(env)
    entry = real_entry(MANDI)
    snapshot = get_latest_snapshot(env.conn, dataset_id_of_slug(env.conn, MANDI))
    path = resolve_parquet_path(env.clean, snapshot.parquet_path)
    path.unlink()
    altered = [dict(r) for r in seed.load_sample_records(MANDI, seed.SAMPLE_DIR)]
    altered[0]["modal_price"] = 99999.0
    with pytest.raises(SnapshotError, match="refusing to write a different dataset"):
        restore_snapshot_file(snapshot, entry, altered, env.clean)
    assert not path.exists()


def test_restoring_leaves_an_existing_file_alone(env):
    run_seed(env)
    entry = real_entry(AQI)
    snapshot = get_latest_snapshot(env.conn, dataset_id_of_slug(env.conn, AQI))
    assert restore_snapshot_file(snapshot, entry, seed.load_sample_records(AQI, seed.SAMPLE_DIR), env.clean) is False


def test_a_changed_sample_file_supersedes_the_old_sample_as_a_new_flagged_version(env, tmp_path):
    run_seed(env)
    source = tmp_path / "source"
    source.mkdir()
    document = json.loads((seed.SAMPLE_DIR / f"{MANDI}.json").read_text(encoding="utf-8"))
    document["records"][0]["modal_price"] = 4242.0
    (source / f"{MANDI}.json").write_text(json.dumps(document), encoding="utf-8")
    (source / f"{AQI}.json").write_text((seed.SAMPLE_DIR / f"{AQI}.json").read_text(encoding="utf-8"), encoding="utf-8")
    outcomes = {o.slug: o.status for o in seed.seed_all(env.conn, load_registry(REGISTRY_DIR), source, env.clean)}
    assert outcomes == {AQI: "unchanged", MANDI: "created"}
    with env.conn.cursor() as cur:
        cur.execute("SELECT count(*), bool_and(is_sample) FROM snapshots")
        assert cur.fetchone() == (3, True)


# --- never over real data ----------------------------------------------------------------------------------------------------

def test_sample_data_never_replaces_real_data(env):
    entry = real_entry(MANDI)
    real = seed_snapshot(env.conn, entry, golden_clean(MANDI), env.clean)  # a normal, unflagged snapshot
    assert real.is_sample is False
    outcomes = {o.slug: o for o in run_seed(env)}
    assert outcomes[MANDI].status == "skipped" and "non-sample" in outcomes[MANDI].detail
    assert outcomes[AQI].status == "created"
    assert get_latest_snapshot(env.conn, real.dataset_id).id == real.id
    assert count_snapshots(env.conn, real.dataset_id) == 1


def test_real_data_arriving_after_the_sample_becomes_the_latest_and_the_label_goes_with_it(env):
    run_seed(env)
    entry = real_entry(AQI)
    dataset_id = dataset_id_of_slug(env.conn, AQI)
    real_rows = golden_clean(AQI)[:3]
    result = create_snapshot_if_changed(env.conn, dataset_id=dataset_id, entry=entry, records=real_rows, clean_dir=env.clean)
    assert result.created and result.snapshot.is_sample is False
    assert {o.slug: o.status for o in run_seed(env)}[AQI] == "skipped"  # the sample does not come back
    body = TestClient(app).get(f"/v1/datasets/{AQI}").json()
    assert body["latest_snapshot"]["is_sample"] is False and body["data_notice"] is None


# --- the label reaches every surface -------------------------------------------------------------------------------------------

def test_every_surface_says_sample_data_is_sample(env):
    run_seed(env)
    client = TestClient(app)
    listing = client.get("/v1/datasets").json()
    assert all(d["latest_snapshot"]["is_sample"] is True and d["data_notice"] == SAMPLE_NOTICE for d in listing["datasets"])
    detail = client.get(f"/v1/datasets/{AQI}").json()
    assert detail["data_notice"] == SAMPLE_NOTICE and detail["latest_snapshot"]["is_sample"] is True
    rows = client.get(f"/v1/datasets/{AQI}/rows").json()
    assert rows["data_notice"] == SAMPLE_NOTICE and rows["snapshot"]["is_sample"] is True and rows["count"] > 0
    history = client.get(f"/v1/datasets/{AQI}/snapshots").json()
    assert all(s["is_sample"] is True for s in history["snapshots"])
    assert rows["licence"]["id"] == "GODL-India" and rows["attribution"]  # provenance is still there
    page = client.get(f"/datasets/{AQI}")
    assert SAMPLE_NOTICE in page.text and 'class="sample"' in page.text
    assert '<meta name="robots" content="noindex">' in page.text and "<title>SAMPLE DATA: " in page.text
    csv = client.get(f"/datasets/{AQI}.csv")
    assert csv.headers["X-Sample-Data"] == "true" and "-SAMPLE-" in csv.headers["Content-Disposition"]


def test_real_data_carries_no_sample_label_anywhere(env):
    seed_snapshot(env.conn, real_entry(AQI), golden_clean(AQI), env.clean)
    client = TestClient(app)
    rows = client.get(f"/v1/datasets/{AQI}/rows").json()
    assert rows["data_notice"] is None and rows["snapshot"]["is_sample"] is False
    page = client.get(f"/datasets/{AQI}")
    assert "SAMPLE" not in page.text and "noindex" not in page.text
    csv = client.get(f"/datasets/{AQI}.csv")
    assert csv.headers["X-Sample-Data"] == "false" and "SAMPLE" not in csv.headers["Content-Disposition"]


def test_the_api_serves_the_seeded_rows_after_a_disk_wipe_and_reseed(env):
    run_seed(env)
    for file in env.clean.rglob("*.parquet"):
        file.unlink()
    client = TestClient(app)
    assert client.get(f"/v1/datasets/{MANDI}/rows").status_code == 503  # the row without its file
    run_seed(env)
    response = client.get(f"/v1/datasets/{MANDI}/rows")
    assert response.status_code == 200 and response.json()["count"] == len(golden_clean(MANDI))


# --- schema ----------------------------------------------------------------------------------------------------------------------

def test_init_schema_loads_the_schema_once_and_leaves_an_existing_one_alone(pg_dsn_no_schema):
    conn = psycopg2.connect(pg_dsn_no_schema)
    try:
        assert seed.init_schema(conn) is True
        with conn.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'snapshots'")
            assert "is_sample" in {r[0] for r in cur.fetchall()}
        conn.rollback()
        assert seed.init_schema(conn) is False  # never re-run over an existing schema
    finally:
        conn.close()


def test_a_missing_schema_file_is_a_clear_error(pg_dsn_no_schema, tmp_path):
    conn = psycopg2.connect(pg_dsn_no_schema)
    try:
        with pytest.raises(seed.SeedError, match="--schema"):
            seed.init_schema(conn, tmp_path / "nope.sql")
    finally:
        conn.close()


def test_the_migration_adds_the_column_to_an_older_database_and_is_safe_to_repeat(pg_dsn):
    from conftest import REPO_ROOT

    migration = (REPO_ROOT / "db" / "migrations" / "20261224_snapshots_is_sample.sql").read_text(encoding="utf-8")
    conn = psycopg2.connect(pg_dsn)
    try:
        with conn, conn.cursor() as cur:
            cur.execute("ALTER TABLE snapshots DROP COLUMN is_sample")  # an old database
            cur.execute(migration)
            cur.execute(migration)  # twice: IF NOT EXISTS
            cur.execute("SELECT column_default FROM information_schema.columns WHERE table_name='snapshots' AND column_name='is_sample'")
            assert cur.fetchone()[0] == "false"
    finally:
        conn.close()


# --- the command line ----------------------------------------------------------------------------------------------------------------

def test_the_command_initialises_seeds_and_says_it_is_sample(pg_dsn_no_schema, tmp_path, capsys):
    clean = tmp_path / "clean"
    args = ["--database-url", pg_dsn_no_schema, "--clean-dir", str(clean), "--registry", str(REGISTRY_DIR)]
    assert seed.main([*args, "--init-schema"]) == 0
    first = capsys.readouterr().out
    assert "schema: loaded" in first and f"{AQI}: created" in first and f"{MANDI}: created" in first
    assert "SAMPLE DATA" in first and "NOT published by the Government of India" in first
    assert seed.main([*args, "--init-schema"]) == 0  # the second run
    second = capsys.readouterr().out
    assert "already present" in second and "created" not in second and second.count("unchanged") == 2


def test_the_command_without_a_schema_fails_cleanly_and_without_a_traceback(pg_dsn_no_schema, tmp_path, capsys):
    code = seed.main(["--database-url", pg_dsn_no_schema, "--clean-dir", str(tmp_path), "--registry", str(REGISTRY_DIR)])
    assert code == 2 and "seed failed" in capsys.readouterr().err


def test_the_command_reports_a_missing_or_unreachable_database(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert seed.main(["--registry", str(REGISTRY_DIR)]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err
    assert seed.main(["--database-url", "postgresql://u:secretpw@127.0.0.1:1/x", "--registry", str(REGISTRY_DIR)]) == 2
    assert "secretpw" not in capsys.readouterr().err


# --- boot-time repair -----------------------------------------------------------------------------------------------------------------

def test_seed_on_start_seeds_and_repairs_using_the_environment(env):
    outcomes = seed.seed_on_start(sleep=lambda s: None)
    assert [o.status for o in outcomes] == ["created", "created"]
    for file in env.clean.rglob("*.parquet"):
        file.unlink()
    assert [o.status for o in seed.seed_on_start(sleep=lambda s: None)] == ["restored", "restored"]


def test_seed_on_start_never_raises_and_retries_a_database_that_is_down(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secretuser:secretpw@127.0.0.1:1/secretdb")
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path))
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    waits = []
    assert seed.seed_on_start(attempts=3, delay=7.0, sleep=waits.append) is None
    assert waits == [7.0, 7.0]  # waited between the attempts, not after the last


def test_seed_on_start_does_not_retry_when_no_database_is_configured(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    waits = []
    assert seed.seed_on_start(sleep=waits.append) is None and waits == []


def test_seed_on_start_does_not_leak_the_connection_string_into_the_log(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secretuser:secretpw@127.0.0.1:1/secretdb")
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    with caplog.at_level("WARNING"):
        seed.seed_on_start(attempts=1, sleep=lambda s: None)
    assert "secretpw" not in caplog.text and "attempt 1 of 1 failed" in caplog.text
