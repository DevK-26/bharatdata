[![CI](https://github.com/DevK-26/bharatdata/actions/workflows/ci.yml/badge.svg)](https://github.com/DevK-26/bharatdata/actions/workflows/ci.yml)

# BharatData

**India's open government data, cleaned, versioned and served through a free API.**

> **Live site: `https://<your-domain>`** *(placeholder: nothing is deployed yet. This line is replaced with the real
> address after the first deployment, see [docs/deploy.md](docs/deploy.md).)*

> **Screenshot: placeholder.** A capture of a dataset page goes here after the first deployment. No screenshot exists
> yet, and the pages have never been opened in a browser.

BharatData fetches datasets from the OGD Platform India (data.gov.in), cleans them with rules that are written down and
tested, keeps every version, and republishes them as dataset pages and a free public JSON API under the Government
Open Data License – India (GODL), with source, licence and attribution on every response. It is **not a Government of
India product**.

## Status: read this first

This is a working pipeline that has so far only seen **fixtures**, not real data.

* **What works, and is tested** (lint and tests run in CI on Python 3.12 and 3.13): the dataset registry and its
  validating loader; the paginating, retrying fetcher with an immutable raw zone; the cleaning framework with two
  dataset connectors (daily mandi prices, real-time air quality), each with a hand-written golden test; the snapshot
  engine (a new version only when the cleaned data changed); the read API under `/v1`, the dataset pages and CSV
  downloads; the Celery scheduler and the `fetch_runs` run log with its admin endpoint. Only these two datasets are
  published; the other three registry entries are unpublished and answer 404.
* **What awaits a real API key.** No call to data.gov.in has ever been made: there is no API key yet, the fetcher is
  tested against mocked HTTP only, and every registry entry's resource id is unverified (`resource_id: null`,
  `TODO_VERIFY`). The fetcher refuses to run an unverified dataset, so a scheduled run today ends as a visible
  `failed` row ("not fetchable"), and the API answers with an honest empty result. The real field names, date
  formats, units and time zones are unconfirmed, so the cleaning rules may need adjusting once real responses are seen.
* **What has not been built:** API keys and rate limits, a response cache, a Parquet download, search, and a website
  beyond the server-rendered pages.
* **Not deployed.** The Docker Compose stack has never been brought up (no Docker host was available), and neither
  GitHub workflow has run. [docs/deploy.md](docs/deploy.md) says exactly what is and is not verified.
* **Performance** was measured only locally, on fixture-sized data: [docs/metrics-local.md](docs/metrics-local.md).
  Those figures are not production measurements.

## Quickstart

Python 3.12 or 3.13.

```bash
git clone https://github.com/DevK-26/bharatdata.git
cd bharatdata
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"          # the package plus pytest, ruff and the other development tools

python scripts/demo_serve.py     # the API and pages on FIXTURE data: http://127.0.0.1:8000  (Ctrl-C to stop)
```

`demo_serve.py` starts a throwaway Postgres, runs the real fetch, clean and snapshot pipeline over the fixtures in
`tests/golden/` through a mocked data.gov.in (no network), and serves the real API on top. It removes everything when
you stop it. In a second terminal:

```bash
curl "http://127.0.0.1:8000/v1/datasets"
curl "http://127.0.0.1:8000/v1/datasets/realtime-aqi-by-station/rows?limit=3"
curl "http://127.0.0.1:8000/v1/datasets/daily-mandi-prices-agmarknet/rows?state=Maharashtra&from=2024-01-05&to=2024-01-07"
curl "http://127.0.0.1:8000/datasets/daily-mandi-prices-agmarknet.csv" | head -3   # the CSV download
```

The same data is browsable at `/datasets/<slug>` and documented at `/docs`. The numbers are the fixtures', not
government data.

Run the checks:

```bash
ruff check src tests scripts     # lint: the command CI runs
pytest                           # the whole suite: all HTTP is mocked, a real Postgres is needed (below)
python scripts/demo_fetch.py     # the fetcher against a local mock; writes data/raw/demo-fixture/
python scripts/metrics.py --demo --latency   # the local metrics report (docs/metrics-local.md)
```

### Running the tests

HTTP is always mocked; nothing touches the network. The run-log, snapshot and API tests need a **real Postgres**
(never a mocked one), chosen like this:

* **`TEST_DATABASE_URL` is set** (this is what CI does, with a Postgres service container): the suite uses that
  server. It needs a role that may create databases, PostgreSQL 13 or newer. Each test creates and drops its own
  `bd_test_*` database; nothing is ever written to the database named in the URL. If the variable is set but the
  server cannot be reached the run stops with a message (it never silently falls back to another database).

  ```bash
  TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres pytest
  ```
* **Not set** (a normal local run): [`pgserver`](https://pypi.org/project/pgserver/) starts a private Postgres in a
  temporary directory; it is a development dependency installed by `pip install -e ".[dev]"` **on Python 3.12 only**
  (it is skipped on 3.13, where you need `TEST_DATABASE_URL`; `demo_serve.py` and `metrics.py` take
  `--admin-database-url` for the same reason). `pgserver` refuses to run Postgres as root and drops to an
  unprivileged user, which cannot read a root-only checkout; if you hit `error while loading shared libraries:
  libpq...`, install it somewhere world-readable and put that first on the path:

  ```bash
  pip install --target /tmp/bd-pgserver pgserver && chmod -R a+rX /tmp/bd-pgserver
  PYTHONPATH=/tmp/bd-pgserver pytest
  ```

## How it works

```
data.gov.in -> fetch -> raw zone (immutable) -> clean() -> snapshot (only if changed) -> Parquet + Postgres row
                                                                                           |
  reader -> Caddy (HTTPS) -> API (FastAPI) -> latest snapshot -> DuckDB over the Parquet file -> JSON / HTML / CSV
```

* **The raw zone is immutable.** Every fetch is stored byte for byte as `data/raw/<slug>/<UTC timestamp>.json` with a
  `.meta.json` sidecar (source URL, `fetched_at`, SHA-256, record count) before any cleaning.
* **Snapshots are content hashes.** A new version exists only when the cleaned data actually changed.
* **Connectors are config plus one function.** One `registry/<slug>.yaml` and one `clean()` per dataset, and none
  ships without a golden test.
* **Every change is accounted for.** Cleaning yields a structured "what we fixed" list that is checked against the
  raw and cleaned records.
* **Licence, source and attribution are fields of every response**, not a footer.

The full picture, with a diagram, every component, the data flow and the reasoning behind these decisions, is in
**[docs/architecture.md](docs/architecture.md)**.

## Documentation

| Document | What it covers |
|---|---|
| [docs/architecture.md](docs/architecture.md) | system diagram, components, data flow, design decisions |
| [docs/deploy.md](docs/deploy.md) | deploying to an Oracle Cloud VM: Docker, `.env`, HTTPS, updates, backups, restore; what only the repository owner can do |
| [docs/metrics-local.md](docs/metrics-local.md) | local, fixture-based metrics and latency, with the method |

## Layout

| Path | What |
|---|---|
| `src/bharatdata/registry.py` | Loads and validates `registry/*.yaml`; fails loudly on any bad entry |
| `src/bharatdata/ingest/` | `fetcher.py` (data.gov.in client, raw zone), `schedule.py` (Beat schedule from the registry), `worker.py` (Celery app and the fetch task), `runlog.py` (`fetch_runs`), `pipeline.py` (clean, then snapshot) |
| `src/bharatdata/clean/` | Cleaning framework: coercers, state and district reference data, the `clean()` contract, the fix list, the Health Score; `connectors/` has one module per dataset |
| `src/bharatdata/store/` | The clean zone: content hash, typed Parquet files, the snapshot engine, DuckDB readers |
| `src/bharatdata/api/` | FastAPI app: `/health`, the public `/v1` API, dataset pages and CSV, the token-guarded `/admin/fetch-runs`, and the single 503 policy |
| `src/bharatdata/sync_registry.py` | `python -m bharatdata.sync_registry`: upsert the registry into the `datasets` table |
| `registry/` | One YAML per dataset; `published: true` marks the two that are served |
| `db/schema.sql` | Postgres schema |
| `data/raw/`, `data/clean/` | Raw and clean zone roots (contents gitignored; `BHARATDATA_RAW_DIR` / `BHARATDATA_CLEAN_DIR` override) |
| `docker-compose.yml`, `Dockerfile`, `deploy/` | The stack (caddy, api, ingest, beat, postgres, redis), the Caddyfile, and `deploy/scripts/` (`deploy.sh`, `backup.sh`) |
| `.github/workflows/` | `ci.yml` (lint and tests on every push and pull request), `deploy.yml` (manual SSH deploy) |
| `scripts/` | `demo_serve.py`, `demo_fetch.py`, `metrics.py`, `verify_schema_pg.py` |
| `tests/` | pytest; all HTTP mocked. `tests/golden/<slug>/` holds the raw fixture, expected cleaned records and expected fix list per connector |
| `docs/` | architecture, deployment and metrics documents |

## Scheduler, run log, admin

```bash
python -m bharatdata.sync_registry     # upsert registry/*.yaml into the datasets table ($DATABASE_URL)
celery -A bharatdata.ingest.worker worker --loglevel=info   # the `ingest` service
celery -A bharatdata.ingest.worker beat   --loglevel=info   # the `beat` service (run exactly one)
curl -H "X-Admin-Token: $BHARATDATA_ADMIN_TOKEN" "http://127.0.0.1:8000/admin/fetch-runs?status=failed"
```

To fetch real data you need a free personal data.gov.in API key (log in at the portal, *My Account*) in
`DATA_GOV_IN_API_KEY` (copy `.env.example` to `.env`), and a verified `resource_id` in the dataset's registry file.

## The API and the pages

Needs `DATABASE_URL` (the Postgres holding the catalogue and snapshot metadata). Snapshot files are read from
`BHARATDATA_CLEAN_DIR` (default `data/clean`) and the registry from `BHARATDATA_REGISTRY_DIR` (default `./registry`).
Until a fetch has produced a snapshot, a published dataset answers with an honest empty result (`rows: []`,
`snapshot: null`; the page says "No data yet"). `python scripts/demo_serve.py` produces snapshots from fixtures.

```bash
uvicorn bharatdata.api.main:app
curl http://127.0.0.1:8000/v1/datasets                                    # the published datasets, freshest first
curl http://127.0.0.1:8000/v1/datasets/realtime-aqi-by-station            # metadata, columns, filters, latest snapshot
curl "http://127.0.0.1:8000/v1/datasets/daily-mandi-prices-agmarknet/rows?state=Maharashtra&from=2024-01-05&to=2024-01-07&limit=50"
curl "http://127.0.0.1:8000/v1/datasets/realtime-aqi-by-station/rows?limit=100&cursor=<next_cursor of the previous page>"
curl http://127.0.0.1:8000/v1/datasets/realtime-aqi-by-station/snapshots  # version history, newest first
# in a browser: /datasets/realtime-aqi-by-station   and   /datasets/realtime-aqi-by-station.csv
```

Every response carries `source`, `licence` and `attribution`. Filters are exact (case-insensitive), never fuzzy, and an
unknown query parameter is a 422, not silently ignored. Unknown or unpublished datasets are a 404; a database or
snapshot-file problem is a 503 with a fixed message (the real cause goes to the server log). Rows come back in a
stable but arbitrary order: the order the snapshot file was written in, which is sorted by canonical content, not by
date or station. Behind Caddy the same routes live under `/api` (`/api/v1/datasets`, `/api/docs`).

## Licence and attribution

Datasets are republished under the Government Open Data License – India (GODL), with the attribution recorded in each
registry entry. BharatData is not a Government of India product and is not endorsed by it.
