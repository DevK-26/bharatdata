# BharatData architecture

BharatData fetches open datasets published by the Government of India on the OGD Platform India (data.gov.in),
cleans them with rules that are written down and tested, keeps every version, and serves the result through a
read-only JSON API and plain dataset pages. Every dataset carries its source, licence (GODL-India) and attribution
as fields of the data model, not as a footer. BharatData is not a Government of India product.

This document describes how the system is put together and why. How to run it is in the [README](../README.md),
how to deploy it in [deploy.md](deploy.md).

## System overview

```mermaid
flowchart LR
  source["data.gov.in<br/>(OGD Platform India)"]
  registry[("registry/*.yaml<br/>one file per dataset")]
  beat["beat<br/>scheduler"]
  redis[("Redis<br/>task queue")]

  subgraph worker["ingest worker (Celery)"]
    fetch["fetcher"]
    raw[("raw zone<br/>immutable JSON + SHA-256")]
    clean["connector clean()<br/>fix list + Health Score"]
    snap["snapshot engine<br/>content hash"]
  end

  clean_zone[("clean zone<br/>one Parquet file per snapshot")]
  pg[("Postgres<br/>catalogue, run log,<br/>snapshot metadata")]
  api["API (FastAPI)<br/>/v1 JSON, pages, CSV"]
  caddy["Caddy<br/>HTTPS, routing"]
  users(["developers and browsers"])

  registry -->|cron per dataset| beat
  beat --> redis
  redis --> fetch
  source -->|"HTTPS, paginated"| fetch
  fetch --> raw
  raw --> clean
  registry -->|"schema, published flag"| clean
  clean --> snap
  snap --> clean_zone
  snap --> pg
  fetch -->|"run log"| pg
  users --> caddy
  caddy --> api
  api --> pg
  api -->|"DuckDB reads in place"| clean_zone
```

The same picture as text, following one dataset from the source to a reader:

```
source -> fetch -> raw zone -> clean() -> snapshot (only if changed) -> Parquet file + snapshots row
                      \__________ one fetch_runs row records the whole chain __________/
reader -> Caddy (HTTPS) -> API -> Postgres (which snapshot is latest?) -> DuckDB over that Parquet file -> JSON / HTML / CSV
```

## Components

| Component | Where | Responsibility |
|---|---|---|
| Registry | `registry/*.yaml`, `src/bharatdata/registry.py` | One file per dataset: source, resource id and whether it is verified, refresh schedule (cron, UTC), the schema of the cleaned data, licence, attribution, and a `published` switch. The loader validates every file and fails loudly with one error naming every problem; nothing is half-loaded |
| Fetcher | `src/bharatdata/ingest/fetcher.py` | Reads a data.gov.in resource page by page (`limit`/`offset`), retries with exponential backoff on 429, 5xx and network errors (honouring `Retry-After`), writes each page to the raw zone. The API key comes only from the environment. A dataset whose resource id is not verified is not fetched |
| Scheduler | `src/bharatdata/ingest/schedule.py`, `worker.py` | Celery Beat entries are generated from the registry's cron expressions, so no dataset or schedule is written in code. A broken registry stops the worker and beat at start-up |
| Run log | `src/bharatdata/ingest/runlog.py`, table `fetch_runs` | One row per fetch attempt: `running` (committed before any network call), then `succeeded` with the raw paths and counts, or `failed` with the error text |
| Cleaning framework | `src/bharatdata/clean/` | Pure coercers (dates, numbers, identifiers, states), canonical state and district reference data, the per-dataset `clean()` contract, the fix list, and the Health Score. One module per dataset under `clean/connectors/` |
| Snapshot engine | `src/bharatdata/store/` | The content hash, the typed Parquet writer, and the rule "a new snapshot only when the cleaned data changed" |
| Read API and pages | `src/bharatdata/api/` | FastAPI: the public JSON API under `/v1`, server-rendered dataset pages and CSV downloads, `/health`, a per-client rate limit, CORS for browsers, and a token-guarded run-log endpoint |
| Catalogue database | `db/schema.sql` | Postgres tables `datasets`, `fetch_runs`, `snapshots`, `users`, `api_keys` |
| Edge | `deploy/caddy/`, `docker-compose.yml` | Caddy terminates HTTPS and is the only published port; Redis carries the task queue |

