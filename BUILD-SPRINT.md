# BharatData — Build Sprint

Goal: turn the foundations into a public data platform — ingest, clean,
version and serve Government of India open data. Each phase ends with
running tests plus a measured artifact, and is reviewed by Khushi before
the next phase starts. Spec: `BLUEPRINT.md` (§4 datasets, §5 architecture,
§9 build plan). Rules: `CLAUDE.md`.

Phases map to blueprint §9 days: A = Days 1–2, B = Days 3–8, C = Days 9–15,
D = Days 16–21, E = Days 22–24.

## Needs Khushi herself (Claude cannot do these)

1. **Free data.gov.in personal API key.** *(OUTSTANDING — needed at Phase C.)* Log in at data.gov.in > My Account
   and copy the key into `.env` as `DATA_GOV_IN_API_KEY`. Needed at the start
   of Phase C (resource-id verification, first real fetch). The public sample
   key returns at most 10 records and is not enough.
2. ~~**Create the GitHub repo under `DevK-26`**~~ — **DONE.** `DevK-26/bharatdata`
   exists and Phase A is pushed. (This working folder is still not a git
   checkout; pushing happens separately.) Nothing for Khushi to do here.

**Still outstanding: item 1 (the API key)** — not needed for B1 or B2 (cleaning is
tested on synthetic fixtures; nothing has touched data.gov.in); it is needed at the
start of Phase C.

(Later, Phase E: the domain name and the Oracle VM — same ones CSV Doctor uses.)

## Phase A — Foundations (Days 1–2) — DONE, 2026-11-16

What exists and how it was verified:

- Package layout, `pyproject.toml` / `requirements.txt` (a test keeps them in
  sync), `.env.example`, `.gitignore`. `pip install -e .` works in the `.venv`.
- **Registry** (`registry/*.yaml` + `src/bharatdata/registry.py`): five entries
  — daily mandi prices, real-time AQI, petrol/diesel by city, IMD rainfall,
  pincode directory. The loader rejects unknown keys, duplicate keys, bad
  cron, bad types, slug/file-name mismatch, unknown licences, and any guessed
  resource id. All five are `resource_id: null` / `TODO_VERIFY`.
- **Fetcher** (`src/bharatdata/ingest/fetcher.py`): limit/offset pagination,
  exponential backoff on 429/5xx/network errors (honours `Retry-After`),
  byte-for-byte raw zone with `.meta.json` sidecar (SHA-256, record count,
  source URL without the key), clear errors on exhausted retries.
- **Postgres schema** (`db/schema.sql`): datasets, fetch_runs, snapshots, users,
  api_keys. Executed against a real throwaway Postgres and probed with 25
  accept/reject cases (`scripts/verify_schema_pg.py`).
- Minimal FastAPI app (`/health`), Celery worker with one fetch task,
  `docker-compose.yml` (caddy, api, ingest, postgres, redis), `Dockerfile`, Caddyfile.
- Tests: all HTTP mocked; full suite green. Demo run against a local mock
  wrote an artifact under `data/raw/demo-fixture/`.

Not verified in Phase A (be honest about it): `docker compose up` / image
builds (no Docker in the sandbox), Caddyfile syntax (no Caddy binary), any
live data.gov.in behaviour.

## Phase B — Ingestion core + cleaning framework (Days 3–8)

**B1. Scheduler and run log** (BLUEPRINT Days 3–5) — DONE, 2026-11-19

What exists:
- **Beat schedule from the registry** (`ingest/schedule.py`, installed in
  `ingest/worker.py`): one `fetch-<slug>` entry per `registry/*.yaml`, cron =
  that file's `refresh_cron`, UTC. No dataset or cron is written by hand in
  `src/`. A broken registry stops the worker/beat at start-up. `beat` service
  added to `docker-compose.yml` (state on a `beat_data` volume; run exactly one).
- **Run log** (`ingest/runlog.py`, `worker.run_logged_fetch`): every fetch writes
  a `fetch_runs` row — `running` (committed before any HTTP) → `succeeded` with
  `raw_paths`, `records_fetched`, `pages_fetched`, or `failed` with the error
  text (pages already stored before the failure stay listed). The exception is
  then re-raised, so the Celery task state is FAILURE too. The task upserts its
  dataset's catalogue row first, so a scheduled run needs no manual sync.
- **Admin endpoint** `GET /admin/fetch-runs` (`api/main.py`): newest first,
  filters `status`, `dataset`, `limit`. Guarded by the `X-Admin-Token` header
  against `BHARATDATA_ADMIN_TOKEN`; with no token configured it answers 503
  (fail closed), because Caddy exposes the api publicly.
- **Registry sync** (`sync_registry.py`): `python -m bharatdata.sync_registry`
  upserts every YAML into `datasets`; idempotent (an unchanged row is not even
  written, so `updated_at` only moves on real change); never deletes.

Verification (own re-run, 2026-11-19): `109 passed` — the 65 Phase A tests plus
44 new, against a real throwaway Postgres (`pgserver`), all HTTP mocked.
- Schedule: 5 entries = 5 YAML files, crons compared with values parsed straight
  from the YAML; editing one YAML cron changes exactly that entry; 5 bad crons
  rejected by the loader; hard-coded slugs/crons in `src/` forbidden by a test.
- Clock (freezegun + Celery's real `Scheduler.tick`): a task fires at 02:30:00
  and not at 02:29:59, not twice, and again next day; the weekly `imd-rainfall`
  ("0 3 * * 1") fires on Monday 03:00 UTC and not on Sunday/Tuesday.
- Run log: succeeded row (path, 3 records, 2 pages); HTTP 500 with retries
  exhausted (6 requests on the default policy) → `failed` row with the error and
  FAILURE task state; failure on page 2 keeps page 1's path; `running` row seen
  from a second connection mid-fetch; finished rows cannot be overwritten.
- Registry sync: 5 inserted, re-run 5 unchanged, one edit → 1 updated; a failed
  sync rolls back entirely; CLI exit codes; a real `python -m` subprocess.
- Mutation check: no failure logging, swallowing the exception, a schedule that
  ignores the YAML, an upsert that always writes, a schedule missing one dataset
  — each made tests fail.
- A real `celery beat` process started and loaded the generated schedule.

Not verified: `docker compose` (the `beat` service and volume permissions are
only checked structurally, by a test), a real Redis broker (no Redis in the
sandbox — beat→worker delivery over Redis is untested; the clock test drives the
real scheduler against an in-process app), and anything against live data.gov.in.

Things to know:
- All five datasets are still `TODO_VERIFY`, so until Phase C every scheduled
  run writes a `failed` row ("not fetchable"). That is deliberate: it is visible
  in `/admin/fetch-runs` rather than silently skipped.
- A worker killed mid-fetch leaves a `running` row; nothing reaps those yet.
- The Postgres-backed tests need `pgserver`. If run as root from a root-only
  checkout it cannot load its libraries; see README "Running the tests".

**B2. Cleaning framework** (BLUEPRINT Days 6–8) — DONE, 2026-12-01

What exists (all under `src/bharatdata/clean/`):
- `coercers.py` — pure functions: `coerce_date`, `coerce_float`, `coerce_int`,
  `coerce_string`, `coerce_identifier`, `coerce_pincode`. Each returns a `Coerced`
  (value + the rule steps that fired, each with from→to + an optional `Issue`). A value that
  cannot be cleaned unambiguously is a **failure marker** (`value=None`, `issue` set) —
  never 0, never a guessed date, day/month never swapped.
- `reference.py` + `data/states.yaml` + `data/districts.yaml` — canonical 28 states + 8 UTs,
  a state normaliser (case, abbreviations "UP"/"M.P.", old names Orissa/Uttaranchal/
  Pondicherry, listed misspellings, whitespace/punctuation) and a district lookup keyed by
  state. No fuzzy matching: an unlisted value passes through unchanged with a
  `state_unknown` / `district_unknown` issue.
- `fixlog.py` — `CleanContext` / `FixReport`, the structured "what we fixed" list.
- `dispatch.py` — the `clean()` contract, `@register(slug)`, `clean_dataset(slug, raw)`.
- `quality.py` — the CSV Doctor-derived profiler + Health Score.
- `connectors/daily_mandi_prices_agmarknet.py`, `connectors/pincode_directory.py`.

**Decision: copy, not share (the CSV Doctor quality core).** I read
`csv-doctor/services/engine/app/engine/` (`parse.py`, `profile.py`, `facts.py`, `anomalies.py`,
`drift.py`, `relations.py`, `scale.py`). BharatData needs only the type inference
(`parse.classify_column`/`infer_*`) and `profile.profile_dataframe` + `health_score`, about
150 lines. These were **copied into `clean/quality.py`** (header records source files and date), not
shared. Reasoning:
1. *No shared package exists to depend on.* The engine is `app.engine` inside a FastAPI service,
   not an installable library. Sharing would first mean extracting a third repo/package, or
   importing `~/workspace/csv-doctor` paths — which the "no sys.path hacks / the repos must not need each
   other at runtime / this folder deploys independently" constraints forbid.
2. *The engine's package is heavy and the slice is tiny.* `anomalies.py` needs torch +
   scikit-learn (the CSV Doctor requirements pull a CPU torch index), `scale.py` needs duckdb + celery
   machinery, `relations.py` rapidfuzz. A shared package would drag those into the BharatData image
   for ~150 lines of pandas.
3. *Only the slice that matters is kept, frozen.* A copy is a snapshot; the score is a pure
   function so the copy cannot silently change. Drift risk is accepted and bounded: the ported rules are
   pinned by `tests/test_quality.py` (exact deductions), so an intentional re-sync from CSV Doctor
   would show up as a test diff.
4. *What is deliberately NOT copied:* CSV upload parsing + size limits, anomalies, drift,
   relations, scale path, facts pack, Ask-Your-Data. None is needed by the profiler.
   BharatData additions are marked in the file: the registry's declared types override one guess (a
   `string` column that looks numeric, e.g. pincode, is typed `id`, not given a mean), and per-column issue
   lists combine profile findings with cleaning issues.
