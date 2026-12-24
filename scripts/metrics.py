"""Metrics for BharatData: what the database and clean zone actually hold, plus a local latency run.

    python scripts/metrics.py                         # report on the configured database ($DATABASE_URL)
    python scripts/metrics.py --demo --latency --output docs/metrics-local.md

Section 1, data (always): read from a Postgres database and its clean zone, never from memory or constants:
records fetched per dataset, fetch success rate (from ``fetch_runs``) and snapshot count per dataset, plus a
cheap integrity check of every snapshot file. The session is READ ONLY: this script cannot change the database
it reports on. Where there is nothing to measure it says so ("n/a", "none yet"); it never prints a zero as if
it were a measurement.

Section 2, latency (``--latency``): starts the real API (uvicorn, on 127.0.0.1) against a THROWAWAY local
database and clean zone that this script seeds itself, and times ``GET /v1/datasets/{slug}/rows``. The seed runs
the real fetch -> raw -> clean -> snapshot pipeline over the repository's golden fixtures (tests/golden/*/raw.json)
through MOCKED HTTP, so it needs the dev dependencies (``responses``) and touches no network.

``--demo`` makes section 1 read that same throwaway database instead of ``$DATABASE_URL``, so the whole report is
reproducible on a bare checkout. Anything measured on seeded fixtures is labelled as such at the top of the report:
those figures are NOT production measurements and say nothing about real traffic, real data or the deployed stack.

The throwaway database is created on ``--admin-database-url`` (any Postgres you may create databases on) or, by
default, on a private server started with ``pgserver`` (dev dependency, Python < 3.13).
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import math
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any

import psycopg2
import pyarrow.parquet as pq
from psycopg2 import sql
from psycopg2.extensions import make_dsn, parse_dsn

REPO_ROOT = Path(__file__).resolve().parent.parent
GOLDEN = REPO_ROOT / "tests" / "golden"
SCHEMA_SQL = REPO_ROOT / "db" / "schema.sql"
REGISTRY_DIR = REPO_ROOT / "registry"
MANDI = "daily-mandi-prices-agmarknet"
AQI = "realtime-aqi-by-station"

# The id the tests and demo script use for mocked fetches. Obviously fake; it never reaches registry/ (the seeded
# entries are in-memory copies) and it is only ever served by the in-process HTTP mock.
FIXTURE_RESOURCE_ID = "00000000-0000-0000-0000-000000000000"
FIXTURE_URL_RE = re.compile(rf"^https://api\.data\.gov\.in/resource/{FIXTURE_RESOURCE_ID}(\?.*)?$")

DEFAULT_REQUESTS = 200
DEFAULT_WARMUP = 20
DEFAULT_COLD_RUNS = 5


# =====================================================================================================
# Section 1: data, read from Postgres + the clean zone
# =====================================================================================================

@dataclass(frozen=True)
class SnapshotFileCheck:
    """What the clean zone holds for one dataset, checked against the ``snapshots`` rows."""

    snapshots: int
    present: int
    missing: int
    unreadable: int
    row_count_mismatches: int


@dataclass(frozen=True)
class DatasetMetrics:
    slug: str
    published: bool | None  # None: not (or no longer) in the registry
    runs_succeeded: int
    runs_failed: int
    runs_running: int
    records_fetched: int  # summed over SUCCEEDED runs only
    snapshots: int
    latest_snapshot_rows: int | None
    latest_snapshot_at: datetime | None
    files: SnapshotFileCheck


@dataclass(frozen=True)
class DataReport:
    datasets: list[DatasetMetrics]
    registry_only: list[str]  # in the registry, no ``datasets`` row (never synced)
    clean_zone_files: int
    clean_zone_bytes: int
    clean_dir_exists: bool


def read_only(conn) -> None:
    """Make the whole session read only: an INSERT/UPDATE/DELETE from here fails instead of changing anything."""
    conn.rollback()
    conn.set_session(readonly=True, autocommit=False)


def _check_files(rows: Sequence[tuple[int, int, str]], clean_dir: Path) -> SnapshotFileCheck:
    from bharatdata.store.snapshots import SnapshotError, resolve_parquet_path

    present = missing = unreadable = mismatches = 0
    for _snapshot_id, row_count, parquet_path in rows:
        try:
            path = resolve_parquet_path(clean_dir, parquet_path)
        except SnapshotError:
            unreadable += 1
            continue
        if not path.is_file():
            missing += 1
            continue
        try:
            footer_rows = pq.ParquetFile(path).metadata.num_rows
        except Exception:  # any damage to the file means "unreadable"; the cause is not this report's business
            unreadable += 1
            continue
        present += 1
        if footer_rows != row_count:
            mismatches += 1
    return SnapshotFileCheck(len(rows), present, missing, unreadable, mismatches)


def collect_data_metrics(conn, clean_dir: Path, registry: dict[str, Any] | None = None) -> DataReport:
    """Everything section 1 reports, from ``conn`` (read only) and ``clean_dir``. ``registry``: slug -> DatasetEntry."""
    read_only(conn)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT d.slug,
                   count(r.id) FILTER (WHERE r.status = 'succeeded'),
                   count(r.id) FILTER (WHERE r.status = 'failed'),
                   count(r.id) FILTER (WHERE r.status = 'running'),
                   coalesce(sum(r.records_fetched) FILTER (WHERE r.status = 'succeeded'), 0)
              FROM datasets d LEFT JOIN fetch_runs r ON r.dataset_id = d.id
             GROUP BY d.slug ORDER BY d.slug
            """
        )
        runs = {row[0]: row[1:] for row in cur.fetchall()}
        cur.execute(
            """
            SELECT d.slug, s.id, s.row_count, s.parquet_path, s.created_at
              FROM datasets d JOIN snapshots s ON s.dataset_id = d.id
             ORDER BY d.slug, s.id
            """
        )
        snapshots: dict[str, list[tuple[int, int, str, datetime]]] = {}
        for slug, snapshot_id, row_count, parquet_path, created_at in cur.fetchall():
            snapshots.setdefault(slug, []).append((snapshot_id, row_count, parquet_path, created_at))
    conn.rollback()

    datasets = []
    for slug in sorted(runs):
        succeeded, failed, running, fetched = runs[slug]
        own = snapshots.get(slug, [])
        entry = (registry or {}).get(slug)
        datasets.append(
            DatasetMetrics(
                slug=slug,
                published=None if registry is None or entry is None else bool(entry.published),
                runs_succeeded=succeeded,
                runs_failed=failed,
                runs_running=running,
                records_fetched=int(fetched),
                snapshots=len(own),
                latest_snapshot_rows=own[-1][1] if own else None,
                latest_snapshot_at=own[-1][3] if own else None,
                files=_check_files([(i, n, p) for i, n, p, _ in own], clean_dir),
            )
        )
    files = [p for p in clean_dir.rglob("*.parquet")] if clean_dir.is_dir() else []
    return DataReport(
        datasets=datasets,
        registry_only=sorted(set(registry or {}) - set(runs)),
        clean_zone_files=len(files),
        clean_zone_bytes=sum(p.stat().st_size for p in files),
        clean_dir_exists=clean_dir.is_dir(),
    )


