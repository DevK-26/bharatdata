[![CI](https://github.com/DevK-26/bharatdata/actions/workflows/ci.yml/badge.svg)](https://github.com/DevK-26/bharatdata/actions/workflows/ci.yml)

# BharatData

**India's open government data, cleaned, versioned and served through a free API.**

> **Status: pre-release, not deployed, SAMPLE data only.** No call to data.gov.in has ever been made: the API key is
> pending and every dataset's `resource_id` is `TODO_VERIFY`. Everything the API serves today is illustrative **SAMPLE**
> data, labelled as such in every response, page and CSV. It is not government data and must never be cited as such.
>
> **Scope: exactly two datasets:** `daily-mandi-prices-agmarknet` (daily wholesale mandi prices) and
> `realtime-aqi-by-station` (air quality by monitoring station). Nothing else is published.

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
* **What has not been built:** API keys, a response cache, a Parquet download, search, and a website beyond the
  server-rendered pages. (A generous per-client rate limit does exist, see [Free-tier deploy](#free-tier-deploy-render--neon--upstash).)
* **Not deployed.** The Docker Compose stack has never been brought up (no Docker host was available), neither
  GitHub workflow has run, and the free-tier path (`render.yaml`, Neon, Upstash) has never been applied to a real
  account. It was exercised locally against a throwaway Postgres only. [docs/deploy.md](docs/deploy.md) says exactly what is and is not verified.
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
curl "http://127.0.0.1:8000/"                       # service index: the two datasets, data mode (SAMPLE), docs and health links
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
| [docs/api.md](docs/api.md) | the public API: endpoints, parameters, SAMPLE examples, error codes, rate limits, attribution, what is planned |
| [Free-tier deploy](#free-tier-deploy-render--neon--upstash) (below) | the API on Render's free tier with Neon Postgres and Upstash Redis: steps, limits, what is not verified |
| [docs/deploy.md](docs/deploy.md) | deploying to an Oracle Cloud VM: Docker, `.env`, HTTPS, updates, backups, restore; what only the repository owner can do |
| [docs/metrics-local.md](docs/metrics-local.md) | local, fixture-based metrics and latency, with the method |
| [docs/LAUNCH-CHECKLIST.md](docs/LAUNCH-CHECKLIST.md) | what is left to deploy and to get real data, a smoke test, and the implemented-vs-planned quality checklist |
| [docs/FIRST-USERS.md](docs/FIRST-USERS.md) | where the first developers could come from, with unsent drafts |

## Layout

| Path | What |
|---|---|
| `src/bharatdata/registry.py` | Loads and validates `registry/*.yaml`; fails loudly on any bad entry |
| `src/bharatdata/ingest/` | `fetcher.py` (data.gov.in client, raw zone), `schedule.py` (Beat schedule from the registry), `worker.py` (Celery app and the fetch task), `runlog.py` (`fetch_runs`), `pipeline.py` (clean, then snapshot) |
| `src/bharatdata/clean/` | Cleaning framework: coercers, state and district reference data, the `clean()` contract, the fix list, the Health Score; `connectors/` has one module per dataset |
| `src/bharatdata/store/` | The clean zone: content hash, typed Parquet files, the snapshot engine, DuckDB readers |
| `src/bharatdata/api/` | FastAPI app: `/health` (per-dependency status), the public `/v1` API, dataset pages and CSV, the token-guarded `/admin/fetch-runs`, the per-client rate limit, CORS, and the single 503 policy |
| `src/bharatdata/seed.py`, `src/bharatdata/sample_data/` | `python -m bharatdata.seed`: loads the labelled SAMPLE snapshots (one per published dataset, idempotent) |
| `src/bharatdata/serve.py` | The container entry point: the API on `$PORT` (default 8000), optionally restoring snapshot files at boot |
| `render.yaml` | The free-tier Render service definition (one web service; secrets are `sync: false`) |
| `src/bharatdata/sync_registry.py` | `python -m bharatdata.sync_registry`: upsert the registry into the `datasets` table |
| `registry/` | One YAML per dataset; `published: true` marks the two that are served |
| `db/schema.sql`, `db/migrations/` | Postgres schema, and the migration for databases created before `snapshots.is_sample` existed |
| `data/raw/`, `data/clean/` | Raw and clean zone roots (contents gitignored; `BHARATDATA_RAW_DIR` / `BHARATDATA_CLEAN_DIR` override) |
| `docker-compose.yml`, `Dockerfile`, `deploy/` | The stack (caddy, api, ingest, beat, postgres, redis), the Caddyfile, and `deploy/scripts/` (`deploy.sh`, `backup.sh`) |
| `.github/workflows/` | `ci.yml` (lint and tests on every push and pull request), `deploy.yml` (manual SSH deploy) |
| `scripts/` | `demo_serve.py`, `demo_fetch.py`, `metrics.py`, `verify_schema_pg.py` |
| `tests/` | pytest; all HTTP mocked. `tests/golden/<slug>/` holds the raw fixture, expected cleaned records and expected fix list per connector |
| `docs/` | architecture, API reference, deployment, metrics, launch and first-user plans, interview notes |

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

## Free-tier deploy (Render + Neon + Upstash)

> **Live API: `https://<your-service>.onrender.com`** *(placeholder: nothing is deployed. The line is replaced with the
> real address after the first deployment.)*

The API can run for free on [Render](https://render.com) (a Docker web service), with [Neon](https://neon.tech)
for Postgres and [Upstash](https://upstash.com) for Redis. This is a **smaller deployment than the Oracle VM stack**,
and it serves **sample data**, not government data:

| | Free-tier path | Oracle VM path ([docs/deploy.md](docs/deploy.md)) |
|---|---|---|
| API, dataset pages, `/docs` | yes (Render web service) | yes |
| Ingest worker and scheduler (beat) | **no**: nothing fetches data | yes |
| Caddy / HTTPS | Render terminates HTTPS | Caddy |
| Postgres, Redis | Neon, Upstash | containers on the VM |
| Data served | **labelled SAMPLE data** | whatever ingest has produced |

### What data is there, honestly

No real data exists yet. `data/` holds only three raw files written by `scripts/demo_fetch.py` from a fixture, there is
no clean zone, and every registry `resource_id` is still `TODO_VERIFY`, so nothing has ever been fetched from
data.gov.in. The two published datasets (`daily-mandi-prices-agmarknet`, `realtime-aqi-by-station`) are therefore
seeded with a small **illustrative sample** (`src/bharatdata/sample_data/`: 8 and 11 rows, modelled on the shape of the
datasets; the values are made up). The other three registry entries stay unpublished and are not even added to the
catalogue. Sample data is labelled everywhere it can be seen:

* every `/v1` response has `latest_snapshot.is_sample` / `snapshot.is_sample` set to `true` and a `data_notice`
  starting `SAMPLE DATA:` (both are `false` / `null` for real data);
* the dataset page opens with a red SAMPLE DATA banner, has `SAMPLE DATA:` in its title and is `noindex`;
* the CSV download is named `<slug>-SAMPLE-<id>.csv` and carries `X-Sample-Data: true`;
* `/health` reports `data.sample_data: true`.

Source, licence and attribution are still on every response (the sample is shaped like the GODL-licensed dataset), but
the notice says plainly that the values are not the government's.

### Steps

1. **Neon.** Create a project. Copy the **pooled** connection string (the host contains `-pooler`) for the service. For
   the one-time setup below Neon recommends the *direct* string, so copy that one too.
2. **Upstash** (optional). Create a Redis database and copy its TLS URL (`rediss://...`). Without it everything works and
   the rate limit counts in memory.
3. **Load the schema and the sample data, once, from your machine** (Python 3.12, this repository checked out):

   ```bash
   pip install -e .
   export DATABASE_URL='<the Neon DIRECT connection string>'
   python -m bharatdata.seed --init-schema
   ```

   `--init-schema` loads `db/schema.sql` only if the database has no tables yet. Run the command a second time and it
   changes nothing (`unchanged`). The same command repairs a database whose snapshot files are missing.
4. **Render.** In the dashboard use the *New +* menu entry that reads `render.yaml` from your repository, and paste
   `DATABASE_URL` (the **pooled** string) and `REDIS_URL` when asked. Render builds the `Dockerfile` and checks `/health`.
5. **Check it.** `curl https://<your-service>.onrender.com/health` should say `"status": "ok"` and
   `"sample_data": true`; then `/docs`, `/v1/datasets`, `/datasets/realtime-aqi-by-station`.

### Environment variables

| Variable | Where | What |
|---|---|---|
| `DATABASE_URL` | Render dashboard (secret) | Neon pooled connection string. Unset: the API still boots, `/health` says `not_configured`, and routes that need data answer 503 |
| `REDIS_URL` | Render dashboard (secret) | Upstash `rediss://` URL. Optional |
| `PORT` | set by Render | the container binds it; 8000 when unset (Docker Compose and local runs) |
| `BHARATDATA_RAW_DIR`, `BHARATDATA_CLEAN_DIR` | `render.yaml` | `/data/raw`, `/data/clean`: the container's own **ephemeral** disk |
| `BHARATDATA_SEED_ON_START` | `render.yaml` | `1`: at boot, write the snapshot files back to the wiped disk (never blocks start-up) |
| `BHARATDATA_TRUSTED_PROXY_HOPS` | `render.yaml` | `1`: the rate limit counts the address Render's proxy appended to `X-Forwarded-For` |
| `BHARATDATA_RATE_LIMIT_PER_MINUTE` | `render.yaml` | 120 per client; `0` turns the limit off |
| `BHARATDATA_CORS_ORIGINS` | optional | comma-separated browser origins; default any |
| `BHARATDATA_DB_CONNECT_TIMEOUT` | optional | seconds to wait for Postgres, default 10 |
| `BHARATDATA_ADMIN_TOKEN` | not set | the admin endpoint stays disabled (503); there is no ingest here to report on |

### How it behaves when something is missing

`/health` always answers HTTP 200 (so the platform never restarts a service just because Postgres is down); the body
says what is wrong, with fixed words and no connection details:

```json
{"status": "degraded", "dependencies": {"database": "ok", "redis": "unavailable"},
 "rate_limit": {"backend": "memory", "per_minute": 120},
 "data": {"registry": "ok", "datasets_published": 2, "datasets_with_snapshot": 2, "snapshot_files_missing": 0, "sample_data": true}}
```

`database` is `ok`, `unavailable`, `not_configured` or `schema_missing` (reachable but no tables: run step 3); `redis`
is `ok`, `unavailable` or `not_configured`. `status` is `ok` only if the database is `ok`, Redis is `ok` or
`not_configured`, and no snapshot file is missing. The checks have a 3-second limit. `/docs`, `/openapi.json` and 404s
need no database. Routes that do need it answer `503 {"detail": "the database is temporarily unavailable"}`, never a
traceback. A database with the schema but no snapshots gives honest empty answers (`rows: []`, "No data yet").

### Rate limit and CORS

* **Rate limit:** 120 requests a minute per client (`429` with a JSON body, `Retry-After` and `X-RateLimit-*` headers
  past it; `/health` is exempt). Counters live in Redis when `REDIS_URL` works. Without Redis, or while it is down, they
  are counted **in the API process**: a real limit on one instance, but not shared between instances and reset on every
  restart. `/health` says which (`rate_limit.backend`). A failing Redis costs one half-second timeout per 30 seconds,
  not one per request.
* **CORS:** any website may read the API from a browser (`Access-Control-Allow-Origin: *`) because it is public and
  read-only. Only `GET`/`HEAD` are allowed, credentials are never allowed, and no custom request headers are allowed,
  so a web page cannot call the token-guarded admin endpoint.

### Honest limits

* **The free web service sleeps** after a period without traffic; the first request afterwards waits for it to start
  (not measured here). Neon's free compute also suspends when idle and wakes on the next query. `/health` queries the
  database, so health checks may keep Neon awake and spend its free compute allowance (unmeasured).
* **No ingest, no beat.** Nothing on this deployment fetches anything. The data is the sample, forever, until you
  ingest elsewhere and load real snapshots.
* **Snapshot freshness.** `latest_snapshot.created_at` is when the sample was loaded, not when any government data
  changed, and `last_checked_at` is `null` (no fetch has run).
* **Ephemeral disk.** Snapshot files vanish on every restart and deploy; the database rows stay. At boot the files are
  rewritten from the bundled sample after checking they hash to what the row recorded. If the database is not reachable
  during boot, the API still starts, but `/health` reports `snapshot_files_missing` and the data routes answer 503
  until the next restart.
* **Real data is never overwritten** by the seed: a dataset whose latest snapshot is not sample data is skipped.

### Not verified

Nothing here has run on Render, Neon or Upstash. What *was* run: the API, the seed and the launcher against a throwaway
local Postgres and a real `uvicorn` process (`python -m bharatdata.serve` with `PORT` set), and the test suite. Not
verified: that Render accepts `render.yaml` as written; the Docker image build; Neon's pooled endpoint with this
code; the `rediss://` connection to Upstash (tests use an in-process fake of Redis); the layout of `X-Forwarded-For`
behind Render's proxy (the limiter takes the last entry, the safe choice, but if that is not the visitor's address,
visitors share buckets: raise or disable `BHARATDATA_RATE_LIMIT_PER_MINUTE`); how long a cold start takes.

## Licence and attribution

The BharatData source code and documentation are released under the [MIT License](LICENSE).

Datasets are republished under the Government Open Data License – India (GODL), with the attribution recorded in each
registry entry; the MIT licence does not cover the datasets. BharatData is not a Government of India product and is not
endorsed by it.
