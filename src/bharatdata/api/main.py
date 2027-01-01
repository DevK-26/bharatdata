"""BharatData public API.

- ``/``                            service index: the published datasets, the data mode (SAMPLE until real ingestion
                                   is verified), links to the docs and the health check (``api/index.py``)
- ``/health``                      liveness probe + per-dependency status (``api/health.py``); always 200
- ``/v1/datasets...``              the public JSON API (``api/v1.py``): datasets, rows, snapshots
- ``/datasets/{slug}[.csv]``       server-rendered dataset page + CSV download (``api/pages.py``)
- ``/admin/fetch-runs``            the run log, behind ``X-Admin-Token``

Only datasets with ``published: true`` in their registry file are served. Not built yet: API keys, a Redis
response cache, Parquet download, the Next.js site. Do not add placeholder routes.

Cross-cutting behaviour, outermost first: CORS (public read-only GET, see below), the per-client rate limit
(``api/ratelimit.py``), then the routes. A database error that reaches the top is a 503 with a fixed body.
"""

from __future__ import annotations

import hmac
import os
from datetime import datetime
from typing import Annotated, Any, Literal

import logging

import psycopg2
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from bharatdata import __version__
from bharatdata.api import health as health_module
from bharatdata.api import examples, index, pages, v1
from bharatdata.api.deps import get_db, get_registry, published_entries  # get_db: re-exported for existing overrides
from bharatdata.api.ratelimit import RateLimitMiddleware
from bharatdata.ingest import runlog

log = logging.getLogger(__name__)

ADMIN_TOKEN_ENV = "BHARATDATA_ADMIN_TOKEN"
CORS_ORIGINS_ENV = "BHARATDATA_CORS_ORIGINS"

DESCRIPTION = (
    "Cleaned Government of India open data. Not a Government of India product; data sourced from the OGD Platform "
    "India under GODL. Every response carries `source`, `licence` and `attribution` fields.\n\n"
    "**Scope: the published datasets**, listed with their endpoints by `GET /`.\n\n"
    "**Data mode: SAMPLE until real ingestion is verified.** While a dataset's data.gov.in `resource_id` is still "
    "`TODO_VERIFY` the service serves only illustrative SAMPLE rows, which are not data published by the Government "
    "of India and must not be cited as such. `GET /` reports `data_mode`; every dataset response repeats the warning "
    "in `data_notice` and `snapshot.is_sample`. The examples below are SAMPLE responses and say so."
)

app = FastAPI(title="BharatData API", version=__version__, description=DESCRIPTION)
app.include_router(index.router)
app.include_router(v1.router)
app.include_router(pages.router)


_default_openapi = app.openapi


def openapi_with_examples() -> dict[str, Any]:
    """FastAPI's schema plus the generated SAMPLE examples (``api/examples.py``), built once and cached.

    If the registry cannot be read the schema is still served, without examples, and is NOT cached, so the next
    request tries again: documentation must not need the catalogue to be healthy.
    """
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = _default_openapi()
    try:
        published = published_entries(get_registry())
    except HTTPException:  # get_registry logged the cause; answer 503 itself on the routes
        app.openapi_schema = None
        return schema
    examples.add_examples(schema, published)  # also appends the scope paragraph (dataset names come from the registry)
    return schema


app.openapi = openapi_with_examples


def cors_origins() -> list[str]:
    """Origins allowed to read the API from a browser: ``*`` unless ``BHARATDATA_CORS_ORIGINS`` lists some."""
    listed = [o.strip() for o in os.environ.get(CORS_ORIGINS_ENV, "").split(",") if o.strip()]
    return listed or ["*"]


# CORS: this is a public, read-only, unauthenticated API, so any website may read it from a browser (that is its
# purpose: a front end on another domain, a notebook, a demo page). Safe because (1) only GET/HEAD are allowed,
# and no route writes anything; (2) credentials are NEVER allowed (``allow_credentials=False``, which is also what
# makes a ``*`` origin legal): there are no cookies or sessions to ride on; (3) no request headers are allowed
# beyond the browser's safelisted ones, so a page on another origin cannot send ``X-Admin-Token`` and the admin
# endpoint stays out of a browser's reach. Restrict the origins with BHARATDATA_CORS_ORIGINS if that ever changes.
# Added AFTER the rate limiter so it is the OUTER layer: a 429 still carries the CORS headers, and a browser
# script can therefore read it instead of seeing an opaque network error.
app.add_middleware(RateLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["GET", "HEAD"],
    allow_headers=[],
    allow_credentials=False,
    expose_headers=["Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset",
                    "Content-Disposition", "X-Sample-Data"],
    max_age=86400,
)


@app.exception_handler(psycopg2.Error)
async def database_error(request: Request, exc: psycopg2.Error) -> JSONResponse:
    """Any database failure that reaches the top (tables missing, connection dropped mid-query ...) is a 503
    with a fixed body: no traceback, no driver text, no connection details. The cause goes to the log."""
    log.error("database error on %s %s: %s: %s", request.method, request.url.path, type(exc).__name__, exc)
    return JSONResponse({"detail": "the database is temporarily unavailable"}, status_code=503)


@app.get("/health", tags=["meta"])
def health() -> dict[str, Any]:
    """Liveness plus an honest per-dependency report; always HTTP 200, read ``status`` in the body.

    ``status`` is ``ok`` or ``degraded`` (a dependency is down or a snapshot file is missing). Each dependency
    is ``ok``, ``unavailable``, ``not_configured`` (Redis is optional) or, for the database, ``schema_missing``.
    Checks have a hard time limit and the response never contains connection strings or error text.
    """
    return health_module.health_report()


def require_admin(x_admin_token: Annotated[str | None, Header()] = None) -> None:
    """Fail closed: with no ``BHARATDATA_ADMIN_TOKEN`` configured the admin API is off."""
    expected = os.environ.get(ADMIN_TOKEN_ENV, "")
    if not expected:
        raise HTTPException(status_code=503, detail=f"admin API disabled: {ADMIN_TOKEN_ENV} is not set")
    if x_admin_token is None or not hmac.compare_digest(x_admin_token.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="missing or wrong X-Admin-Token")


class FetchRun(BaseModel):
    id: int
    dataset_slug: str
    status: Literal["running", "succeeded", "failed"]
    started_at: datetime
    finished_at: datetime | None
    records_fetched: int
    pages_fetched: int
    raw_paths: list[str]
    error: str | None


class FetchRunList(BaseModel):
    count: int
    runs: list[FetchRun]


@app.get("/admin/fetch-runs", response_model=FetchRunList, tags=["admin"])
def list_fetch_runs(
    _: Annotated[None, Depends(require_admin)],
    conn=Depends(get_db),
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    status: Literal["running", "succeeded", "failed"] | None = None,
    dataset: Annotated[str | None, Query(description="filter by dataset slug")] = None,
) -> FetchRunList:
    """Recent fetch runs, newest first — failures included, with their error text.

    Send the admin token in the ``X-Admin-Token`` header.
    """
    runs = runlog.list_runs(conn, limit=limit, status=status, slug=dataset)
    return FetchRunList(count=len(runs), runs=[FetchRun(**run) for run in runs])