def rate_text(succeeded: int, failed: int) -> str:
    finished = succeeded + failed
    if finished == 0:
        return "n/a (no finished fetch runs)"
    return f"{100 * succeeded / finished:.1f}% ({succeeded} of {finished})"


def render_data_section(report: DataReport, source: str) -> str:
    lines = ["## 1. Data in the database and the clean zone", "", f"Source: {source}", ""]
    if not report.datasets:
        lines += [
            "The `datasets` table is empty: nothing has been synced into this database yet, so there is nothing to "
            "report. (`python -m bharatdata.sync_registry` fills it; a fetch run does too.)",
            "",
        ]
    else:
        lines += [
            "| dataset | finished runs | fetch success rate | records fetched | snapshots | latest snapshot | snapshot files |",
            "|---|---|---|---|---|---|---|",
        ]
        for m in report.datasets:
            finished = m.runs_succeeded + m.runs_failed
            runs = f"{finished} ({m.runs_succeeded} succeeded, {m.runs_failed} failed)" if finished else "none"
            if m.runs_running:
                runs += f"; {m.runs_running} still running"
            fetched = f"{m.records_fetched:,}" if m.runs_succeeded else "n/a (no succeeded run)"
            snaps = str(m.snapshots) if m.snapshots else "none yet"
            latest = (
                f"{m.latest_snapshot_rows:,} rows, {m.latest_snapshot_at.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} UTC"
                if m.snapshots and m.latest_snapshot_at
                else "n/a"
            )
            label = m.slug + ("" if m.published in (True, None) else " (not published)")
            lines.append(
                f"| `{label}` | {runs} | {rate_text(m.runs_succeeded, m.runs_failed)} | {fetched} | {snaps} | {latest} "
                f"| {describe_files(m.files)} |"
            )
        lines += [""]
        total_ok = sum(m.runs_succeeded for m in report.datasets)
        total_bad = sum(m.runs_failed for m in report.datasets)
        lines += [
            f"All datasets together: fetch success rate {rate_text(total_ok, total_bad)}.",
            "",
            "- *finished runs* are `succeeded` + `failed` rows of `fetch_runs`; runs still `running` are not counted "
            "in the rate.",
            "- *records fetched* is the sum of `records_fetched` over succeeded runs: every fetch re-reads the whole "
            "source, so this counts records pulled, not distinct records. *latest snapshot* is the current size.",
            "- A *snapshot* exists only when the cleaned data changed, so snapshots can be fewer than runs.",
            "",
        ]
    if report.registry_only:
        lines += [
            "In the registry but with no row in `datasets` (never synced, so no run or snapshot can exist): "
            + ", ".join(f"`{slug}`" for slug in report.registry_only) + ".",
            "",
        ]
    if report.clean_dir_exists:
        lines += [
            f"Clean zone on disk: {report.clean_zone_files} Parquet file(s), {format_bytes(report.clean_zone_bytes)}.",
            "",
        ]
    else:
        lines += ["Clean zone on disk: the directory does not exist.", ""]
    return "\n".join(lines)


