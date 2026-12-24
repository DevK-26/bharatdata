"""Postgres connection helper (psycopg2).

The connection string comes from ``DATABASE_URL`` — never from code. Callers
own the transaction: every writer in this package commits explicitly, so a
run-log row is durable the moment it is written.

Every connection gets a ``connect_timeout`` (default 10 s, ``BHARATDATA_DB_CONNECT_TIMEOUT``) unless the URL
already carries one: a managed Postgres that is suspended or unreachable must make a request fail
fast, not hold a worker for as long as the operating system's TCP timeout.
"""

from __future__ import annotations

import os

import psycopg2

DATABASE_URL_ENV = "DATABASE_URL"
CONNECT_TIMEOUT_ENV = "BHARATDATA_DB_CONNECT_TIMEOUT"
DEFAULT_CONNECT_TIMEOUT = 10


class DatabaseNotConfigured(RuntimeError):
    """``DATABASE_URL`` is not set, so nothing can be logged or synced."""


def configured_url() -> str:
    """``$DATABASE_URL`` stripped; empty when unset."""
    return os.environ.get(DATABASE_URL_ENV, "").strip()


def connect_timeout() -> int:
    """Seconds to wait for a connection; a missing, non-numeric or non-positive setting means the default."""
    raw = os.environ.get(CONNECT_TIMEOUT_ENV, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CONNECT_TIMEOUT
    return value if value > 0 else DEFAULT_CONNECT_TIMEOUT


def connect(dsn: str | None = None, *, timeout: int | None = None):
    """Open a new connection to ``dsn`` or ``$DATABASE_URL``, giving up after ``timeout`` seconds."""
    url = dsn or configured_url()
    if not url:
        raise DatabaseNotConfigured(
            f"{DATABASE_URL_ENV} is not set; the run log and the catalogue live in Postgres"
        )
    if "connect_timeout" in url:  # the URL's own setting wins
        return psycopg2.connect(url)
    return psycopg2.connect(url, connect_timeout=timeout or connect_timeout())