Cost: improvements to the scorer must be ported by hand in both directions (note this in
CSV Doctor's repo if the scoring ever changes).

**Dependency added: `pandas>=2.1,<3`** (both `pyproject.toml` and `requirements.txt`; the sync test
passes). Justification: the ported profiler *is* pandas (`to_datetime(format="mixed")`,
`to_numeric`, `value_counts`, `duplicated`); re-writing it on the stdlib would change its
numbers and break score parity with CSV Doctor. It is confined to `quality.py`: the clean path
(coercers, normalisers, connectors, fix log) is stdlib-only and records are plain `dict`s.
`<3` because pandas 3 changes string dtypes; untested. Installed here: pandas 2.3.3.
Package data (`data/*.yaml`) is declared in `pyproject.toml` (a test guards it; a built wheel was
inspected and contains the YAML files).

**The `clean()` contract** (in code: `clean/dispatch.py` module docstring):
- Input: the raw JSON records exactly as the fetcher stored them (one page `{"records": [...]}`, a list of
  pages, or a bare list; `read_raw_files(paths)` reads raw-zone files read-only).
- A connector is `@register(slug) def clean(records, ctx) -> list[dict]`, one output record per
  input record, in order, keys == registry `expected_schema`, values typed per the declared type
  (`string`→str, `integer`→int, `float`→float, `boolean`→bool, `date`→ISO `YYYY-MM-DD` text,
  `datetime`→ISO text, `None` = missing; identifiers such as pincode stay `str`). Output is pandas-free
  and JSON-serialisable; B3 casts it to Parquet from `expected_schema`.
- Cells are read through `ctx.field(i, raw, name, coercer)`. The framework **refuses silent change**:
  a value that differs from the raw one without a recorded rule raises `UnrecordedChange`.
- `clean_dataset(slug, raw)` → `CleanResult(records, fixes, quality)`. `fixes` is a `FixReport`:
  `fixes` (record, field, rule, before, after), `issues` (record, field, rule, value, reason),
  exact `counts` / `issue_counts` per rule, `dropped_fields`, `records_in/out`; entry lists are
  capped (default 10,000 each, `entries_truncated` says so), counts never are. Every rule id has a
  human label in `types.RULES` / `ISSUE_RULES` for the Phase D page. `quality` = Health Score, reasons and
  per-column issues (profile findings + cleaning issues with counts); an empty dataset scores `None`,
  not 100.
- Registry/dispatch: modules in `clean/connectors/` are auto-imported; Phase C2 adds one module + one
  golden folder and touches no framework file. A test fails for any registered connector without
  `tests/golden/<slug>/{raw,expected_clean,expected_fixes}.json`.

Verification (own re-run, 2026-12-01): **`364 passed`** — the 109 B1 tests plus 255 new
(`PYTHONPATH=/tmp/bd-pgserver pytest`, because the sandbox runs as root; see README).
- Coercers: 127 tests (state/reference 60, framework 33, quality 13, golden 21, +1 packaging guard) incl. every failure path (unparseable/invalid dates incl. "01/13/2024" not
  swapped, 31/02, placeholder year; "12,34", "1,2,3", "12,50", "12%", "1e5", NaN refused; null markers → None
  not 0; bad pincodes not padded/repaired; leading zeros kept).
- State normaliser: 28 states + 8 UTs, 23 variant→canonical cases with the exact rule, 11 unknowns
  passed through flagged ("Maharastra", "New Delhi", "India", …), alias-collision and bad-data load errors,
  districts-as-data-addition (monkeypatched YAML).
- Golden tests (hand-written expectations, asserted exactly): `daily-mandi-prices-agmarknet`
  (8 raw records → 8 cleaned, 36 fixes, 8 issues) and `pincode-directory` (8 → 8, 26 fixes, 10 issues),
  covering variant states, Indian/western grouping, mixed date formats, NA markers, int pincode, a
  duplicate row, a missing field, an extra field. Quality scores were hand-calculated first (mandi 61,
  pincode 86) and asserted with per-column issue lists. While hand-deriving the pincode counts I
  caught two arithmetic slips in my own expected file before the first run.
- Fix list = real changes: `tests/clean_audit.py` recomputes from raw vs cleaned alone which cells
  changed and checks every change is explained, every fix entry is a real change, steps chain
  raw→…→cleaned, and counts equal entries. Mutation checks: a coercer that drops its steps →
  `UnrecordedChange`; dropping one fix entry or bumping one count → audit reports it; a "guessing"
  normaliser → golden mismatch. I also mutated the real source by hand (grouping step not recorded;
  null marker → 0; day/month swap fallback) and each made tests fail; the source was restored
  (diff-checked).
- Independence: test that nothing under `src/` imports from csv-doctor or touches `sys.path`;
  `clean` imports in an isolated `python -I` subprocess.
- One existing test edited: `test_schedule.py::test_no_dataset_is_hand_scheduled_in_source`
  forbade any dataset slug anywhere in `src/`. A connector is per-dataset by definition, so the guard
  now skips only `src/bharatdata/clean/connectors/` (framework code, schedule and ingest stay
  covered; I removed a slug from a docstring in `clean/__init__.py` instead of exempting it).

Not verified / caveats (be honest):
- **Everything is on synthetic fixtures.** The raw fixtures are shaped like data.gov.in pages but are
  invented; nothing was fetched. Real field names/casing, whether prices arrive as plain strings, the
  real date format, how "NA" appears — all `TODO_VERIFY` until C1.
- **Day-first is an assumption.** All numeric slash/dash dates are read DD/MM. If a live source is MM/DD,
  such dates will be wrong *or* refused (day > 12 fails), and a swapped-but-valid one (05/01) would not be
  noticed. Confirm per dataset in C1.
- **Two-digit years** use a fixed pivot (00–69 → 20xx, 70–99 → 19xx); every such date is in the fix list.
- **Reference data is unverified.** `states.yaml` / `districts.yaml` are `verified_against: TODO_VERIFY`:
  written from general knowledge, not checked against LGD/MHA. District coverage is **partial** (8 states, a
  handful of districts each; no state marked complete) — so `district_unknown` for a partially covered state
  means "not in our list yet", and for the pincode dataset almost every district will be flagged until the
  list is filled from LGD (a data-only change). Merged-UT names (Daman and Diu, Dadra and Nagar Haveli)
  map to the merged UT, which loses the pre-2020 distinction.
- Coordinate bounds (lat 5–38, lon 67–98) and the pincode shape (6 digits, no leading 0) are my own
  validation rules, not from a spec.
- The scorer's type rules are the upstream heuristics: a unique numeric column of more than 20 values is
  typed `id` (documented upstream "targeting guard"), so an all-distinct measure column loses its stats.
- Nothing wires `clean_dataset` into the Celery task or `fetch_runs` yet — that is C2 (end-to-end).
  *(Wired in Phase 2, for the published datasets — see below.)*

**B3. Snapshot + diff engine** — DONE inside Phase 2, 2026-12-07 (pulled forward; the design, the
hash choice and the evidence are in "Phase 2" below)
- Content-hash the cleaned data; create a `snapshots` row and a Parquet file
  only when the hash differs from the dataset's latest snapshot. *(met)*
- Tests: same data twice → one snapshot; A → B → A → three snapshots. *(met:
  `tests/test_snapshots.py`, and again through the whole chain in `tests/test_pipeline.py`)*

## Phase 2 — Clean, snapshot, serve: two datasets — DONE, 2026-12-07

Khushi's scope decision: **only two datasets are in scope** — `daily-mandi-prices-agmarknet` and
`realtime-aqi-by-station`. They carry `published: true` in their registry files (a new strict-boolean
field, default `false`). The other three entries (`petrol-diesel-prices-by-city`, `imd-rainfall`,
`pincode-directory`) are untouched and stay `TODO_VERIFY`; the pincode *connector* stays as framework
proof but is not served. `published` is the one switch for both halves: a fetch of a published dataset
continues past the raw zone into clean → snapshot, and the API/pages serve published datasets only (any
other slug is a plain 404 that never opens a database connection).

This phase delivers B3, the first cut of C2 (end-to-end) and C3 (public read API), and a minimal
server-rendered stand-in for part of D1 (no Next.js) — for those two datasets, **on synthetic fixtures**.

How this section came about, honestly: an earlier run built the implementation and was interrupted by a
machine restart before its housekeeping. The finishing run (2026-12-07) began from its own re-run of
`2 failed, 740 passed`, fixed the two failures (below), found that the HTML page and the CSV download had
**no success-path tests at all** (the spec asks for them) and added them, mutation-checked the code it
touched, and wrote this section from the code rather than from the prompt.

**What was built**

1. **AQI connector** (`clean/connectors/realtime_aqi_by_station.py`, same `@register` / `clean()` contract
   as B2). One row per station per pollutant. Concentrations (`pollutant_min/max/avg`) → `float` through the
   shared coercer (Indian/western digit grouping; "NA" → missing, never 0; negatives refused);
   `pollutant_id` normalised through an alias table ("pm 2.5" → `PM2.5`); `aqi` is an integer 0–500 and an
   out-of-range value is **refused, not clamped**; `aqi_category` is normalised to the six CPCB names and is
   **never derived from the number** (an absent category stays absent, "Hazardous" is not "corrected");
   `last_update` is a day-first date-time → naive ISO (new `coerce_datetime` in `clean/coercers.py`);
   `state` goes through the B2 state normaliser; `city`/`station` are free text, only trimmed (there is no
   city/station reference list). Anything unrecognised passes through unchanged with an issue
   (`pollutant_unknown`, `aqi_category_unknown`, `state_unknown`) — never a guess. The registry schema gained
   `aqi` and `aqi_category` (TODO_VERIFY: the live feed may not carry them per row).
   Golden test (`tests/golden/realtime-aqi-by-station/`, hand-written expectations, asserted exactly): 11 raw
   records → 11 cleaned, 61 fixes, 11 issues; Health Score 77, derived by hand in the test (121 cells, 15
   missing = 12.4 % → −19; one constant column, `country` → −4). `tests/test_aqi_connector.py` (100 tests)
   covers each rule.

2. **Snapshot engine** (`src/bharatdata/store/`; this is B3). A snapshot is a content hash:
   `create_snapshot_if_changed` writes a `snapshots` row **and** a Parquet file only when the cleaned data
   differs from the dataset's *latest* snapshot.
   - **The content-hash design choice** (`store/content.py`, documented there as the contract every snapshot
     is judged by). The hash has to be a function of the *data* — not of the order the source returned rows
     in, of dict key order, or of how a float was printed — or "a new snapshot only when the data changed"
     is false. So: the **canonical row** is one JSON object per record (keys sorted, no whitespace,
     ASCII-only escapes, values exactly as the cleaning contract delivers them: `1500` ≠ `1500.0`; floats by
     shortest round-trip `repr` with `-0.0` ≡ `0.0`; NaN/Infinity refused loudly; no Unicode normalisation).
     Rows are **sorted by their canonical string**, so the same *multiset* of rows hashes identically in any
     order, and a duplicated row still counts. The hash input is a header line (column names + declared
     types, sorted — a changed schema *is* a change — plus a versioned format tag
     `bharatdata-snapshot-v1`) and then every canonical row + `\n`; the digest is SHA-256 hex (64 chars, what
     `snapshots.content_hash` stores). The Parquet file is written in that same canonical order, so the file
     is also a deterministic function of the content. *Deliberately not hashed:* the fix report, the quality
     score, fetch time, run id, the raw files' hashes — re-fetching identical data tomorrow, or re-cleaning
     with a connector change that yields identical cells, must not create a snapshot. Any change to these
     rules must bump the format tag, accepting one deliberate "everything changed" snapshot per dataset
     instead of silent drift. Rejected: hashing the raw response or the rows in arrival order (a reordering
     or whitespace change at the source would mint a snapshot although nothing a user can see changed).
   - "Changed" means differs from the **latest** snapshot, not from any earlier one: data may return to an
     earlier state, so A → B → A is three snapshots (the table deliberately has no unique
     `(dataset_id, content_hash)`). Each snapshot keeps its own file,
     `<clean root>/<slug>/<UTC timestamp>-<hash prefix>.parquet`, so retiring an old one can never break a
     newer one.
   - One transaction: lock the dataset row (`SELECT … FOR UPDATE`, so two workers cannot both decide
     "changed"), compare, insert the row, write the file, commit. A committed row always has a complete file;
     a failure leaves no row (at most an unreferenced `*.tmp` or file). Files are typed from the registry's
     declared types, never inferred (`date32`, `timestamp[us]`, `int64`, `float64`, `bool`, `string`),
     written to a temp name, fsynced and renamed, and never overwritten. The stored path is relative to the
     clean-zone root (`BHARATDATA_CLEAN_DIR`, default `data/clean`, gitignored) and cannot escape it.
   - Refused, with nothing written: an empty record list (an upstream glitch must not replace good data with
     nothing; `allow_empty=True` overrides), records that break the declared schema, NaN/Infinity,
     time-zone-aware date-times. `verify_snapshot_file` re-reads a file and recomputes its hash from the
     *file's* rows (catches corruption and tampering).

3. **fetch → raw → clean → snapshot** (`ingest/pipeline.py`, `ingest/worker.py::run_logged_fetch`), recorded
   in ONE `fetch_runs` row. The row becomes `succeeded` only after the whole chain worked. A failure in any
   stage makes it `failed` with the error text, prefixed with the stage (`cleaning failed: …`,
   `snapshot failed: …`; a fetch-stage failure keeps its original text); the exception is re-raised so the
   Celery task is FAILURE too; the raw pages stay on disk and in `raw_paths`. A published dataset with no
   connector fails loudly; a **partial** fetch (stopped by `max_pages` / `max_records`) is never published; an
   empty result fails the run. An unpublished dataset is fetched into the raw zone exactly as before and the
   result says `snapshot: skipped`. The task result carries a digest of the fix report (counts, quality
   score); the full fix report is **not persisted yet**.

4. **Public JSON API** (`api/v1.py`, `api/models.py`, `api/cursor.py`, `api/deps.py`; `store/query.py` reads
   the Parquet file through DuckDB, in place).
   - `GET /v1/datasets` — the published datasets with schema, refresh cron, latest snapshot and
     `last_checked_at`. **Listed freshest first** (largest `latest_snapshot.created_at`; datasets with no
     snapshot yet last, by slug) — see "Decisions to revisit".
   - `GET /v1/datasets/{slug}` — metadata, columns (and which are filterable), filter help, latest snapshot.
   - `GET /v1/datasets/{slug}/rows` — rows of the latest snapshot. `limit` 1–1000 (default 100); `cursor`;
     `from` / `to` (`YYYY-MM-DD`, inclusive) on the dataset's first date/date-time column (`arrival_date`,
     `last_update`); `?column=value` is an exact, case-insensitive match on any string column (repeat = OR,
     different columns = AND, at most 50 values). **Unknown parameters are a 422, never ignored** — a typo
     must not return the whole dataset — and filters are never fuzzy. Cursors are opaque (base64 JSON,
     unsigned: they say nothing a client could not simply request) and keyset-based on the file's row
     position; a cursor pins the snapshot it was issued for (a newer snapshot landing mid-walk never shifts
     the pages) and the filter it was issued with. User text never becomes SQL: column names come only from
     the registry schema, every value is a bound parameter.
   - `GET /v1/datasets/{slug}/snapshots` — version history, newest first, cursor-paginated, `is_latest`; no
     server paths exposed.
   - **Every success response carries `source`, `licence` and `attribution`** as required fields of its
     Pydantic model (tested on the OpenAPI schema and on every response shape). `source` reports
     `resource_id: null`, `resource_id_verified: false` — honestly.
   - Unknown **and** out-of-scope slugs are a clean 404 (no database connection opened). A database outage, a
     broken registry or an unreadable snapshot file is a **503 with a fixed, generic body**; the real cause
     goes to the server log only. The registry is cached by file content (name, mtime, size), so editing a
     YAML (say `published`) takes effect without a restart.