def describe_files(check: SnapshotFileCheck) -> str:
    if check.snapshots == 0:
        return "n/a (no snapshots)"
    parts = [f"{check.present} of {check.snapshots} present"]
    if check.missing:
        parts.append(f"{check.missing} MISSING")
    if check.unreadable:
        parts.append(f"{check.unreadable} UNREADABLE")
    if check.row_count_mismatches:
        parts.append(f"{check.row_count_mismatches} with a row count that disagrees with the database")
    if check.present and not (check.missing or check.unreadable or check.row_count_mismatches):
        parts.append("row counts match")
    return ", ".join(parts)


def format_bytes(count: int) -> str:
    if count < 1024:
        return f"{count} bytes"
    return f"{count / 1024:,.1f} KiB" if count < 1024 * 1024 else f"{count / (1024 * 1024):,.1f} MiB"


def describe_database(dsn: str) -> str:
    """Host, port and database name only: never a user, a password or a socket path."""
    try:
        parts = parse_dsn(dsn)
    except psycopg2.ProgrammingError:
        return "the configured database"
    host = parts.get("host", "")
    where = "a local socket" if host.startswith("/") or not host else f"{host}:{parts.get('port', '5432')}"
    return f"database `{parts.get('dbname', '?')}` on {where}"


# =====================================================================================================
# Seeding: the real pipeline over the golden fixtures, through mocked HTTP
# =====================================================================================================

@dataclass(frozen=True)
class SeedStep:
    slug: str
    variant: str  # what this fetch served
    records_fetched: int
    snapshot_status: str  # created / unchanged


SEED_PLAN: tuple[tuple[str, str], ...] = (
    (MANDI, "golden page"),
    (MANDI, "golden page again (nothing changed)"),
    (MANDI, "golden page with one modal price changed (1350 -> 1400)"),
    (AQI, "golden page"),
    (AQI, "golden page again (nothing changed)"),
)


