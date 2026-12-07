"""Which Postgres the test suite runs against, and how a throwaway database is made on it.

Two sources, chosen once per session:

* ``TEST_DATABASE_URL`` is set (a CI service container, or any Postgres you can create databases on):
  use exactly that server. It is never silently replaced: if it is set but cannot be reached, the
  session stops with a message that names the variable, instead of falling back to a different
  database and letting a mis-wired CI job look green.
* not set (a normal local run): ``pgserver`` starts a private Postgres in a temp directory, exactly as
  before. ``pgserver`` is only imported on this path.

Either way each test gets its own freshly created database with ``db/schema.sql`` loaded, and it is
dropped afterwards. The server named by ``TEST_DATABASE_URL`` is only used to run ``CREATE DATABASE`` /
``DROP DATABASE`` on uniquely named ``bd_test_*`` databases; nothing is ever written to the database the
URL itself points at. The role needs the CREATEDB privilege; PostgreSQL 13+ (``DROP DATABASE ... WITH (FORCE)``).

This module imports no ``bharatdata`` code, so it can be tested on its own (``tests/test_pg_fixtures.py``).
"""

from __future__ import annotations

import contextlib
import itertools
import re
import secrets
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import make_dsn, parse_dsn

TEST_DATABASE_URL_ENV = "TEST_DATABASE_URL"
SCHEMA_SQL = Path(__file__).resolve().parent.parent / "db" / "schema.sql"

# How long to keep retrying an unreachable TEST_DATABASE_URL before giving up. A CI service container is
# normally healthy before the first step runs, so this only absorbs a slow start.
DEFAULT_WAIT_SECONDS = 30.0

NO_POSTGRES_MESSAGE = (
    "No Postgres is available for the tests. Either set TEST_DATABASE_URL to a Postgres server you can "
    "create databases on (for example postgresql://postgres:postgres@localhost:5432/postgres), or install "
    "the dev dependencies on Python < 3.13 so that `pgserver` can start a private one: "
    'pip install -e ".[dev]"'
)


class PostgresUnavailable(RuntimeError):
    """The Postgres the tests are supposed to use is not usable. The message never contains a password."""


def external_postgres_url(environ: Mapping[str, str]) -> str | None:
    """``$TEST_DATABASE_URL`` stripped, or ``None`` when it is unset or blank (blank = unset, as in db.connect)."""
    value = environ.get(TEST_DATABASE_URL_ENV, "").strip()
    return value or None


def redact(dsn: str) -> str:
    """``dsn`` with the password replaced by ``***`` so it is safe to print (CI logs can be public)."""
    try:
        password = parse_dsn(dsn).get("password")
    except psycopg2.ProgrammingError:
        return "<unparseable connection string>"
    if not password:
        return dsn
    if "://" in dsn:
        parts = urlsplit(dsn)
        userinfo, at, hostinfo = parts.netloc.rpartition("@")
        user = userinfo.partition(":")[0]
        return urlunsplit(parts._replace(netloc=f"{user}:***{at}{hostinfo}"))
    return re.sub(r"(password\s*=\s*)('(?:[^'\\]|\\.)*'|\S+)", r"\1***", dsn)


class ExternalPostgres:
    """A server somebody else started and pointed us at. Same ``get_uri`` surface as a ``pgserver`` server."""

    def __init__(self, url: str) -> None:
        self.url = url

    def get_uri(self, database: str | None = None) -> str:
        """The connection string, optionally for another database on the same server (rest unchanged)."""
        if database is None:
            return self.url
        if "://" not in self.url:  # libpq "key=value" form
            return make_dsn(self.url, dbname=database)
        parts = urlsplit(self.url)
        # A `dbname=` query parameter would override the path, so it must not survive; every other
        # parameter is kept exactly as written (no re-encoding: a socket path stays `/tmp/x`).
        query = "&".join(p for p in parts.query.split("&") if p and p.partition("=")[0] != "dbname")
        return urlunsplit(parts._replace(path="/" + quote(database, safe=""), query=query))

    def check(self, wait_seconds: float = DEFAULT_WAIT_SECONDS, *, sleep: Callable[[float], Any] = time.sleep) -> None:
        """Connect once to prove the server is usable; retry for ``wait_seconds`` first. Raises ``PostgresUnavailable``."""
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                psycopg2.connect(self.url, connect_timeout=5).close()
                return
            except psycopg2.Error as exc:
                if time.monotonic() >= deadline:
                    raise PostgresUnavailable(
                        f"{TEST_DATABASE_URL_ENV} is set but the server is not usable "
                        f"({redact(self.url)}): {str(exc).strip()}"
                    ) from None
                sleep(1.0)


def open_postgres(
    environ: Mapping[str, str],
    start_local: Callable[[], tuple[Any, Callable[[], None]]],
    *,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
) -> tuple[Any, Callable[[], None]]:
    """``(server, cleanup)`` for this session. ``start_local`` is called only when TEST_DATABASE_URL is not set."""
    url = external_postgres_url(environ)
    if url is None:
        return start_local()
    server = ExternalPostgres(url)
    server.check(wait_seconds)
    return server, lambda: None  # not ours to stop


# One token per process, so two runs against the same long-lived server (or a crashed earlier run that left a
# database behind) can never collide on a name.
_session_token = secrets.token_hex(4)
_counter = itertools.count(1)


def new_database_name() -> str:
    """A fresh, unique, always-valid database name (``bd_test_<token>_<n>``, well under Postgres' 63-char limit)."""
    return f"bd_test_{_session_token}_{next(_counter)}"


@contextlib.contextmanager
def temporary_database(server: Any, schema_sql: Path = SCHEMA_SQL) -> Iterator[str]:
    """Create a database on ``server``, load the schema into it, yield its DSN, drop it afterwards."""
    name = new_database_name()
    admin = psycopg2.connect(server.get_uri())
    admin.autocommit = True
    try:
        admin.cursor().execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            dsn = server.get_uri(database=name)
            loader = psycopg2.connect(dsn)
            try:
                with loader, loader.cursor() as cur:  # `with conn` commits; it does not close
                    cur.execute(schema_sql.read_text(encoding="utf-8"))
            finally:
                loader.close()
            yield dsn
        finally:
            admin.cursor().execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
    finally:
        admin.close()
