# BharatData metrics

Generated 2026-12-07 05:46:35 UTC by `python scripts/metrics.py --demo --latency --output docs/metrics-local.md`.

> **These are local, fixture-based numbers. They are NOT production measurements.** Everything below the sections named here was produced on a development machine from the repository's own golden fixtures, served through a mocked data.gov.in: no real government data was fetched, no deployed system was touched, and no figure here says anything about production traffic, real data volumes or the live service.

Fixture-based sections: section 1 (data); section 2 (latency).

## 1. Data in the database and the clean zone

Source: a throwaway local database seeded by this script with the real fetch -> clean -> snapshot pipeline over the golden fixtures (mocked HTTP) — not real data.gov.in data

| dataset | finished runs | fetch success rate | records fetched | snapshots | latest snapshot | snapshot files |
|---|---|---|---|---|---|---|
| `daily-mandi-prices-agmarknet` | 3 (3 succeeded, 0 failed) | 100.0% (3 of 3) | 24 | 2 | 8 rows, 2026-12-07 05:45:34 UTC | 2 of 2 present, row counts match |
| `realtime-aqi-by-station` | 2 (2 succeeded, 0 failed) | 100.0% (2 of 2) | 22 | 1 | 11 rows, 2026-12-07 05:45:34 UTC | 1 of 1 present, row counts match |

All datasets together: fetch success rate 100.0% (5 of 5).

- *finished runs* are `succeeded` + `failed` rows of `fetch_runs`; runs still `running` are not counted in the rate.
- *records fetched* is the sum of `records_fetched` over succeeded runs: every fetch re-reads the whole source, so this counts records pulled, not distinct records. *latest snapshot* is the current size.
- A *snapshot* exists only when the cleaned data changed, so snapshots can be fewer than runs.

In the registry but with no row in `datasets` (never synced, so no run or snapshot can exist): `imd-rainfall`, `petrol-diesel-prices-by-city`, `pincode-directory`.

Clean zone on disk: 3 Parquet file(s), 12.5 KiB.

## 2. Latency of `GET /v1/datasets/{slug}/rows` (local, seeded fixtures)

### Method

- **What is timed:** one HTTP request from a Python `http.client` connection to the real API (uvicorn, 1 worker process, no proxy, no TLS) until the whole response body is read. Every response must be HTTP 200 with the expected number of rows, or the run stops; a failed request is never counted as a fast one.
- **Warm:** per scenario, 20 untimed warm-up requests, then **200 timed requests**, one after another on one keep-alive connection (one client, no concurrency).
- **Cold:** the first `rows` request after each of 5 fresh server starts (the server already answers `/health`, so imports are done; the request pays for the first database connection, registry load and Parquet read).
- **Percentiles:** nearest-rank (p50 = the sample at rank ceil(0.50 n), p95 = ceil(0.95 n)).
- **Where:** client and server on the same machine, loopback only, with a throwaway Postgres reached over a local socket. The API opens a new database connection per request (no pool), and that is included.
- **Data:** the snapshots seeded below, which are the golden fixtures: **8 mandi rows and 11 AQI rows**. These files are tiny, so this measures the fixed cost of a request (HTTP, FastAPI, a Postgres lookup, DuckDB opening a Parquet file), **not** how latency grows with dataset size.

### Machine

- OS: Linux 7.0.0-44-generic (x86_64)
- CPU: AMD EPYC 9D64 88-Core Processor
- logical CPUs: 4
- Python: 3.12.3
- uvicorn / fastapi: 0.54.0 / 0.163.1
- duckdb / pyarrow: 2.0.1 / 26.0.1

A shared development sandbox, not a dedicated or production-like host: expect noise, and expect different numbers anywhere else.

### Warm requests (milliseconds)

| scenario | n | min | p50 | p95 | max | mean |
|---|---|---|---|---|---|---|
| baseline: `GET /health` (no database, no Parquet) | 200 | 0.83 | 1.25 | 3.03 | 5.98 | 1.42 |
| mandi, default (all 8 rows) | 200 | 38.12 | 45.82 | 65.74 | 132.01 | 48.48 |
| aqi, default (all 11 rows) | 200 | 38.88 | 46.18 | 67.90 | 92.97 | 48.58 |
| mandi, `state=Maharashtra` + date range (1 row) | 200 | 39.17 | 45.87 | 59.29 | 76.78 | 47.57 |
| aqi, `limit=5`, second page (cursor) | 200 | 40.68 | 50.24 | 71.45 | 146.43 | 53.57 |

### Cold first request (milliseconds)

5 fresh server starts, first `mandi, default` request each: 102.1, 99.9, 120.4, 92.0, 96.6 (min 92.0, max 120.4). Too few samples for a percentile, so none is given.

### Where the time goes (building blocks, timed separately)

The same libraries the API calls, each timed on its own in this process (100 calls). The API creates a new DuckDB database and a new Postgres connection on every request, so both costs below are paid per request. These explain the order of magnitude; they do not add up exactly to a request.

| building block | n | p50 | p95 |
|---|---|---|---|
| Postgres: open a connection and close it (psycopg2) | 100 | 3.96 | 5.08 |
| DuckDB: create a new in-memory database, `duckdb.connect()`, and close it | 100 | 29.14 | 42.49 |
| DuckDB: read the whole mandi snapshot through an already-open connection | 100 | 1.66 | 1.97 |

### What the seed did

| # | dataset | fetch served | records fetched | snapshot |
|---|---|---|---|---|
| 1 | `daily-mandi-prices-agmarknet` | golden page | 8 | created |
| 2 | `daily-mandi-prices-agmarknet` | golden page again (nothing changed) | 8 | unchanged |
| 3 | `daily-mandi-prices-agmarknet` | golden page with one modal price changed (1350 -> 1400) | 8 | created |
| 4 | `realtime-aqi-by-station` | golden page | 11 | created |
| 5 | `realtime-aqi-by-station` | golden page again (nothing changed) | 11 | unchanged |