def seed_demo(conn, clean_dir: Path, raw_dir: Path) -> list[SeedStep]:
    """Run the REAL fetch -> raw -> clean -> snapshot chain on the golden raw pages, HTTP mocked in-process.

    The registry entries are in-memory copies carrying the fake fixture resource id; nothing is written to registry/.
    """
    import responses  # dev dependency: the mock that guarantees no request leaves the process

    os.environ.setdefault("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    from bharatdata.ingest.worker import run_logged_fetch
    from bharatdata.registry import load_registry

    registry = load_registry(REGISTRY_DIR)
    steps = []
    for slug, variant in SEED_PLAN:
        entry = registry[slug].model_copy(update={"resource_id": FIXTURE_RESOURCE_ID, "resource_id_status": "VERIFIED"})
        page = json.loads((GOLDEN / slug / "raw.json").read_text(encoding="utf-8"))
        if "one modal price changed" in variant:
            assert page["records"][0]["modal_price"] == "1350", "the golden fixture changed; update SEED_PLAN"
            page["records"][0]["modal_price"] = "1400"
        with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
            mock.add(responses.GET, FIXTURE_URL_RE, body=json.dumps(page).encode(), status=200)
            result = run_logged_fetch(
                conn, entry, clean_dir=clean_dir, raw_dir=raw_dir, api_key="demo-key-not-real"
            )
        steps.append(SeedStep(slug, variant, result["records_fetched"], result["snapshot"]["status"]))
    return steps


@contextlib.contextmanager
def private_pgserver() -> Iterator[Any]:
    """A private Postgres started with ``pgserver`` (dev dependency, Python < 3.13); stopped and deleted afterwards."""
    try:
        import pgserver
    except ImportError:
        raise SystemExit(
            "no Postgres to create a throwaway database on: pass --admin-database-url, or install the dev "
            'dependencies on Python < 3.13 (pip install -e ".[dev]") so pgserver can start a private one'
        ) from None
    pgdata = tempfile.mkdtemp(prefix="bdpg-metrics-")
    server = pgserver.get_server(pgdata)
    try:
        yield server
    finally:
        server.cleanup()
        shutil.rmtree(pgdata, ignore_errors=True)


@contextlib.contextmanager
def scratch_database(admin_url: str | None) -> Iterator[str]:
    """A throwaway database with ``db/schema.sql`` loaded; yields its DSN and drops it afterwards."""
    name = f"bd_metrics_{os.getpid()}_{int(time.time())}"
    with contextlib.ExitStack() as stack:
        if admin_url:
            admin_dsn = admin_url

            def dsn_for(database: str) -> str:
                return make_dsn(admin_url, dbname=database)

        else:
            server = stack.enter_context(private_pgserver())
            admin_dsn = server.get_uri()

            def dsn_for(database: str) -> str:
                return server.get_uri(database=database)

        admin = psycopg2.connect(admin_dsn)
        admin.autocommit = True
        try:
            admin.cursor().execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            try:
                dsn = dsn_for(name)
                loader = psycopg2.connect(dsn)
                try:
                    with loader, loader.cursor() as cur:
                        cur.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
                finally:
                    loader.close()
                yield dsn
            finally:
                admin.cursor().execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        finally:
            admin.close()


# =====================================================================================================
# Section 2: latency of GET /v1/datasets/{slug}/rows against a local, seeded API
# =====================================================================================================

@dataclass(frozen=True)
class Scenario:
    name: str
    path: str
    expect_rows: int | None  # rows the response must carry, checked on every request; None = not a rows endpoint


@dataclass
class LatencyResult:
    scenario: Scenario
    samples_ms: list[float]


@dataclass
class LatencyReport:
    results: list[LatencyResult]
    cold_ms: list[float]
    requests: int
    warmup: int
    blocks: list[tuple[str, list[float]]] = field(default_factory=list)  # building blocks timed in isolation
    environment: dict[str, str] = field(default_factory=dict)


def nearest_rank(samples: Sequence[float], percent: float) -> float:
    """The nearest-rank percentile: the smallest sample such that ``percent`` % of the samples are <= it."""
    if not samples:
        raise ValueError("no samples")
    if not 0 < percent <= 100:
        raise ValueError("percent must be in (0, 100]")
    ordered = sorted(samples)
    return ordered[max(math.ceil(percent / 100 * len(ordered)), 1) - 1]


def golden_rows(slug: str) -> list[dict[str, Any]]:
    return json.loads((GOLDEN / slug / "expected_clean.json").read_text(encoding="utf-8"))


def default_scenarios(first_page_cursor: str) -> list[Scenario]:
    """The timed requests. Expected row counts come from the golden files, never from the server's own answer."""
    mandi, aqi = f"/v1/datasets/{MANDI}/rows", f"/v1/datasets/{AQI}/rows"
    mandi_rows, aqi_rows = golden_rows(MANDI), golden_rows(AQI)
    filtered = sum(
        1 for row in mandi_rows
        if row["state"].lower() == "maharashtra" and row["arrival_date"] and "2024-01-05" <= row["arrival_date"] <= "2024-01-07"
    )
    assert filtered > 0, "the golden mandi data no longer has Maharashtra rows in range; update the scenario"
    return [
        Scenario("baseline: `GET /health` (no database, no Parquet)", "/health", None),
        Scenario(f"mandi, default (all {len(mandi_rows)} rows)", mandi, len(mandi_rows)),
        Scenario(f"aqi, default (all {len(aqi_rows)} rows)", aqi, len(aqi_rows)),
        Scenario(f"mandi, `state=Maharashtra` + date range ({filtered} row{'' if filtered == 1 else 's'})",
                 f"{mandi}?state=Maharashtra&from=2024-01-05&to=2024-01-07", filtered),
        Scenario("aqi, `limit=5`, second page (cursor)", f"{aqi}?limit=5&cursor={first_page_cursor}", min(5, len(aqi_rows) - 5)),
    ]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def running_api(dsn: str, clean_dir: Path, *, port: int | None = None, startup_seconds: float = 60.0) -> Iterator[int]:
    """Start the real API (uvicorn) on 127.0.0.1 (a free port unless ``port`` is given) against ``dsn``/``clean_dir``."""
    port = port or free_port()
    env = {
        **os.environ,
        "DATABASE_URL": dsn,
        "BHARATDATA_CLEAN_DIR": str(clean_dir),
        "BHARATDATA_REGISTRY_DIR": str(REGISTRY_DIR),
    }
    env.pop("BHARATDATA_ADMIN_TOKEN", None)
    # A latency run fires hundreds of requests from one address: the per-client rate limit would turn them into 429s.
    env["BHARATDATA_RATE_LIMIT_PER_MINUTE"] = "0"
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "bharatdata.api.main:app", "--host", "127.0.0.1", "--port", str(port),
             "--log-level", "warning"],
            env=env, cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + startup_seconds
            while True:
                if proc.poll() is not None:
                    log.seek(0)
                    raise RuntimeError(f"the API exited during start-up:\n{log.read().decode(errors='replace')[-2000:]}")
                try:
                    probe = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    probe.request("GET", "/health")
                    if probe.getresponse().status == 200:
                        probe.close()
                        break
                    probe.close()
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise RuntimeError(f"the API did not answer /health within {startup_seconds:.0f}s")
                time.sleep(0.1)
            yield port
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def timed_get(conn: http.client.HTTPConnection, path: str, expect_rows: int | None) -> float:
    """One request, in milliseconds. A non-200 answer or a wrong row count is an ERROR, never a (fast) sample."""
    start = time.perf_counter()
    conn.request("GET", path)
    response = conn.getresponse()
    body = response.read()
    elapsed = time.perf_counter() - start
    if response.status != 200:
        raise RuntimeError(f"GET {path} answered {response.status}, not 200: {body[:200]!r}")
    if expect_rows is not None:
        rows = len(json.loads(body)["rows"])
        if rows != expect_rows:
            raise RuntimeError(f"GET {path} returned {rows} rows, expected {expect_rows}")
    return elapsed * 1000