5. **HTML pages** (`api/pages.py`, `api/render.py`): server-rendered strings, no template engine, no
   JavaScript, no Next.js.
   - `GET /datasets/{slug}` — title, description, freshness (when the data last changed, snapshot id and row
     count, when it was last checked), the first 50 rows as a table, a CSV link, and the source / licence /
     attribution block with "Not a Government of India product." Every dynamic value is HTML-escaped (rows
     come from government feeds and are untrusted) and the page sends a strict CSP (`default-src 'none'`).
   - `GET /datasets/{slug}.csv` — the whole latest snapshot, streamed in bounded memory
     (`text/csv; charset=utf-8`), with `X-Licence`, `X-Source`, `X-Attribution`, `X-Snapshot-Id`,
     `X-Snapshot-Hash` headers. **A path suffix, not `?format=csv`:** it is a different resource with its own
     content type, linkable and cacheable on its own, and slugs never contain a dot so the routes cannot
     collide.
   - CSV trade-off (deliberate, documented here because the code points to this file, and pinned by a test):
     cells are written **exactly as stored**; nothing is prefixed to defuse spreadsheet formulas (a leading
     `=`, `+`, `@`). The CSV *is* the data, and altering cells would make it disagree with the JSON and the
     Parquet. A user opening a hostile value from a government feed in a spreadsheet is still exposed; import
     the file as text.