## Data flow: fetch, raw, clean, snapshot, serve

1. **Trigger.** Beat fires one task per dataset on its cron schedule. The task first upserts the dataset's registry
   entry into `datasets` (the YAML is the source of truth), then opens a `fetch_runs` row in state `running`.
2. **Fetch.** The fetcher pages through the resource until the source has no more records. A page that cannot be
   fetched after the configured retries fails the run; pages already stored stay listed on the run.
3. **Raw.** Each page is written byte for byte to `<raw zone>/<slug>/<UTC timestamp>.json`, created exclusively so an
   existing file is never overwritten, with a `.meta.json` sidecar holding the source URL (without the key), the
   fetch time, the SHA-256 and the record count. Nothing is cleaned yet.
4. **Clean** (published datasets only). The raw records go through the dataset's `clean()`. Every change to a value
   is recorded as a rule application; the framework raises if a value differs from the raw one without a recorded
   rule. The output has exactly the registry's columns with the declared types. Alongside come the fix list and the
   Health Score.
5. **Snapshot.** The cleaned records get a deterministic content hash. If it equals the dataset's latest snapshot,
   nothing is written. Otherwise a Parquet file `<clean zone>/<slug>/<UTC timestamp>-<hash prefix>.parquet` and a
   `snapshots` row are created together: the dataset's catalogue row is locked, the file is written under a
   temporary name, fsynced and renamed, then the row is committed. A committed row therefore always has a complete
   file. An empty result and a partial fetch are refused, so a failed or truncated fetch can never replace good data.
6. **Close the run.** The `fetch_runs` row becomes `succeeded` only after every stage worked. A failure in any stage
   makes it `failed`, with the error text prefixed by the stage (`cleaning failed: ...`, `snapshot failed: ...`),
   and the exception is re-raised so the task itself is marked failed too. The raw pages stay on disk.
7. **Serve.** The API reads the latest snapshot's row from Postgres and the file from the clean zone, through DuckDB,
   in place: filters, date ranges and cursor pagination run as SQL over the Parquet file, with every value a bound
   parameter. Only datasets with `published: true` exist as far as the API is concerned; any other slug is a plain
   404.

## Design decisions and why

### The raw zone is immutable

Every response is stored exactly as received, with a hash and a timestamp, before anything touches it. If a cleaning
rule turns out to be wrong, the data is re-cleaned from raw; it is never necessary to fetch history again, which is
the thing that may no longer exist at the source (a portal that overwrites its dataset keeps no past). Files are
created exclusively and never opened for writing again.

### Snapshots are content hashes

A version of a dataset exists only if its cleaned data changed, so storage grows with change, not with the number of
fetches, and "what changed" is a real difference rather than noise. For that to be true the hash has to depend on the
data alone, so the canonical form is fixed:

* each record is one JSON object with sorted keys, no insignificant whitespace and ASCII-only escapes; values are
  exactly the typed values of the cleaning contract (`1500` and `1500.0` are different); floats use the shortest
  round-trip form, and NaN or infinity are refused;
* records are sorted by that canonical string, so the same set of rows hashes identically in any order, and a
  duplicated row still counts;
* the hash input starts with a header of the column names and types and a format tag, then every row; the digest is
  SHA-256 hex, which is what `snapshots.content_hash` stores. Changing any rule requires a new format tag, so a change
  to the rules produces one deliberate new snapshot per dataset instead of a silent drift;
* deliberately **not** hashed: the fix list, the Health Score, fetch time and run id. Fetching identical data again,
  or changing a connector in a way that yields identical cells, creates no snapshot.

"Changed" means different from the **latest** snapshot, not from any earlier one: data can return to an earlier state,
so A, B, A is three snapshots. Each snapshot keeps its own file, so retiring an old one can never break a newer one.

### Parquet and DuckDB for the data, Postgres for the catalogue

Analytical reads over a dataset (filters, ranges, ordering, scanning a whole snapshot to stream a CSV) suit a columnar
file and an embedded engine; there is no second database to load rows into and no table per dataset to migrate. Postgres
holds what it is good at: the catalogue, the run log, snapshot metadata, users and keys. Parquet files are written with
an explicit schema taken from the registry's declared types, never inferred, so a file round-trips the cleaned records
exactly.

### Each connector is config plus one function, and ships with a golden test