def first_page_cursor(port: int) -> str:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", f"/v1/datasets/{AQI}/rows?limit=5")
    body = json.loads(conn.getresponse().read())
    conn.close()
    cursor = body.get("next_cursor")
    if not cursor:
        raise RuntimeError("the AQI seed has no second page; the cursor scenario cannot run")
    return cursor


def measure_building_blocks(dsn: str, clean_dir: Path, *, repeats: int = 100, warmup: int = 10) -> list[tuple[str, list[float]]]:
    """Time, in this process and in isolation, the libraries calls a ``rows`` request is made of.

    They explain the order of magnitude of a request; they do not sum exactly to one (the API does more around them).
    """
    import duckdb

    snapshot_file = max((clean_dir / MANDI).glob("*.parquet"))  # names start with a UTC timestamp: the last is the newest
    shared = duckdb.connect()
    calls: list[tuple[str, Callable[[], Any]]] = [
        ("Postgres: open a connection and close it (psycopg2)", lambda: psycopg2.connect(dsn).close()),
        ("DuckDB: create a new in-memory database, `duckdb.connect()`, and close it", lambda: duckdb.connect().close()),
        ("DuckDB: read the whole mandi snapshot through an already-open connection",
         lambda: shared.execute("SELECT * FROM read_parquet(?)", [str(snapshot_file)]).fetchall()),
    ]
    results = []
    for label, call in calls:
        for _ in range(warmup):
            call()
        samples = []
        for _ in range(repeats):
            start = time.perf_counter()
            call()
            samples.append((time.perf_counter() - start) * 1000)
        results.append((label, samples))
    shared.close()
    return results