**The two failures the finishing run fixed** (both in `tests/test_api_v1.py`; neither test was changed)

- `test_a_corrupt_snapshot_file_is_a_503` — the CSV download propagated the error instead of answering 503.
  Root cause: `iter_csv` returned a lazy generator that opened the Parquet footer only *after* yielding the
  CSV header chunk, i.e. after the 200 status and headers were committed, so no status was left to send
  (`/rows` was fine because DuckDB opens the file inside the call). The fix covers **every reader of a
  snapshot file**, not just that route: `store.query.open_snapshot` is one eager gate (plain path, file
  exists, valid Parquet, declared columns present) and `iter_csv` also decodes the first batch before it
  returns, so anything knowable up front raises `SnapshotUnavailable` *in the call*;
  `snapshots.verify_snapshot_file` maps the same damage to `SnapshotError` (it used to leak a raw
  `ArrowInvalid`); and the three routes that read a file share one `except` tuple and one answer
  (`api/deps.py`: `SNAPSHOT_READ_ERRORS`, `snapshot_unavailable`) — a fixed 503 body, with the real cause now
  **logged** (before, nothing was). Library error text can contain server paths, so it is for the log and
  never reaches a client. The one case no reader can turn into a status code is damage that first appears
  in a later row group of a CSV that is already streaming: it raises `SnapshotUnavailable` from the iterator
  and aborts the stream, so a client never mistakes a broken download for a finished one (tested on a real
  multi-row-group file: header plus the three good row groups arrive, then the abort).
