"""Shared fixtures. No test in this suite may touch the network: every HTTP
call goes through ``responses`` (which fails on any unmocked URL)."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

import psycopg2
import pytest
import responses
from pg_support import NO_POSTGRES_MESSAGE, PostgresUnavailable, open_postgres, temporary_database

from bharatdata.registry import DatasetEntry

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_DIR = REPO_ROOT / "registry"

# Obviously fake id used ONLY by tests/demo; never written to registry/.
FIXTURE_RESOURCE_ID = "00000000-0000-0000-0000-000000000000"
FIXTURE_URL_RE = re.compile(rf"^https://api\.data\.gov\.in/resource/{FIXTURE_RESOURCE_ID}(\?.*)?$")


@pytest.fixture(autouse=True)
def _rate_limit_off_by_default(monkeypatch):
    """Tests hit endpoints hundreds of times from one address ("testclient"): the per-client limit is OFF unless
    a test turns it on (tests/test_ratelimit.py), and its in-memory counters never leak from one test to the next."""
    from bharatdata.api import ratelimit

    monkeypatch.setenv(ratelimit.LIMIT_ENV, "0")
    monkeypatch.delenv(ratelimit.PROXY_HOPS_ENV, raising=False)
    monkeypatch.delenv(ratelimit.REDIS_URL_ENV, raising=False)
    ratelimit.reset()
    yield
    ratelimit.reset()


def make_entry(**overrides) -> DatasetEntry:
    """A valid, fetchable entry for a synthetic fixture dataset."""
    fields = dict(
        slug="fixture-dataset",
        title="Fixture Dataset",
        description="Synthetic dataset used only by tests.",
        sector="testing",
        ministry="Test Ministry",
        source_type="api",
        resource_id=FIXTURE_RESOURCE_ID,
        resource_id_status="VERIFIED",
        source_url="https://data.gov.in/",
        format="json",
        refresh_cron="0 * * * *",
        expected_schema={"id": "integer", "name": "string"},
        licence="GODL-India",
        attribution="Test attribution.",
    )
    fields.update(overrides)
    return DatasetEntry.model_validate(fields)


@pytest.fixture
def entry() -> DatasetEntry:
    return make_entry()


@pytest.fixture
def mocked_http():
    """Active `responses` mock; any request not registered raises ConnectionError."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


class RecordingSleep:
    """Stands in for time.sleep: records each requested wait, never actually waits."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


@pytest.fixture
def no_sleep() -> RecordingSleep:
    return RecordingSleep()


# --- real throwaway Postgres -------------------------------------------------
# No mocked database anywhere. Which real Postgres is decided in tests/pg_support.py:
#   * TEST_DATABASE_URL set  -> that server (a CI service container); never silently replaced.
#   * not set (local runs)   -> `pgserver` bundles real Postgres binaries and runs a private
#     server in a temp dir, as in scripts/verify_schema_pg.py.
# NOTE: pgserver drops privileges to an unprivileged user when run as root, which
# cannot read libraries inside a root-only checkout. In such a sandbox install it
# somewhere world-readable and prepend it:  PYTHONPATH=/tmp/bd-pgserver pytest
# (see README "Running the tests").


def _start_pgserver():
    """The local fallback: a private pgserver cluster. Imported lazily, so CI never needs the package."""
    try:
        import pgserver
    except ImportError as exc:
        raise PostgresUnavailable(NO_POSTGRES_MESSAGE) from exc

    # pgserver's cleanup() only stops the server; the ~50 MB data dir is ours to remove.
    pgdata = tempfile.mkdtemp(prefix="bdpg-tests-")
    server = pgserver.get_server(pgdata)

    def cleanup() -> None:
        server.cleanup()
        shutil.rmtree(pgdata, ignore_errors=True)

    return server, cleanup


@pytest.fixture(scope="session")
def pg_server():
    try:
        server, cleanup = open_postgres(os.environ, _start_pgserver)
    except PostgresUnavailable as exc:
        pytest.exit(str(exc), returncode=3)  # one clear stop, not hundreds of identical errors
    try:
        yield server
    finally:
        cleanup()


@pytest.fixture
def pg_dsn(pg_server) -> str:
    """DSN of a brand-new database with db/schema.sql loaded (one per test)."""
    with temporary_database(pg_server) as dsn:
        yield dsn


@pytest.fixture
def pg_dsn_no_schema(pg_server, tmp_path) -> str:
    """DSN of a brand-new, completely EMPTY database: no tables at all (what a fresh Neon project is)."""
    nothing = tmp_path / "nothing.sql"
    nothing.write_text("SELECT 1;\n", encoding="utf-8")
    with temporary_database(pg_server, nothing) as dsn:
        yield dsn


@pytest.fixture
def pg_conn(pg_dsn):
    conn = psycopg2.connect(pg_dsn)
    yield conn
    conn.close()