def measure(
    dsn: str, clean_dir: Path, *, requests: int, warmup: int, cold_runs: int, block_repeats: int = 100
) -> LatencyReport:
    """Cold: the first rows request after each of ``cold_runs`` fresh server starts. Warm: ``requests`` timed
    requests per scenario on one keep-alive connection after ``warmup`` untimed ones."""
    cold: list[float] = []
    for _ in range(cold_runs):
        with running_api(dsn, clean_dir) as port:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            cold.append(timed_get(conn, f"/v1/datasets/{MANDI}/rows", len(golden_rows(MANDI))))
            conn.close()
    results: list[LatencyResult] = []
    with running_api(dsn, clean_dir) as port:
        for scenario in default_scenarios(first_page_cursor(port)):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            for _ in range(warmup):
                timed_get(conn, scenario.path, scenario.expect_rows)
            samples = [timed_get(conn, scenario.path, scenario.expect_rows) for _ in range(requests)]
            conn.close()
            results.append(LatencyResult(scenario, samples))
    blocks = measure_building_blocks(dsn, clean_dir, repeats=block_repeats, warmup=min(10, block_repeats))
    return LatencyReport(results, cold, requests, warmup, blocks, environment_facts())


def package_version(name: str) -> str:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "not installed"


def environment_facts() -> dict[str, str]:
    cpu = ""
    with contextlib.suppress(OSError):
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                cpu = line.partition(":")[2].strip()
                break
    return {
        "OS": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "CPU": cpu or platform.processor() or "unknown",
        "logical CPUs": str(os.cpu_count()),
        "Python": platform.python_version(),
        "uvicorn / fastapi": f"{package_version('uvicorn')} / {package_version('fastapi')}",
        "duckdb / pyarrow": f"{package_version('duckdb')} / {package_version('pyarrow')}",
    }