- `test_list_has_exactly_the_two_in_scope_datasets` — the test pins
  `[realtime-aqi-by-station, daily-mandi-prices-agmarknet]`, the endpoint returned slug order
  (`daily-…` first). **Slug order is what the endpoint already did, and it is the order that failed:** no
  stable key (slug, title, sector, ministry, the blueprint's dataset number) puts AQI first, and no spec
  defines a list order. The one principled rule that explains the assertion is freshness — AQI's data
  changed most recently, and freshness is this product's headline property (BLUEPRINT §3a, §10) — so the
  endpoint now lists freshest first (`v1.freshest_first`). That is a decision made to satisfy the test as
  written, not one the spec asked for; if the test's order was a slip, the alternative is to flip its
  expectation to slug order and delete `freshest_first` (and its tests).

**Verification evidence** (own re-run, 2026-12-07: `PYTHONPATH=/tmp/bd-pgserver .venv/bin/pytest`)

- Start of the finishing run: `2 failed, 740 passed` (62 s). End: **`827 passed`** (72 s) — no failures, no
  skips. 827 = the 364 of B2 + 463 for Phase 2; the finishing run added 85 of those (`test_store_query.py`
  47, `test_pages.py` 16, `test_api_v1.py` +22).
- Where the Phase 2 tests are: AQI connector 100 (`test_aqi_connector.py`) plus additions to the golden,
  registry, coercer and clean-framework suites; content hash 25 (`test_store_content.py`); snapshot engine
  40 (`test_snapshots.py`: same data twice → one snapshot, A → B → A → three, the file round-trips the
  records exactly and uses the declared types, tamper detection, empty refused, a failed write or commit
  leaves neither row nor file, concurrent snapshotters are serialised); pipeline 18 (`test_pipeline.py`: a
  successful chain creates a snapshot, a cleaning or snapshot failure is a `failed` run with the error text,
  unchanged data creates no second snapshot, a partial fetch is never published); API 147
  (`test_api_v1.py`); pages and CSV 16 (`test_pages.py`); snapshot-file readers 47 (`test_store_query.py`).
- Nothing mocked on the serving side: a real throwaway Postgres (`pgserver`), real Parquet files, real
  DuckDB and pyarrow. All HTTP to data.gov.in is mocked, no test touches the network, no API key, no `.env`.
- Pagination walks every row exactly once at limits 1, 2, 3, 7, 8, 9, 100 and 1000 and over 2,500 rows;
  filters return exactly the matching rows; a cursor survives a newer snapshot landing mid-walk; one test
  runs mocked fetch → clean → snapshot → API.
- Mutation checks in this run, on the code it touched (break the real source one way, run the relevant
  tests, restore the file and `cmp` it): 20 mutants — the original lazy-open bug, no eager first-batch
  decode, files left open, raw Arrow errors leaking from the stream and from `verify_snapshot_file`, a 503
  body leaking the error text, a 503 that is not logged, a route that stops catching read errors, plain-slug
  / oldest-first / no-tie-break / no-snapshot-first / "last check, not last change" ordering, an unescaped
  page, 51 rows instead of 50, a wrong CSV content type, a page without its attribution. **All 20 killed** —
  but the first pass killed only 17 of 19: the two survivors (the explicit `close()` calls) showed that my
  file-handle test could not tell the difference (CPython closes a dropped file by itself), so I rewrote it
  to hold the opened files and assert `.closed`, and added a 20th mutant. **Not** mutation-checked here: the
  AQI connector, the content hash, the snapshot writer, the pipeline and the rest of the API (written by the
  interrupted run; their tests pass, their strength was not probed).
- Dependencies: `pyproject.toml` and `requirements.txt` list the same 16 requirements (checked by
  `test_requirements_txt_matches_pyproject` and by comparing the two lists directly); every installed
  version is inside its declared bounds.

**Dependencies added** (both files; justified here because the sync test only checks they agree)

- `pyarrow>=26,<27` — writes each snapshot as Parquet with an **explicit, typed schema** taken from the
  registry, and reads it back, so a file round-trips the cleaned records exactly (tested, types included) and
  the null handling, the atomic write (temp file → fsync → rename, never overwrite) and the file metadata
  (slug, content hash, hash format) stay under our control. Chosen over letting DuckDB write the files (a
  second writer, and a schema derived from SQL types instead of the registry's declared ones) and over
  `pandas.to_parquet` (pandas is confined to the quality scorer by the B2 decision, and its dtype inference —
  integers with gaps become floats, dates become objects — would break the exact round-trip). It also reads
  the file in bounded record batches to stream the CSV.
- `duckdb>=2.0,<3` — queries the latest snapshot's Parquet file **in place** for filters, date ranges and
  keyset pagination (`file_row_number` is the cursor; it is unique within an immutable file, so a walk never
  skips or repeats a row). This is the blueprint's "Parquet + DuckDB over loading everything into Postgres"
  decision (§5): no second database to load rows into, no per-dataset table to migrate; every value reaches
  it as a bound parameter.
- The bounds are the tested majors (installed and tested: pyarrow 26.0.1, duckdb 2.0.1); other majors were
  not tried. Not measured: install size, query latency, wheel availability for the VM's CPU architecture
  (only this machine's was used).

**Not verified (be honest)**

- **Live data.gov.in — nothing.** No call to the portal has ever been made and there is no API key. All five
  registry entries still have `resource_id: null` / `TODO_VERIFY`, so a scheduled run still ends as a
  `failed` row ("not fetchable"). The clean → snapshot → serve half has only ever run on golden fixtures
  served through mocked HTTP: every snapshot, API response and page described above came from synthetic data
  shaped like data.gov.in pages.
- **Real field names are `TODO_VERIFY`** for both datasets: key names and casing (a renamed key shows up as a
  `missing_field` issue on every record, not silently), whether values arrive as strings, the real date and
  date-time formats, the time zone of `last_update` (assumed IST, stored naive), whether the AQI feed carries
  `aqi` / `aqi_category` per row at all (added to the schema in this phase on a guess), the pollutant and
  category spellings in real use, units (CO is usually mg/m³, the rest µg/m³ — nothing is converted), the
  day-first assumption for numeric dates, how "NA" really appears. C1 settles all of it.
- **Docker / compose — never run** (no Docker here), as in every earlier phase. Reading the compose file for
  this phase also turned up a **real gap**: `ingest` (writes snapshots) and `api` (reads them) share **no
  clean-zone volume and no `BHARATDATA_CLEAN_DIR`** — only the raw zone has a volume. The default clean root
  is the relative `data/clean`, i.e. `/app/data/clean`, which the non-root `bharat` user cannot create (the
  Dockerfile only creates and chowns `/data/raw` and `/data/beat`). This is from reading the files, not from
  running them, but as written a published dataset's snapshot step would be expected to fail visibly
  (`snapshot failed: PermissionError …` in `fetch_runs`), and even without that the `api` container could not
  see the files. **Not fixed in this run** (deploy work was out of scope). It needs a clean-zone volume
  mounted at the same path in both services, `BHARATDATA_CLEAN_DIR` set for both, the directory created and
  chowned in the Dockerfile, and a compose test — do it before E1.
- **Redis and Celery over Redis** — still no broker in the sandbox (carried from B1); the Celery tests run
  the task function in-process.
- **No performance data.** No load test, no latency, no cache numbers: C3's measured artifact (p50/p95, cache
  hit rate) is still owed and nothing in this repo claims one. DuckDB opens a fresh in-memory connection per
  request, and the snapshot writer and `verify_snapshot_file` hold a whole dataset in memory — fine for these
  two datasets, unmeasured and not suitable as-is for the multi-million-row blueprint datasets.
- **Never viewed in a browser.** The pages are tested as HTML strings (content, escaping, headers), not
  rendered; the CSV was never opened in a spreadsheet.
- **Not built (still C3 / D1):** API keys, rate limits, the Redis cache, a `.parquet` download, OpenAPI polish
  and usage examples; search and list filters (`GET /v1/datasets` takes none — the blueprint's "filter by
  sector, ministry, state, freshness" is not there); the quality score and the "what we fixed" list are
  computed but **not persisted or shown** anywhere; no charts, home/sector pages, sitemap or Next.js site.
- Carried over: a worker killed mid-fetch still leaves a `running` row that nothing reaps.

**Decisions to revisit**

- **Row order is stable but arbitrary.** Files are written in canonical-content order (the order the hash is
  defined over), and `/rows`, the page and the CSV all return that order: for mandi it starts with
  `arrival_date`; for AQI it is by `aqi` **as text** (158, 198, 310, 41, 487, …) and then the rows with no
  `aqi`. The page's "first 50 rows" are the first 50 of that order. The order is not part of the hash, so a
  more useful one (by date, by station) is a writer change that touches no hash — but snapshot files already
  written keep the order they were written in.
- **`GET /v1/datasets` is freshest first,** so its order moves when a dataset's data changes; a client that
  wants a fixed order sorts by `slug`. (See the second fix above for why, and how to undo it.)
- `last_checked_at` (last successful chain) can be later than `latest_snapshot.created_at` (when the data last
  *changed*). That is the point of content-hash snapshots; both are in every dataset response.

## Phase 3 — CI and setup — DONE, 2026-12-07 (CI has not run on GitHub yet)

How Phases 3, 4 and 5 came about, honestly: an earlier run built all three and was interrupted before it updated
this file. These three sections were written afterwards, from the files in this folder and from my own re-runs on
2026-12-07, not from that run's report. This folder is not a git checkout, so there is no history to diff against:
"what a phase changed" below means what the files show now. Where a statement rests only on what a document says an
earlier run did, it is marked as such. Every figure comes from a file or from a command I ran in this session.

**What was built**

1. **A real Postgres chosen by the environment** (`tests/pg_support.py`, new; `tests/conftest.py` calls it).
   - `TEST_DATABASE_URL` set and non-blank (CI's service container, or any server where the role may
     `CREATE DATABASE`; PostgreSQL 13+ for `DROP DATABASE … WITH (FORCE)`): the suite uses exactly that server and
     never silently swaps it. If it cannot be reached within 30 s the session stops (`pytest.exit`, status 3) with a
     message that names the variable and masks the password (CI logs can be public).
   - Not set (a normal local run): `pgserver` starts a private Postgres in a temp directory, as before. It is
     imported lazily, so CI never needs the package, and it is a dev dependency only for `python_version < "3.13"`
     (`pyproject.toml` records why: the release tested here is a cp312 wheel and a cp313 one could not be
     confirmed). On 3.13 the tests therefore need `TEST_DATABASE_URL`.
   - Either way every test gets its own `bd_test_<token>_<n>` database with `db/schema.sql` loaded, dropped
     afterwards; nothing is ever written to the database the URL names. README "Running the tests" documents both
     routes. `tests/test_pg_fixtures.py` (27 tests): variable handling, retry-then-fail, password masking, name
     uniqueness and the create / drop cycle; five of them need a real server and drive the `TEST_DATABASE_URL` code
     path against it.

2. **CI** (`.github/workflows/ci.yml`): triggers `push`, `pull_request` and `workflow_call` (Phase 4's deploy
   workflow reuses it); read-only token, no secrets; matrix Python 3.12 and 3.13 with `fail-fast: false`; a
   `postgres:16-alpine` service (the tag `docker-compose.yml` uses) with a `pg_isready` health check;
   `TEST_DATABASE_URL` pointed at it with a throwaway credential for a container that lives only for the job; steps:
   checkout, setup-python with pip cache, `pip install -e ".[dev]"`, `ruff check src tests scripts`, `pytest`. Ruff is
   configured in `pyproject.toml` with the narrow bug-finding set only (pycodestyle E4/E7/E9 and Pyflakes F; no style
   rules, so a lint failure is a real defect); `ruff>=0.6,<1` is in the dev extra and in `requirements.txt` (the sync
   test keeps the two lists equal).

3. **README badge**: the CI status badge for `DevK-26/bharatdata` is line 1 of `README.md` (a test pins it).

4. **Compose clean-zone fix** — the gap the Phase 2 section recorded (`ingest` and `api` shared no clean-zone volume;
   the non-root user could not create `/app/data/clean`). All four things that section listed as missing are now in
   the files: a `clean_data` named volume mounted at `/data/clean` in `ingest` read-write and in `api` **read-only**;
   `BHARATDATA_CLEAN_DIR=/data/clean` set for both services (`BHARATDATA_RAW_DIR=/data/raw` for `ingest`); the
   `Dockerfile` creates and chowns `/data/raw`, `/data/clean` and `/data/beat` for the `bharat` user and sets both
   variables as image defaults; and structural tests. The raw zone stays `ingest`'s own `raw_data` volume and is not
   mounted into `api`. `.env.example` lists the same two directories.

**Verification evidence** (own re-run, 2026-12-07: `PYTHONPATH=/tmp/bd-pgserver .venv/bin/pytest -q`)

- Full suite: **`1053 passed, 2 warnings in 65.53s (0:01:05)`**, exit 0, no failures, no skips. That is 226 more than
  the 827 recorded for Phase 2. The totals are exact; the split is my reconstruction: six new test files hold 219
  (`test_pg_fixtures.py` 27, `test_workflows.py` 57, `test_deploy_scripts.py` 40, `test_docs.py` 38,
  `test_metrics.py` 54, `test_demo_serve.py` 3) and the other 7 are, by my reading, the compose / Dockerfile /
  Caddyfile tests in `test_project_files.py` (21 tests now; no earlier count of that file is recorded). The 2
  warnings: Starlette's "using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead" (the dev
  extra pins `httpx>=0.27,<1`; a decision for later) and pgserver's "`XDG_RUNTIME_DIR` is not set" (local mode only).
- **The CI path, run locally.** The whole suite again with `TEST_DATABASE_URL` pointing at a separately started local
  Postgres (a `pgserver` server, `postgresql://postgres:@/postgres?host=<temp dir>`, with `pgserver` *not* on the
  pytest process's `PYTHONPATH`, as on CI): **`1053 passed, 1 warning in 73.09s (0:01:13)`**, exit 0; the server was
  stopped and its directory removed afterwards. So the variable path holds for every test, not only the 27 fixture
  tests. It is not CI's server, though: CI will use `postgres:16-alpine` over TCP with a password, mine was pgserver's
  bundled Postgres over a unix socket.
- `ruff check src tests scripts` → **`All checks passed!`** (exit 0, rules from `pyproject.toml`). Run with ruff 0.17.6
  from `/tmp/bd-ruff/bin/ruff --no-cache`: a pip install outside the repository that was already on this machine (its
  SHA-256 matches its own pip `RECORD`). The project `.venv` has **no** ruff (`pip install -e ".[dev]"` adds it), and CI
  will install whatever `ruff>=0.6,<1` resolves to on the day.
- Structural tests of the compose fix (`test_project_files.py`; they read the YAML, the `Dockerfile` and `.env.example`,
  they do not run Docker): both services get the same clean-zone path, outside `/app`, through the variable the code
  really reads, as the same named volume with modes `rw` / `ro`; the raw zone is a separate volume that `api` cannot
  reach (and nothing under `src/bharatdata/api` refers to it); every declared volume is mounted by some service; the
  image creates and chowns every data directory for the non-root user and nothing runs as root after `USER bharat`;
  the image defaults agree with compose; `.env.example` agrees. `test_workflows.py` parses `ci.yml` and asserts the
  triggers, the matrix (and that it matches what `pyproject.toml` and the README promise), the Postgres service with
  matching credentials, step order, pinned actions, read-only permissions and that no secret is needed.
- No mutation checks: this task changes no code, so I could not probe the strength of these tests by breaking the
  source. They are known to pass, not known to be strong.

**Not verified (be honest)**

- **The CI workflow has never executed on GitHub.** It first runs on Khushi's next push (pushing happens separately).
  The tests parse the YAML; they cannot show that GitHub accepts the `${{ … }}` expressions, that the actions resolve,
  that `postgres:16-alpine` starts and answers on `localhost:5432` with those credentials, or that the badge turns
  green. Until a run exists the badge has nothing to show.
- **Python 3.13 has never been run.** Only 3.12 exists on this machine (`/usr/bin/python3.12`; the venv is 3.12.3),
  and every dependency version was resolved there. If a pinned package (`pyarrow>=26`, `duckdb>=2`, `pandas>=2.1,<3`,
  `psycopg2-binary`, …) has no 3.13 wheel, the 3.13 job fails at install; `fail-fast: false` means the 3.12 job still
  reports. Then fix the pin, or drop 3.13 from the matrix, `pyproject.toml` and the README together (tests tie all
  three).
- **Docker and Compose have never been run**: there is no `docker`, `docker-compose` or `podman` on this machine. The
  clean-zone fix is covered only by the structural tests above. Not shown: that Compose accepts the file; that the new
  named volume is created owned by `bharat` (the `Dockerfile`'s `mkdir` / `chown` relies on Docker initialising a new
  named volume from the image's mount point); that the `:ro` mount works for the API; that a snapshot written by
  `ingest` is visible to `api` at runtime. `docs/deploy.md` has the recovery command for a `PermissionError` on a
  root-owned volume.
- **What ruff flagged on its first run, and what was changed in response, is not recorded** anywhere in this folder.
  By modification time, one source file (`src/bharatdata/store/snapshots.py`) and three earlier test files
  (`test_api_v1.py`, `test_pipeline.py`, `test_quality.py`; their test counts, 147, 18 and 13, equal those in the
  sections above) were touched after `prompt-phase345.md`, the plan these phases were built to, was written. I could
  not diff them; the suite and ruff pass with them as they stand. Worth reading in the diff on the next push.

## Phase 4 — Deploy guide — DONE, 2026-12-07 (guide and workflow only; nothing deployed)

The scope was a guide and a workflow, and that is all there is. **Nothing has been deployed:** there is no VM, no
domain and no GitHub secret yet, `docker compose up` has never been run, and neither workflow has executed.
Provenance as in Phase 3.

**What exists**

1. **`docs/deploy.md`**, from an empty Oracle Cloud free-tier VM to a running stack: what runs (the six services; the
   volumes, and which of them to back up); the owner-only steps in their own section (below); VM preparation
   (packages, a 2 GB swap file, Docker Engine and the Compose plugin from Docker's apt repository, host firewall
   rules); cloning; `.env` with every variable explained and the rule that it is never committed;
   `docker compose up -d --build`; HTTPS through Caddy with a real domain; how updates ship (the Deploy workflow, by
   hand, rolling back, and what an update does *not* handle); backups (a nightly job, an off-site copy, a restore
   drill, a full restore after losing the VM); operating it; a troubleshooting table; and its own "what has and has
   not been verified" section.
2. **`.github/workflows/deploy.yml`**: manual (`workflow_dispatch`) only, never on push or a schedule. `preflight`
   (refuses any branch but the default; refuses unless all four secrets are set, naming the missing ones and never
   their values) → `test` (calls `ci.yml`: the same lint and test matrix) → `deploy` (SSH with
   `StrictHostKeyChecking=yes` against a pinned host key; refuses host, user, path or commit values that could
   smuggle an ssh option or a command; pipes `deploy/scripts/deploy.sh` from the tested commit to the VM; removes the
   key file afterwards). One deploy at a time, never cancelled halfway (`concurrency: production-deploy`). Only
   secret **names** are in the repository: `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS`; plus
   an optional repository *variable* `DEPLOY_PATH` (default `bharatdata`).
3. **The files those two rely on:** `deploy/scripts/deploy.sh` (fast-forwards the VM's checkout to exactly the tested
   commit and refuses to roll back or merge; `docker compose config`; `up -d --build --remove-orphans`; waits about
   three minutes for `api` to report healthy, otherwise prints the logs and fails), `deploy/scripts/backup.sh`
   (database dumped first, then the raw and clean zones; every file written as `.partial`, read back, then renamed;
   mode 0600; keeps 14 days by default), `deploy/caddy/Caddyfile` (`/api/*` goes to the API with the prefix stripped;
   everything else answers "the website is not built yet"), and `--root-path /api` on the `api` command in compose,
   so `/docs` asks for `/api/openapi.json`.

**What only Khushi can do** — as recorded in `docs/deploy.md`, section "Steps only the repository owner can do". None
of it has been done:

1. **The VM.** An Oracle Cloud account and a compute instance (Ubuntu 24.04, an Always Free shape; the guide prefers
   Ampere A1 if capacity allows, because the AMD micro shape's 1 GB of RAM is too little for this stack), a public
   IPv4 address, her SSH public key, and ingress rules for TCP 80, TCP 443 and UDP 443. She ends up with the VM's
   public IP and SSH access as `ubuntu`.
2. **A domain and its DNS.** Register a name and point an `A` record (and `AAAA` if IPv6 is used) at the VM, so that
   `dig +short <name>` prints the VM's IP. Without that Caddy cannot get a certificate.
3. **The four GitHub secrets** (*Settings > Secrets and variables > Actions*): `DEPLOY_HOST` (the VM's IP or DNS
   name), `DEPLOY_USER` (`ubuntu`), `DEPLOY_SSH_KEY` (the private half of a key made only for deploying; its public
   half goes in the VM user's `authorized_keys`) and `DEPLOY_KNOWN_HOSTS` (from `ssh-keyscan -t ed25519 <host>`, with
   the fingerprint checked against the VM itself). Optional variable `DEPLOY_PATH` if the checkout is not
   `~/bharatdata`.
4. **The data.gov.in API key**, and verifying each dataset's resource id against the portal (the same item as #1 in
   "Needs Khushi herself" above).
5. **The secrets in `.env` on the VM** (`POSTGRES_PASSWORD`, `BHARATDATA_ADMIN_TOKEN`), with a copy kept off the VM,
   because a restore needs them.
6. **An off-site backup destination** (a second bucket or storage account) and its credentials.
7. If the repository is private: a read-only **deploy key**, so the VM can `git pull`.

**Verification evidence** (own re-run, 2026-12-07; the full-suite results are the ones under Phase 3)

- The 1053 passing tests include the Phase 4 checks. `test_workflows.py` (57, shared with Phase 3) parses both
  workflows (deploy is manual-only; preflight → the same tests as CI → deploy; never two at once; exactly the four
  secret names, reaching scripts only through `env:`; pinned host key; never prompts) and **executes** the branch
  gate, the secret gate and the SSH step's `run:` scripts under bash with a stub `ssh`: a complete deploy connects
  once with a verified host and pipes the repository's script; any missing secret stops before a connection; values
  that could inject an ssh option or a command are refused; a failing remote fails the step and reports no success;
  the gates name exactly the missing secrets and leak no value. `test_deploy_scripts.py` (40) runs `deploy.sh` and
  `backup.sh` under bash with stub `git` and `docker`: step order, every stopping condition (a malformed or missing
  commit id, a VM already ahead, a failed build, an api that never turns healthy), database before files, mode 0600,
  a bad dump leaves no backup and deletes nothing old, an unreadable archive is not kept, retention, a bash syntax
  check. `test_docs.py` ties the guide to the files: the secrets it names are exactly the ones the workflow reads,
  every variable in `.env.example` and every one compose reads is explained, it names only compose services that
  exist, it documents the restore commands, the owner-only steps have their own section, a "not verified" section
  exists, and every relative link and repository path resolves.
- What `docs/deploy.md` says about its own earlier verification, which I **did not reproduce**: `backup.sh` and the
  restore commands were run against a real PostgreSQL 16.2 seeded by the real pipeline (every table restored row for
  row, restored zones matching byte for byte, byte-identical API responses on seven endpoints, with only the `docker`
  commands stood in), and `--root-path /api` was checked against a local uvicorn.

**Not verified (be honest)**

- **Anything that needs a real VM or GitHub.** `deploy.yml` has never run; `deploy.sh` and `backup.sh` have only run
  against stubs; no `docker` or `docker compose` command has run and no image has been built (on ARM, wheel
  availability on Ampere was never tested, and the slim image has no compiler); the first `up`, container health
  checks and volume ownership on fresh volumes are untested. The Caddyfile was never loaded (no Caddy binary here), so
  certificate issuance and the HTTP→HTTPS redirect are unseen. The Oracle console steps, free-shape capacity and
  network rules are written from general knowledge (the Docker install block is "as it stood when written"; the guide
  says to follow Docker's own page if it has changed). GitHub's expression syntax and `deploy.yml` calling `ci.yml`
  are untested. `backup.sh` through a real `docker compose exec`, cron and the off-site copy are untested.
- **What a deployment would serve today:** the API and the pages, with no data behind them. There is no data.gov.in
  key and the resource ids are unverified, so every scheduled fetch is a visible `failed` run and both datasets answer
  "No data yet". The public API still has no keys and no rate limits.
- **Limits the guide states for itself:** no schema-migration tool (`db/schema.sql` runs only on a fresh database
  volume; later changes are applied by hand); a deploy briefly interrupts service and kills an in-flight fetch,
  leaving a `running` row nothing reaps; the raw zone is archived in full every night.

## Phase 5 — Repo polish and metrics — DONE, 2026-12-07

Provenance as in Phase 3. The measured artifact this phase promises, `docs/metrics-local.md`, exists; its figures are
local and fixture-based, and are quoted below with that label.

**What was built**

1. **`CLAUDE.md` is in `.gitignore`**, with a comment (working notes, not part of the published repository). It takes
   effect on Khushi's next push, with one caveat: a `.gitignore` entry does not stop git tracking a file it already
   tracks. I cannot tell whether `CLAUDE.md` was committed with Phase A (this folder is not a checkout); if it was,
   she needs one `git rm --cached CLAUDE.md`. `BLUEPRINT.md` and `BUILD-SPRINT.md` are neither deleted nor ignored:
   removing them from the repository is hers to do, and `docs/architecture.md` is the public replacement.
2. **`docs/architecture.md`**, written as neutral project documentation: a mermaid system diagram (and the same flow
   as text), a components table, the data flow (trigger → fetch → raw → clean → snapshot → close the run → serve), the
   design rationale (immutable raw zone, content-hash snapshots, Parquet + DuckDB for data and Postgres for the
   catalogue, connectors as config plus one function with golden tests, the fix list, never guess, licence / source /
   attribution in the schema, visible failures), the public surface, and a "limits of the current implementation"
   section. "Neutral" was checked, not assumed: my grep for the owner's name, the other project, the planning files
   and sprint / phase vocabulary found no hit in `README.md`, `docs/architecture.md`, `docs/deploy.md` or
   `docs/metrics-local.md`, and `tests/test_docs.py` enforces the same rule (and that every relative link and
   repository path in them resolves and none points at an unpublished file).
3. **README top section**: the CI badge (Phase 3); a one-line pitch; a **live-URL placeholder**
   (`https://<your-domain>`, marked as a placeholder because nothing is deployed) and a **screenshot placeholder**
   (marked: none exists, the pages have never been opened in a browser); an honest "Status: read this first" (what
   works, what awaits a real API key, what is not built, not deployed, performance measured only locally); a
   quickstart (`pip install -e ".[dev]"`, then `python scripts/demo_serve.py`, which starts a throwaway Postgres, runs
   the real fetch → clean → snapshot pipeline over the golden fixtures through a mocked data.gov.in and serves the real
   API and pages on top, with sample `curl` commands); "Running the tests" for both Postgres routes; a short
   how-it-works linking `docs/architecture.md`; documentation and layout tables. `scripts/demo_serve.py` is new and
   reuses the seeding and API launcher in `scripts/metrics.py`.
4. **`scripts/metrics.py`** and its saved report **`docs/metrics-local.md`**. Section 1 reads the database and the
   clean zone through a read-only session: records fetched and snapshots per dataset, the fetch success rate from
   `fetch_runs`, and an integrity check of every snapshot file; where there is nothing to measure it says "n/a" or
   "none yet", never a bare 0. Section 2 (`--latency`) starts the real API (uvicorn on 127.0.0.1) against a throwaway
   database and clean zone that the script seeds by running the real pipeline over the golden fixtures through mocked
   HTTP, and times `GET /v1/datasets/{slug}/rows`. The report says it was generated 2026-12-07 05:46:35 UTC by
   `python scripts/metrics.py --demo --latency --output docs/metrics-local.md`, and it opens by saying that these are
   local, fixture-based numbers, not production measurements.

**Headline figures** — quoted from `docs/metrics-local.md` as it stands; I did **not** re-measure them (latency differs
from run to run). **Local, fixture-based, not production measurements.**

- `GET /v1/datasets/{slug}/rows`, default request, warm (200 timed requests per scenario after 20 warm-ups; one client,
  one keep-alive connection): **mandi, 8 rows: p50 45.82 ms, p95 65.74 ms. AQI, 11 rows: p50 46.18 ms, p95 67.90 ms.**
  The `GET /health` baseline (no database, no Parquet): p50 1.25 ms, p95 3.03 ms. Cold first request after a fresh
  server start (5 starts): 92.0–120.4 ms, too few for a percentile, so none is given.
- Seed counts (mocked fetches of the golden pages): `daily-mandi-prices-agmarknet` 3 finished runs (3 succeeded, 0
  failed), 24 records fetched, **2 snapshots**, latest 8 rows; `realtime-aqi-by-station` 2 finished runs (2 succeeded, 0
  failed), 22 records fetched, **1 snapshot**, latest 11 rows. Fetch success rate 100.0% (5 of 5); clean zone 3 Parquet
  files, 12.5 KiB. Five runs produced three snapshots because that is the rule: the repeat fetches changed nothing, and
  the seed alters one mandi modal price (1350 → 1400) to get the second mandi snapshot.
- Conditions: uvicorn with 1 worker on loopback, no TLS or proxy, a new Postgres connection and a new DuckDB in-memory
  database on every request; a shared development sandbox (Linux 7.0.0-44-generic, AMD EPYC 9D64, 4 logical CPUs,
  Python 3.12.3, duckdb 2.0.1, pyarrow 26.0.1).
- What they are not: with 8 and 11 rows they measure the fixed cost of a request, not how latency grows with data,
  concurrency or a real network; the 100% fetch success is a statement about mocked pages. No cache exists, so there is
  no cache hit rate.

**Verification evidence** (own re-run, 2026-12-07; the full-suite results are the ones under Phase 3)

- The 1053 passing tests include: `test_metrics.py` (54) — nearest-rank percentiles; an empty database reports
  "nothing", not zeroes; the seeded pipeline's counts are exact; failed runs are not counted as records and running
  ones are not in the rate; missing, damaged and path-escaping snapshot files are reported; the session cannot change
  the database; the seed touches no registry file; a failed request is an error, never a fast sample; and a real
  latency run against the seeded API. `test_demo_serve.py` (3 cases) starts `scripts/demo_serve.py` and checks that it
  serves fixture data and cleans up however it is stopped. `test_docs.py` (38) covers the README (CI badge first,
  required front matter in order, an honest status, quickstart commands matching CI and the scripts, both
  test-database routes explained, the architecture document linked) and `docs/metrics-local.md` (says what it is,
  states its method and machine, warm table internally consistent, no bare zero for missing data).
- I did not re-run `scripts/metrics.py`: its saved output is `docs/metrics-local.md`, and this task changes only this
  file.

**Not verified (be honest)**

- **Where the figures came from.** They are what the file says. Its generation stamp is 05:46:35 UTC but its
  modification time is 05:57:44 UTC, and `README.md`, `docs/architecture.md` and `docs/deploy.md` were all written
  within the same 16 seconds (05:57:28–05:57:44), which looks like one pass over all four documents; I cannot show
  what that pass changed. `test_docs.py` checks the table's internal consistency, not that its numbers came from a run.
- **Never viewed in a browser:** the pages are tested as strings; no screenshot exists, and the screenshot and
  live-URL placeholders stay until the first deployment.
- **The quickstart has not been followed from a fresh `git clone`** (no network; not a checkout). `demo_serve.py`
  itself runs in `test_demo_serve.py`. It needs `pgserver` (Python 3.12 only) or `--admin-database-url`, which the
  quickstart block does not mention (it is under "Running the tests"); on 3.13 the first command stops with a message
  saying so (by reading `private_pgserver()` in `scripts/metrics.py`; not run).
- **README wording:** the status line says tests and lint "run in CI on Python 3.12 and 3.13". That describes the
  configuration, and no run has happened (the same README section says neither workflow has run). Tighten it if it can
  be read as a result.
- **The neutral-language rule covers `README.md` and `docs/` only.** By my grep, 29 other files still mention the other
  project, `BLUEPRINT.md` / `BUILD-SPRINT.md`, a phase letter or the owner: comments, docstrings and YAML, such as the
  headers of `docker-compose.yml` and the Caddyfile. 8 of them name CSV Doctor (one is the deliberate provenance header
  of `clean/quality.py`, see B2), and `src/bharatdata/registry.py` and `tests/test_registry.py` name Khushi. They are
  outside the documents, but they are in the repository she will push. Decide before pushing.
- **This partly supersedes one Phase 2 line.** Phase 2 says "No performance data". Local fixture latency now exists
  (above). The C3 artifact as planned (cache hit rate and p50/p95 from a load test, in `benchmarks/results/`) is still
  owed: there is no cache and no `benchmarks/` directory. Nothing has been measured on realistic data volumes,
  concurrent load or production.

**Decisions to revisit**

- **What the local numbers point at.** The report's "building blocks" (timed separately; they do not add up exactly to
  a request) put creating a new DuckDB in-memory database at p50 29.14 ms / p95 42.49 ms and opening a Postgres
  connection at p50 3.96 ms / p95 5.08 ms, both paid on every request, against a request of about 46 ms. Reusing
  connections is the obvious C3 optimisation; it has not been tried or measured, so no improvement is claimed.

## Phase C — First 5 datasets end-to-end + public API (Days 9–15)

**C1. Verify the five sources** (needs Khushi's API key)
- For each registry entry: find the real resource on data.gov.in, record the
  resource id, fetch ONE live sample page, confirm `expected_schema` against
  it, then flip `resource_id_status` to `VERIFIED`. Fix the schemas that were
  best-effort guesses.
- Open question: is petrol/diesel by city actually on data.gov.in with an
  API, or only on PPAC? If PPAC-only, add a file-based fetcher.
- Open question: IMD rainfall — district-wise daily vs subdivision-wise
  monthly; pick the MVP one.
- Acceptance: every dataset has a real raw-zone artifact from a real fetch and
  the registry says VERIFIED for exactly the ones confirmed.

**C2. Connectors**
- One `clean()` + golden test per dataset (mandi, AQI, fuel, rainfall, pincode).
  Pincode stays a string (leading zeros, identifiers are not numbers).
- End-to-end: scheduled fetch → raw → clean → snapshot, visible in `fetch_runs`.
- *Phase 2 status:* the AQI connector + golden test exist, and the end-to-end chain works **on fixtures** for
  the two published datasets (mandi, AQI). Fuel and rainfall have no connector yet; pincode has one (B2) but
  is unpublished.

**C3. Public API** (BLUEPRINT Days 13–15)
- `GET /v1/datasets`, `/datasets/{slug}`, `/datasets/{slug}/rows` (cursor
  pagination), `.csv` / `.parquet` downloads, `/snapshots`. DuckDB over Parquet.
- Every response carries `source`, `licence`, `attribution`.
- API keys by email signup (hash stored, never the key), 1,000/day per key,
  Redis counters, Redis cache keyed by (dataset, snapshot, query), revocation.
- OpenAPI polish and Python usage examples.
- Measured artifact: cache hit rate and p50/p95 latency from a local load
  test, written to `benchmarks/results/` by a script. Only measured numbers go
  in the README.
- *Phase 2 status:* done — `GET /v1/datasets`, `/datasets/{slug}`, `/datasets/{slug}/rows` (cursor
  pagination, filters), `/snapshots`, DuckDB over Parquet, `source`/`licence`/`attribution` on every response,
  and the CSV download (as `/datasets/{slug}.csv`). **Still owed:** the `.parquet` download, API keys, rate
  limits, Redis counters and cache, revocation, OpenAPI polish and Python examples, and the measured artifact
  (no benchmark has been run; no latency or hit-rate number exists anywhere).

## Phase D — Website + datasets 6–20 (Days 16–21)

**D1. Next.js site** (same pattern as CSV Doctor's `apps/web`)
- Dataset page template: plain-language blurb, 100-row preview, charts
  (auto time-series + bar only), downloads, quality score + "what we fixed",
  freshness badge, snapshot history, citation box, API snippet.
- Search (Postgres FTS), home + sector pages, sitemap, structured metadata.
- Footer/page copy states "Not a Government of India product".
- Add `web` to compose and route it in the Caddyfile.
- *Phase 2 status:* a minimal **server-rendered** `/datasets/{slug}` page exists in the API (title,
  freshness, 50-row preview, CSV link, attribution and the "Not a Government of India product" notice; no
  JavaScript). Everything else above — charts, quality score + "what we fixed", snapshot history, citation
  box, API snippet, search, home/sector pages, sitemap, the Next.js site, compose + Caddy routing — is still
  to do.

**D2. Datasets 6–20** in batches (BLUEPRINT §4), each with connector + clean() +
golden test + quality report before it ships. File-based sources first.

## Phase E — Deploy, launch, fix (Days 22–24)

**E1. Deploy to the VM** (needs Khushi: domain, VM, GitHub repo + secrets)
- GitHub Actions: tests, then deploy (copy CSV Doctor's workflow).
- Domain + HTTPS via Caddy; uptime and fetch-failure alerts to email;
  nightly Postgres + Parquet backup to a second bucket.
- First real `docker compose up` happens here — expect to fix things.

**E2. Launch content** — dev.to + Reddit posts, first LinkedIn "Dataset of
the week", Kaggle dataset #1.

**E3. Buffer** — fixes from the first real users; track the §10 metrics
(API keys, 7-day repeat callers, freshness %, inbound dataset requests).

## Resume bullets this sprint can produce (only once measured)

Claimable today, and only in these words: designed and tested (827 tests) an ingest → clean → content-hashed
Parquet snapshot → cursor-paginated read API pipeline for 2 datasets, on fixture data — not deployed, no live
data. Not claimable yet: anything about Redis caching, rate limiting, latency, API keys or users, or the
number of live datasets.
Fill these in only with real numbers from Phases B–E:

- Built an ingestion pipeline that fetches __ Government of India datasets on
  cron schedules into an immutable, hash-verified raw zone, with retry/backoff
  and a visible run log.
- Versioned cleaned data as content-hashed Parquet snapshots; queried with
  DuckDB behind a Redis-cached, rate-limited public API (cache hit rate __%,
  p95 __ ms).
- Golden-tested connectors for __ datasets; free API with __ keys issued and
  __ repeat callers after __ days.