A dataset is one registry file and one `clean()` in its own module, discovered automatically. No connector is accepted
without a golden test: a raw fixture, the exact cleaned output and the exact fix list, written by hand and compared
with equality. A test fails for any registered connector that lacks them. Golden tests pin the behaviour that matters
(a day that is not swapped with a month, a missing price that is not zero, a misspelt state that is flagged and not
guessed) so a change to a rule shows up as a diff in a reviewed file, not as a silent change in published data.

### The fix list: every change is accounted for

Cleaning produces a structured list of what was done: each value that changed, with its field, the rule, the value
before and after; each value that could not be cleaned and why; exact counts per rule; and the fields that were
dropped. It is a faithful account, not a log written on the side: an audit recomputes from the raw and the cleaned
records alone which cells differ, and checks that every difference has an entry, every entry is a real difference, the
steps chain from raw to cleaned, and the counts equal the entries. The list is capped in size but the counts never are.

### Never guess

A value that cannot be cleaned unambiguously becomes a failure marker (missing, plus an issue): never zero, never a
guessed date, never a day and month swapped to make it parse, never a fuzzy match to the nearest state name. A value
that is not in a reference list passes through unchanged and is flagged, so an unknown is visible instead of silently
mapped to something plausible.

### Licence, source and attribution are part of the schema

`source`, `licence` and `attribution` are required fields of every API response model, and the dataset pages and CSV
downloads carry them (the CSV as `X-Licence`, `X-Source` and `X-Attribution` headers). A resource id is recorded only
when it has been verified; until then it is `null` and the registry says so, and the API reports it honestly.

### Failures are visible

A failed fetch is a `failed` row with its error text, not a missing one. A broken registry is an error naming every
problem, not a partial catalogue. When the database is down or a snapshot file is unreadable, the API answers 503 with
a fixed, generic body and writes the real cause to the server log; the response never leaks a path or a library
message. The admin endpoint is closed (503) unless a token is configured.

## Public surface

| Path | Returns |
|---|---|
| `GET /v1/datasets` | the published datasets with schema, schedule and latest snapshot, freshest first |
| `GET /v1/datasets/{slug}` | one dataset's metadata, columns, filters and latest snapshot |
| `GET /v1/datasets/{slug}/rows` | rows of the latest snapshot: `limit`, opaque `cursor`, `from`/`to` on the dataset's date column, exact case-insensitive filters on string columns; an unknown parameter is a 422, never ignored |
| `GET /v1/datasets/{slug}/snapshots` | the version history, newest first |
| `GET /datasets/{slug}` and `/datasets/{slug}.csv` | a server-rendered page (escaped, with a strict content security policy) and the whole latest snapshot as CSV, streamed |
| `GET /health` | liveness plus per-dependency status (`ok` or `degraded`; always HTTP 200) |
| `GET /admin/fetch-runs` | the run log, newest first, with the `X-Admin-Token` header |

Cursors are keyset-based on the row position within one immutable file and pin the snapshot they were issued for, so a
newer snapshot arriving during a walk never shifts the pages.

## Limits of the current implementation

* **No live data.** No call to data.gov.in has been made: there is no API key, the resource ids in the registry are
  unverified (`resource_id: null`, `TODO_VERIFY`), so a scheduled run fails visibly. The cleaning, snapshot and serving
  code has been exercised on fixtures shaped like the source, with HTTP mocked. The real field names, formats, time
  zone of timestamps and units are unconfirmed.
* **Reference data is partial and unverified.** The list of 28 states and 8 union territories, with its spelling
  variants, was written from general knowledge and is marked `verified_against: TODO_VERIFY` until it is checked
  against an official source. District lists cover only some states, so a district outside the list is flagged
  `district_unknown` rather than corrected.
* **Not built.** API keys (the tables exist, nothing uses them), a response cache, a Parquet download,
  search, and a website beyond the server-rendered page. The Health Score and the fix list are computed on every run
  and summarised in the task result; they are not stored or displayed yet.
* **Performance is only measured locally.** The API creates a new DuckDB database and a new Postgres connection for
  every request. See [metrics-local.md](metrics-local.md) for what that costs on fixture-sized data on a development
  machine; nothing has been measured on realistic data volumes or under concurrent load.
* **Single machine.** One Compose stack on one VM; a killed worker leaves a `running` row in the run log that nothing
  reaps yet, and database schema changes are applied by hand.