def render_latency_section(report: LatencyReport, seed_steps: Sequence[SeedStep]) -> str:
    env = report.environment
    lines = [
        "## 2. Latency of `GET /v1/datasets/{slug}/rows` (local, seeded fixtures)",
        "",
        "### Method",
        "",
        "- **What is timed:** one HTTP request from a Python `http.client` connection to the real API (uvicorn, "
        "1 worker process, no proxy, no TLS) until the whole response body is read. Every response must be HTTP 200 "
        "with the expected number of rows, or the run stops; a failed request is never counted as a fast one.",
        f"- **Warm:** per scenario, {report.warmup} untimed warm-up requests, then **{report.requests} timed requests**, "
        f"one after another on one keep-alive connection (one client, no concurrency).",
        f"- **Cold:** the first `rows` request after each of {len(report.cold_ms)} fresh server starts (the server "
        f"already answers `/health`, so imports are done; the request pays for the first database connection, "
        f"registry load and Parquet read).",
        "- **Percentiles:** nearest-rank (p50 = the sample at rank ceil(0.50 n), p95 = ceil(0.95 n)).",
        "- **Where:** client and server on the same machine, loopback only, with a throwaway Postgres reached over a "
        "local socket. The API opens a new database connection per request (no pool), and that is included.",
        f"- **Data:** the snapshots seeded below, which are the golden fixtures: **{len(golden_rows(MANDI))} mandi rows "
        f"and {len(golden_rows(AQI))} AQI rows**. These files are tiny, so this measures the fixed cost of a request (HTTP, FastAPI, a Postgres lookup, DuckDB "
        "opening a Parquet file), **not** how latency grows with dataset size.",
        "",
        "### Machine",
        "",
        *[f"- {key}: {value}" for key, value in env.items()],
        "",
        "A shared development sandbox, not a dedicated or production-like host: expect noise, and expect different "
        "numbers anywhere else.",
        "",
        "### Warm requests (milliseconds)",
        "",
        "| scenario | n | min | p50 | p95 | max | mean |",
        "|---|---|---|---|---|---|---|",
    ]
    for result in report.results:
        s = result.samples_ms
        lines.append(
            f"| {result.scenario.name} | {len(s)} | {min(s):.2f} | {nearest_rank(s, 50):.2f} | {nearest_rank(s, 95):.2f} "
            f"| {max(s):.2f} | {sum(s) / len(s):.2f} |"
        )
    cold = report.cold_ms
    if cold:
        lines += [
            "",
            "### Cold first request (milliseconds)",
            "",
            f"{len(cold)} fresh server starts, first `mandi, default` request each: "
            + ", ".join(f"{value:.1f}" for value in cold)
            + f" (min {min(cold):.1f}, max {max(cold):.1f}). Too few samples for a percentile, so none is given.",
        ]
    else:
        lines += ["", "### Cold first request", "", "Not measured in this run (`--cold-runs 0`)."]
    if report.blocks:
        lines += [
            "",
            "### Where the time goes (building blocks, timed separately)",
            "",
            f"The same libraries the API calls, each timed on its own in this process ({len(report.blocks[0][1])} calls). "
            "The API creates a new DuckDB database and a new Postgres connection on every request, so both costs below "
            "are paid per request. These explain the order of magnitude; they do not add up exactly to a request.",
            "",
            "| building block | n | p50 | p95 |",
            "|---|---|---|---|",
        ]
        for label, samples in report.blocks:
            lines.append(f"| {label} | {len(samples)} | {nearest_rank(samples, 50):.2f} | {nearest_rank(samples, 95):.2f} |")
    lines += ["", "### What the seed did", "", "| # | dataset | fetch served | records fetched | snapshot |", "|---|---|---|---|---|"]
    for number, step in enumerate(seed_steps, 1):
        lines.append(f"| {number} | `{step.slug}` | {step.variant} | {step.records_fetched} | {step.snapshot_status} |")
    lines.append("")
    return "\n".join(lines)


# =====================================================================================================
# The report
# =====================================================================================================

DISCLAIMER = (
    "> **These are local, fixture-based numbers. They are NOT production measurements.** Everything below the "
    "sections named here was produced on a development machine from the repository's own golden fixtures, served "
    "through a mocked data.gov.in: no real government data was fetched, no deployed system was touched, and no "
    "figure here says anything about production traffic, real data volumes or the live service."
)


