"""The test suite's own Postgres selection: ``TEST_DATABASE_URL`` (CI) versus ``pgserver`` (local).

Everything here passes whichever of the two the current run uses. The one test that needs a server
drives the ``TEST_DATABASE_URL`` code path against that server, so the CI path is exercised locally too.
"""

from __future__ import annotations

import re
import socket

import psycopg2
import pytest
from psycopg2.extensions import parse_dsn
from pg_support import (
    TEST_DATABASE_URL_ENV,
    ExternalPostgres,
    PostgresUnavailable,
    external_postgres_url,
    new_database_name,
    open_postgres,
    redact,
    temporary_database,
)

URL = "postgresql://ci_user:s3cret@db.internal:6543/main?sslmode=require&connect_timeout=7"


def free_port() -> int:
    """A localhost TCP port nothing is listening on (bound, read, released)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --- reading the variable ---------------------------------------------------------

def test_unset_means_no_external_server():
    assert external_postgres_url({}) is None


@pytest.mark.parametrize("blank", ["", " ", "\t\n  "])
def test_a_blank_value_counts_as_unset(blank):
    """A CI job that defines the variable but leaves it empty must get the local server, not a crash."""
    assert external_postgres_url({TEST_DATABASE_URL_ENV: blank}) is None


def test_the_value_is_stripped_and_otherwise_untouched():
    assert external_postgres_url({TEST_DATABASE_URL_ENV: f"  {URL}\n"}) == URL


# --- one server, many databases ------------------------------------------------------

def test_get_uri_without_a_database_is_the_url_as_given():
    assert ExternalPostgres(URL).get_uri() == URL


def test_get_uri_swaps_only_the_database_in_url_form():
    uri = ExternalPostgres(URL).get_uri(database="bd_test_x_1")
    before, after = parse_dsn(URL), parse_dsn(uri)
    assert after["dbname"] == "bd_test_x_1" and before["dbname"] == "main"
    assert {k: v for k, v in after.items() if k != "dbname"} == {k: v for k, v in before.items() if k != "dbname"}
    assert uri.startswith("postgresql://ci_user:s3cret@db.internal:6543/bd_test_x_1?")  # still a URL, rest verbatim


def test_get_uri_keeps_a_percent_encoded_password_byte_for_byte():
    url = "postgres://u:p%40ss%2Fw%3Ard%231@db.example.com:5432/app"
    uri = ExternalPostgres(url).get_uri(database="other")
    assert uri == "postgres://u:p%40ss%2Fw%3Ard%231@db.example.com:5432/other"
    assert parse_dsn(uri)["password"] == "p@ss/w:rd#1"


def test_get_uri_drops_a_dbname_query_parameter_that_would_override_the_path():
    uri = ExternalPostgres("postgresql://u:p@h/ignored?dbname=main&sslmode=disable").get_uri(database="mine")
    assert parse_dsn(uri)["dbname"] == "mine" and parse_dsn(uri)["sslmode"] == "disable"


def test_get_uri_works_for_a_unix_socket_url_like_pgservers():
    uri = ExternalPostgres("postgresql://postgres:@/postgres?host=/tmp/bdpg-x").get_uri(database="bd_test_x_2")
    assert parse_dsn(uri) == {"user": "postgres", "dbname": "bd_test_x_2", "host": "/tmp/bdpg-x"}


def test_get_uri_works_for_key_value_form():
    uri = ExternalPostgres("host=localhost port=5432 user=postgres password='a b' dbname=postgres").get_uri(
        database="bd_test_x_3"
    )
    assert parse_dsn(uri) == {
        "host": "localhost", "port": "5432", "user": "postgres", "password": "a b", "dbname": "bd_test_x_3"
    }


def test_database_names_are_unique_valid_identifiers():
    names = [new_database_name() for _ in range(50)]
    assert len(set(names)) == 50
    assert all(re.fullmatch(r"bd_test_[0-9a-f]{8}_\d+", n) and len(n) <= 63 for n in names)


# --- choosing the server -----------------------------------------------------------

def _must_not_start():
    raise AssertionError("pgserver was started although TEST_DATABASE_URL is set")


def test_with_the_variable_set_the_local_server_is_never_started(pg_server):
    server, cleanup = open_postgres({TEST_DATABASE_URL_ENV: pg_server.get_uri()}, _must_not_start)
    assert isinstance(server, ExternalPostgres) and server.url == pg_server.get_uri()
    cleanup()  # a no-op: the server is not ours to stop
    with psycopg2.connect(pg_server.get_uri()) as conn, conn.cursor() as cur:  # ...and it is still up
        cur.execute("SELECT 1")
        assert cur.fetchone() == (1,)


@pytest.mark.parametrize("environ", [{}, {TEST_DATABASE_URL_ENV: ""}, {TEST_DATABASE_URL_ENV: "  "}])
def test_without_the_variable_the_local_server_is_started(environ):
    started = object()
    cleaned = []
    server, cleanup = open_postgres(environ, lambda: (started, lambda: cleaned.append(True)))
    assert server is started
    cleanup()
    assert cleaned == [True]


def test_an_unreachable_server_is_an_error_not_a_silent_fallback():
    url = f"postgresql://someone:hunter2@127.0.0.1:{free_port()}/postgres"
    with pytest.raises(PostgresUnavailable) as caught:
        open_postgres({TEST_DATABASE_URL_ENV: url}, _must_not_start, wait_seconds=0)
    message = str(caught.value)
    assert TEST_DATABASE_URL_ENV in message
    assert "hunter2" not in message and "someone:***@" in message  # CI logs can be public: no password


def test_an_unreachable_server_is_retried_until_the_deadline():
    sleeps = []
    server = ExternalPostgres(f"postgresql://u:p@127.0.0.1:{free_port()}/postgres")
    with pytest.raises(PostgresUnavailable):
        server.check(wait_seconds=0.05, sleep=lambda s: sleeps.append(s))
    assert sleeps  # it waited and tried again rather than giving up on the first refusal


def test_a_server_that_comes_up_during_the_wait_is_accepted(pg_server, monkeypatch):
    """Fail twice, then succeed: a slow-starting service container must not fail the whole run."""
    server = ExternalPostgres(pg_server.get_uri())
    attempts = []
    real_connect = psycopg2.connect

    def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise psycopg2.OperationalError("the database system is starting up")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(psycopg2, "connect", flaky)
    server.check(wait_seconds=30, sleep=lambda s: None)
    assert len(attempts) == 3


@pytest.mark.parametrize(
    ("dsn", "must_not_contain", "must_contain"),
    [
        ("postgresql://u:topsecret@h:5432/db", "topsecret", "postgresql://u:***@h:5432/db"),
        ("postgresql://u:topsecret@h/db?sslmode=require", "topsecret", "?sslmode=require"),
        ("host=h user=u password=topsecret dbname=db", "topsecret", "password=***"),
        ("host=h user=u password='top secret' dbname=db", "top secret", "password=***"),
        ("postgresql://u@h/db", "never-there", "postgresql://u@h/db"),  # no password: unchanged
    ],
)
def test_redact_hides_the_password_in_every_form(dsn, must_not_contain, must_contain):
    out = redact(dsn)
    assert must_not_contain not in out and must_contain in out


# --- the real thing: a throwaway database on a real server, reached the way CI reaches it ---------

def test_a_throwaway_database_is_created_with_the_schema_and_dropped_again(pg_server):
    external = ExternalPostgres(pg_server.get_uri())  # CI's code path, whichever server this run uses
    external.check(wait_seconds=0)
    with temporary_database(external) as dsn:
        name = parse_dsn(dsn)["dbname"]
        assert re.fullmatch(r"bd_test_[0-9a-f]{8}_\d+", name)
        with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM datasets")  # the schema is there ...
            assert cur.fetchone() == (0,)  # ... and the database is empty
            cur.execute("SELECT current_database()")
            assert cur.fetchone() == (name,)
        admin = psycopg2.connect(external.get_uri())
        try:
            with admin.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (name,))
                assert cur.fetchone() == (1,)
        finally:
            admin.close()
    admin = psycopg2.connect(external.get_uri())
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (name,))
            assert cur.fetchone() == (0,)  # dropped
    finally:
        admin.close()


def test_the_database_is_dropped_even_when_the_body_raises(pg_server):
    external = ExternalPostgres(pg_server.get_uri())
    seen = []
    with pytest.raises(ZeroDivisionError):
        with temporary_database(external) as dsn:
            seen.append(parse_dsn(dsn)["dbname"])
            raise ZeroDivisionError
    admin = psycopg2.connect(external.get_uri())
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (seen[0],))
            assert cur.fetchone() == (0,)
    finally:
        admin.close()


def test_a_schema_that_does_not_load_leaves_no_database_behind(pg_server, tmp_path):
    external = ExternalPostgres(pg_server.get_uri())
    broken = tmp_path / "broken.sql"
    broken.write_text("CREATE TABLE nope (", encoding="utf-8")
    before = _database_names(external)
    with pytest.raises(psycopg2.Error):
        with temporary_database(external, schema_sql=broken):
            pass
    assert _database_names(external) == before


def _database_names(server: ExternalPostgres) -> set[str]:
    admin = psycopg2.connect(server.get_uri())
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT datname FROM pg_database WHERE datname LIKE 'bd_test_%'")
            return {row[0] for row in cur.fetchall()}
    finally:
        admin.close()
