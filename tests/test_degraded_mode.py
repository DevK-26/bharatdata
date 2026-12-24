"""The API must boot and answer honestly when its dependencies are missing, empty or down.

Real Postgres (the throwaway one from conftest) for every case where the database exists; an unreachable port for
"down"; a fake in-process Redis for "present". Nothing here touches the network.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import psycopg2
import pytest
from fastapi.testclient import TestClient

from api_helpers import AQI, MANDI, seed_golden
from conftest import REGISTRY_DIR
from fake_redis import install as install_fake_redis
from bharatdata.api import health
from bharatdata.api.main import app

SECRET_URL = "postgresql://secretuser:secretpw@127.0.0.1:1/secretdb"  # port 1: refuses at once, nothing listens
SECRET_REDIS = "redis://:redispw@127.0.0.1:1/0"
LEAKS = ("secretuser", "secretpw", "secretdb", "redispw", "127.0.0.1", "postgresql://", "redis://")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("BHARATDATA_CLEAN_DIR", str(tmp_path / "clean"))
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    return SimpleNamespace(clean=tmp_path / "clean", mp=monkeypatch)


@pytest.fixture
def client():
    return TestClient(app)


def no_leaks(text: str) -> None:
    for leak in LEAKS:
        assert leak not in text, leak


# --- the process boots and the docs work with NOTHING configured ---------------------------------------------

def test_docs_and_openapi_answer_with_no_database_and_no_redis(env, client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    health_body = client.get("/health").json()
    assert health_body["status"] == "degraded"
    assert health_body["dependencies"] == {"database": "not_configured", "redis": "not_configured"}


def test_endpoints_that_need_the_database_answer_a_clean_503_not_a_traceback(env, client):
    for url in ("/v1/datasets", f"/v1/datasets/{MANDI}", f"/v1/datasets/{MANDI}/rows",
                f"/v1/datasets/{MANDI}/snapshots", f"/datasets/{MANDI}", f"/datasets/{MANDI}.csv"):
        response = client.get(url)
        assert response.status_code == 503, url
        assert "Traceback" not in response.text and "psycopg2" not in response.text
    # ... while a 404 and the docs never needed the database in the first place
    assert client.get("/v1/datasets/no-such-dataset").status_code == 404


# --- database down ---------------------------------------------------------------------------------------------

def test_an_unreachable_database_is_reported_unavailable_and_leaks_nothing(env, client):
    env.mp.setenv("DATABASE_URL", SECRET_URL)
    started = time.monotonic()
    response = client.get("/health")
    assert time.monotonic() - started < health.PROBE_TIMEOUT + 2  # bounded: it cannot hang
    assert response.status_code == 200  # a down dependency must not make the platform restart the service
    body = response.json()
    assert body["status"] == "degraded" and body["dependencies"]["database"] == "unavailable"
    assert "data" not in body
    no_leaks(response.text)
    assert client.get("/docs").status_code == 200  # still serving what needs no database


def test_a_probe_that_never_answers_costs_one_deadline_not_a_hang(env, client):
    env.mp.setattr(health, "_probe_database", lambda: time.sleep(30))
    started = time.monotonic()
    body = health.health_report(timeout=0.3)
    assert time.monotonic() - started < 3
    assert body["dependencies"]["database"] == "unavailable" and body["status"] == "degraded"


def test_a_probe_that_crashes_is_reported_unavailable(env):
    def boom():
        raise RuntimeError("secretpw exploded")

    env.mp.setattr(health, "_probe_database", boom)
    body = health.health_report(timeout=1)
    assert body["dependencies"]["database"] == "unavailable"
    no_leaks(str(body))


def test_a_database_error_in_the_middle_of_a_request_is_a_503_with_a_fixed_body(env, client, pg_dsn):
    env.mp.setenv("DATABASE_URL", pg_dsn)

    def broken(*args, **kwargs):
        raise psycopg2.OperationalError('connection to server at "10.1.2.3" lost, password=secretpw')

    env.mp.setattr("bharatdata.store.snapshots.latest_snapshots_by_slug", broken)
    response = client.get("/v1/datasets")
    assert response.status_code == 503
    assert response.json() == {"detail": "the database is temporarily unavailable"}
    assert "10.1.2.3" not in response.text and "secretpw" not in response.text


# --- empty database: no tables, and tables but no data ---------------------------------------------------------

def test_a_database_with_no_tables_is_schema_missing_and_every_db_route_is_a_clean_503(env, client, pg_dsn_no_schema):
    env.mp.setenv("DATABASE_URL", pg_dsn_no_schema)
    body = client.get("/health").json()
    assert body["dependencies"]["database"] == "schema_missing" and body["status"] == "degraded"
    for url in ("/v1/datasets", f"/v1/datasets/{AQI}/rows", f"/datasets/{AQI}"):
        response = client.get(url)
        assert response.status_code == 503, url
        assert "relation" not in response.text and "Traceback" not in response.text
    assert client.get("/docs").status_code == 200


def test_an_empty_database_with_the_schema_serves_honest_empty_answers(env, client, pg_dsn):
    env.mp.setenv("DATABASE_URL", pg_dsn)
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["dependencies"]["database"] == "ok"
    assert body["data"] == {"registry": "ok", "datasets_published": 2, "datasets_with_snapshot": 0,
                            "snapshot_files_missing": 0, "sample_data": False}
    listing = client.get("/v1/datasets").json()
    assert listing["count"] == 2 and all(d["latest_snapshot"] is None for d in listing["datasets"])
    rows = client.get(f"/v1/datasets/{AQI}/rows").json()
    assert rows["rows"] == [] and rows["snapshot"] is None
    page = client.get(f"/datasets/{AQI}")
    assert page.status_code == 200 and "No data yet" in page.text
    assert client.get(f"/datasets/{AQI}.csv").status_code == 404  # nothing to download, and it says so


# --- snapshot files missing from an ephemeral disk -------------------------------------------------------------

def test_a_snapshot_whose_file_vanished_is_degraded_and_serves_503_not_a_crash(env, client, pg_dsn, pg_conn):
    env.mp.setenv("DATABASE_URL", pg_dsn)
    seed_golden(pg_conn, AQI, env.clean)
    assert client.get("/health").json()["status"] == "ok"
    for file in env.clean.rglob("*.parquet"):
        file.unlink()  # what a restart of a host with a wiped disk does
    body = client.get("/health").json()
    assert body["status"] == "degraded" and body["data"]["snapshot_files_missing"] == 1
    response = client.get(f"/v1/datasets/{AQI}/rows")
    assert response.status_code == 503 and "temporarily unavailable" in response.text


# --- Redis -----------------------------------------------------------------------------------------------------

def test_an_unreachable_redis_degrades_health_but_not_the_api(env, client, pg_dsn, pg_conn):
    env.mp.setenv("DATABASE_URL", pg_dsn)
    env.mp.setenv("REDIS_URL", SECRET_REDIS)
    seed_golden(pg_conn, AQI, env.clean)
    body = client.get("/health").json()
    assert body["dependencies"] == {"database": "ok", "redis": "unavailable"} and body["status"] == "degraded"
    no_leaks(str(body))
    assert client.get(f"/v1/datasets/{AQI}/rows").status_code == 200  # reads do not need Redis
    assert client.get(f"/datasets/{AQI}").status_code == 200


def test_a_malformed_redis_url_is_unavailable_not_a_crash(env, client):
    env.mp.setenv("REDIS_URL", "this is not a url")
    assert client.get("/health").json()["dependencies"]["redis"] == "unavailable"


def test_redis_that_answers_is_ok_and_makes_a_healthy_api(env, client, pg_dsn, pg_conn):
    env.mp.setenv("DATABASE_URL", pg_dsn)
    env.mp.setenv("REDIS_URL", "redis://fake:6379/0")
    env.mp.setenv("BHARATDATA_RATE_LIMIT_PER_MINUTE", "50")
    install_fake_redis(env.mp)
    seed_golden(pg_conn, AQI, env.clean)
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["dependencies"] == {"database": "ok", "redis": "ok"}
    assert body["rate_limit"] == {"backend": "redis", "per_minute": 50}


def test_redis_not_configured_is_fine_and_the_rate_limit_says_it_counts_in_memory(env, client, pg_dsn, pg_conn):
    env.mp.setenv("DATABASE_URL", pg_dsn)
    env.mp.setenv("BHARATDATA_RATE_LIMIT_PER_MINUTE", "50")
    seed_golden(pg_conn, AQI, env.clean)
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["dependencies"]["redis"] == "not_configured"
    assert body["rate_limit"] == {"backend": "memory", "per_minute": 50}