def render_report(sections: Sequence[str], *, fixture_sections: Sequence[str], command: str, now: datetime) -> str:
    head = ["# BharatData metrics", "", f"Generated {now:%Y-%m-%d %H:%M:%S} UTC by `{command}`.", ""]
    if fixture_sections:
        head += [DISCLAIMER, "", "Fixture-based sections: " + "; ".join(fixture_sections) + ".", ""]
    return "\n".join([*head, *sections]).rstrip() + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--demo", action="store_true",
                        help="report section 1 from a throwaway database seeded with the golden fixtures, not $DATABASE_URL")
    parser.add_argument("--latency", action="store_true", help="also time GET /v1/datasets/{slug}/rows on a local seeded API")
    parser.add_argument("--requests", type=int, default=DEFAULT_REQUESTS, help=f"timed requests per scenario (default {DEFAULT_REQUESTS})")
    parser.add_argument("--warmup", type=int, default=DEFAULT_WARMUP, help=f"untimed warm-up requests per scenario (default {DEFAULT_WARMUP})")
    parser.add_argument("--cold-runs", type=int, default=DEFAULT_COLD_RUNS, help=f"fresh server starts for the cold measurement (default {DEFAULT_COLD_RUNS}, 0 = skip)")
    parser.add_argument("--admin-database-url", help="Postgres server to create the throwaway database on (default: a private pgserver)")
    parser.add_argument("--clean-dir", help="clean zone to check (default: $BHARATDATA_CLEAN_DIR or ./data/clean); ignored by --demo")
    parser.add_argument("--output", help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.requests < 1 or args.warmup < 0 or args.cold_runs < 0:
        print("--requests must be at least 1; --warmup and --cold-runs cannot be negative", file=sys.stderr)
        return 2
    if not args.demo and not os.environ.get("DATABASE_URL", "").strip():
        print("DATABASE_URL is not set, so there is no database to report on. Set it, or use --demo for a throwaway "
              "database seeded from the golden fixtures.", file=sys.stderr)
        return 2

    os.environ.setdefault("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    from bharatdata.registry import load_registry

    registry = load_registry(REGISTRY_DIR)
    sections: list[str] = []
    fixture_sections: list[str] = []
    seed_steps: list[SeedStep] = []
    command = " ".join(["python scripts/metrics.py", *(shlex.quote(a) for a in (argv if argv is not None else sys.argv[1:]))])

    with tempfile.TemporaryDirectory(prefix="bd-metrics-") as work, contextlib.ExitStack() as stack:
        work_dir = Path(work)
        scratch_dsn: str | None = None
        scratch_clean = work_dir / "clean"
        if args.demo or args.latency:
            scratch_dsn = stack.enter_context(scratch_database(args.admin_database_url))
            conn = psycopg2.connect(scratch_dsn)
            try:
                seed_steps = seed_demo(conn, scratch_clean, work_dir / "raw")
            finally:
                conn.close()

        if args.demo:
            assert scratch_dsn is not None
            conn, clean_dir = psycopg2.connect(scratch_dsn), scratch_clean
            source = ("a throwaway local database seeded by this script with the real fetch -> clean -> snapshot "
                      "pipeline over the golden fixtures (mocked HTTP) — not real data.gov.in data")
            fixture_sections.append("section 1 (data)")
        else:
            conn = psycopg2.connect(os.environ["DATABASE_URL"].strip())
            clean_dir = Path(args.clean_dir or os.environ.get("BHARATDATA_CLEAN_DIR") or "data/clean")
            source = f"{describe_database(os.environ['DATABASE_URL'])}, clean zone `{clean_dir}`"
        try:
            data_report = collect_data_metrics(conn, clean_dir, registry)
        finally:
            conn.close()
        sections.append(render_data_section(data_report, source))

        if args.latency:
            assert scratch_dsn is not None
            latency = measure(scratch_dsn, scratch_clean, requests=args.requests, warmup=args.warmup, cold_runs=args.cold_runs)
            sections.append(render_latency_section(latency, seed_steps))
            fixture_sections.append("section 2 (latency)")

    report = render_report(sections, fixture_sections=fixture_sections, command=command, now=datetime.now(timezone.utc))
    print(report, end="")
    if args.output:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        partial.write_text(report, encoding="utf-8")
        partial.replace(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
