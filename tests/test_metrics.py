"""scripts/metrics.py: the numbers it prints come from real rows and files, and "no data" never prints as zero.

Real Postgres, real Parquet, and (for the latency run) a real uvicorn process on 127.0.0.1. The seed runs the real
fetch -> clean -> snapshot chain over the golden fixtures through mocked HTTP, exactly as the script does.
"""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import sys
import threading
from datetime import datetime, timezone

import psycopg2
import pytest
from conftest import REGISTRY_DIR, REPO_ROOT

from bharatdata.ingest import runlog
from bharatdata.registry import load_registry
from bharatdata.sync_registry import upsert_entry

_spec = importlib.util.spec_from_file_location("bd_metrics_script", REPO_ROOT / "scripts" / "metrics.py")
metrics = importlib.util.module_from_spec(_spec)
sys.modules["bd_metrics_script"] = metrics  # dataclasses resolve their string annotations through sys.modules
_spec.loader.exec_module(metrics)

MANDI, AQI = metrics.MANDI, metrics.AQI


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("BHARATDATA_REGISTRY_DIR", str(REGISTRY_DIR))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("BHARATDATA_ADMIN_TOKEN", raising=False)


@pytest.fixture
def registry():
    return load_registry(REGISTRY_DIR)


@pytest.fixture
def seeded(pg_conn, tmp_path):
    """The script's own seed in a fresh database: returns (steps, clean_dir)."""
    clean = tmp_path / "clean"
    steps = metrics.seed_demo(pg_conn, clean, tmp_path / "raw")
    return steps, clean


def report_for(conn, clean_dir, registry=None):
    return metrics.collect_data_metrics(conn, clean_dir, registry)


def by_slug(report):
    return {m.slug: m for m in report.datasets}


def add_dataset(conn, registry, slug):
    with conn.cursor() as cur:
        dataset_id, _ = upsert_entry(cur, registry[slug])
    conn.commit()
    return dataset_id


def add_run(conn, dataset_id, status, records=0, error="boom"):
    run_id = runlog.start_run(conn, dataset_id)
    if status == "succeeded":
        runlog.finish_succeeded(conn, run_id, raw_paths=["p"], records_fetched=records)
    elif status == "failed":
        runlog.finish_failed(conn, run_id, error, records_fetched=records)
    return run_id


# --- percentiles ---------------------------------------------------------------------------------

def test_nearest_rank_percentiles_are_always_actual_samples():
    samples = [float(n) for n in range(1, 11)]
    assert metrics.nearest_rank(samples, 50) == 5.0  # rank ceil(0.5 * 10) = 5
    assert metrics.nearest_rank(samples, 95) == 10.0  # rank ceil(9.5) = 10
    assert metrics.nearest_rank(samples, 10) == 1.0
    assert metrics.nearest_rank(samples, 100) == 10.0


def test_nearest_rank_with_200_samples_is_the_190th_smallest_for_p95():
    samples = [float(n) for n in range(200, 0, -1)]  # unsorted on purpose
    assert metrics.nearest_rank(samples, 95) == 190.0 and metrics.nearest_rank(samples, 50) == 100.0


def test_nearest_rank_with_one_sample_is_that_sample():
    assert metrics.nearest_rank([3.5], 50) == metrics.nearest_rank([3.5], 95) == 3.5


@pytest.mark.parametrize("percent", [0, -1, 100.1, 250])
def test_nearest_rank_rejects_a_nonsense_percent(percent):
    with pytest.raises(ValueError):
        metrics.nearest_rank([1.0, 2.0], percent)


def test_nearest_rank_of_nothing_is_an_error_not_a_zero():
    with pytest.raises(ValueError):
        metrics.nearest_rank([], 50)


# --- small formatting helpers ------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("succeeded", "failed", "text"),
    [
        (0, 0, "n/a (no finished fetch runs)"),  # no data is not 0 %
        (5, 0, "100.0% (5 of 5)"),
        (3, 1, "75.0% (3 of 4)"),
        (0, 2, "0.0% (0 of 2)"),  # a real zero: two runs, both failed
        (1, 2, "33.3% (1 of 3)"),
    ],
)
def test_rate_text(succeeded, failed, text):
    assert metrics.rate_text(succeeded, failed) == text


@pytest.mark.parametrize(
    ("count", "text"), [(0, "0 bytes"), (1023, "1023 bytes"), (1024, "1.0 KiB"), (12800, "12.5 KiB"), (5 * 1024 * 1024, "5.0 MiB")]
)
def test_format_bytes(count, text):
    assert metrics.format_bytes(count) == text


def test_the_database_is_described_without_credentials_or_socket_paths():
    assert metrics.describe_database("postgresql://admin:hunter2@db.example.com:5433/prod") == "database `prod` on db.example.com:5433"
    assert metrics.describe_database("postgresql://u:pw@db.example.com/prod") == "database `prod` on db.example.com:5432"
    socket_text = metrics.describe_database("postgresql://postgres:@/mydb?host=/tmp/secret-dir")
    assert socket_text == "database `mydb` on a local socket"
    assert "hunter2" not in metrics.describe_database("host=h user=u password=hunter2 dbname=x")


# --- section 1 against a real database ---------------------------------------------------------------------

def test_an_empty_database_reports_that_there_is_nothing_not_zeroes(pg_conn, tmp_path, registry):
    report = report_for(pg_conn, tmp_path / "clean", registry)
    text = metrics.render_data_section(report, "an empty test database")
    assert report.datasets == [] and "nothing has been synced" in text
    assert "|" not in text and "%" not in text  # no table of zeroes, no invented rate
    assert "does not exist" in text  # the clean zone is not there either, and it says so
    assert report.registry_only == sorted(registry)  # all five are in the registry and not in the database


def test_the_seeded_pipeline_run_is_counted_exactly(pg_conn, seeded, registry):
    steps, clean = seeded
    assert [(s.slug, s.snapshot_status) for s in steps] == [
        (MANDI, "created"), (MANDI, "unchanged"), (MANDI, "created"), (AQI, "created"), (AQI, "unchanged"),
    ]
    report = by_slug(report_for(pg_conn, clean, registry))
    mandi, aqi = report[MANDI], report[AQI]
    assert (mandi.runs_succeeded, mandi.runs_failed, mandi.runs_running) == (3, 0, 0)
    assert mandi.records_fetched == 3 * 8 and mandi.snapshots == 2 and mandi.latest_snapshot_rows == 8
    assert (aqi.runs_succeeded, aqi.records_fetched, aqi.snapshots, aqi.latest_snapshot_rows) == (2, 2 * 11, 1, 11)
    for m in (mandi, aqi):
        assert (m.files.snapshots, m.files.present, m.files.missing, m.files.unreadable, m.files.row_count_mismatches) == (
            m.snapshots, m.snapshots, 0, 0, 0)
        assert m.published is True


def test_the_rendered_section_shows_those_numbers_and_the_snapshot_logic(pg_conn, seeded, registry):
    _, clean = seeded
    text = metrics.render_data_section(report_for(pg_conn, clean, registry), "a test database")
    mandi_row = next(line for line in text.splitlines() if line.startswith(f"| `{MANDI}`"))
    assert "3 (3 succeeded, 0 failed)" in mandi_row and "100.0% (3 of 3)" in mandi_row
    assert "| 24 |" in mandi_row and "| 2 |" in mandi_row and "2 of 2 present, row counts match" in mandi_row
    assert "All datasets together: fetch success rate 100.0% (5 of 5)." in text
    assert "`imd-rainfall`" in text and "never synced" in text  # registry entries that never reached the database
    assert "3 Parquet file(s)" in text


def test_failures_are_not_counted_as_records_and_running_runs_are_not_in_the_rate(pg_conn, tmp_path, registry):
    dataset_id = add_dataset(pg_conn, registry, MANDI)
    for records in (10, 20, 30):
        add_run(pg_conn, dataset_id, "succeeded", records)
    add_run(pg_conn, dataset_id, "failed", records=5)
    add_run(pg_conn, dataset_id, "running")
    m = by_slug(report_for(pg_conn, tmp_path / "clean", registry))[MANDI]
    assert (m.runs_succeeded, m.runs_failed, m.runs_running, m.records_fetched) == (3, 1, 1, 60)  # the failed run's 5 is not counted
    text = metrics.render_data_section(report_for(pg_conn, tmp_path / "clean", registry), "x")
    row = next(line for line in text.splitlines() if line.startswith(f"| `{MANDI}`"))
    assert "75.0% (3 of 4)" in row and "4 (3 succeeded, 1 failed); 1 still running" in row and "| 60 |" in row


def test_a_dataset_whose_every_run_failed_has_a_real_zero_rate_but_no_records_figure(pg_conn, tmp_path, registry):
    dataset_id = add_dataset(pg_conn, registry, AQI)
    add_run(pg_conn, dataset_id, "failed", error="DATA_GOV_IN_API_KEY is not set")
    add_run(pg_conn, dataset_id, "failed", error="DATA_GOV_IN_API_KEY is not set")
    text = metrics.render_data_section(report_for(pg_conn, tmp_path / "clean", registry), "x")
    row = next(line for line in text.splitlines() if line.startswith(f"| `{AQI}`"))
    assert "0.0% (0 of 2)" in row  # two runs happened and both failed: this zero is a measurement
    assert "n/a (no succeeded run)" in row  # but there is no records figure to give
    assert "none yet" in row and "n/a (no snapshots)" in row


def test_a_dataset_with_no_runs_says_so(pg_conn, tmp_path, registry):
    add_dataset(pg_conn, registry, MANDI)
    text = metrics.render_data_section(report_for(pg_conn, tmp_path / "clean", registry), "x")
    row = next(line for line in text.splitlines() if line.startswith(f"| `{MANDI}`"))
    assert "| none |" in row and "n/a (no finished fetch runs)" in row and "n/a (no succeeded run)" in row
    assert "All datasets together: fetch success rate n/a (no finished fetch runs)." in text


def test_an_unpublished_dataset_is_labelled_as_such(pg_conn, tmp_path, registry):
    add_dataset(pg_conn, registry, "imd-rainfall")
    text = metrics.render_data_section(report_for(pg_conn, tmp_path / "clean", registry), "x")
    assert "`imd-rainfall (not published)`" in text


def test_a_missing_snapshot_file_is_reported(pg_conn, seeded, registry):
    _, clean = seeded
    victim = sorted((clean / AQI).glob("*.parquet"))[0]
    victim.unlink()
    m = by_slug(report_for(pg_conn, clean, registry))[AQI]
    assert (m.files.present, m.files.missing) == (0, 1)
    assert "1 MISSING" in metrics.describe_files(m.files)


def test_a_damaged_snapshot_file_is_reported_as_unreadable(pg_conn, seeded, registry):
    _, clean = seeded
    victim = sorted((clean / AQI).glob("*.parquet"))[0]
    victim.write_bytes(victim.read_bytes()[:40])  # truncated: the Parquet footer is gone
    m = by_slug(report_for(pg_conn, clean, registry))[AQI]
    assert m.files.unreadable == 1 and "UNREADABLE" in metrics.describe_files(m.files)


def test_a_row_count_that_disagrees_with_the_file_is_reported(pg_conn, seeded, registry):
    _, clean = seeded
    with pg_conn.cursor() as cur:
        cur.execute("UPDATE snapshots SET row_count = row_count + 1 WHERE id = (SELECT max(id) FROM snapshots)")
    pg_conn.commit()
    reported = [m for m in report_for(pg_conn, clean, registry).datasets if m.files.row_count_mismatches]
    assert len(reported) == 1
    assert "disagrees with the database" in metrics.describe_files(reported[0].files)


def test_a_stored_path_that_leaves_the_clean_zone_is_never_opened(pg_conn, seeded, registry):
    _, clean = seeded
    with pg_conn.cursor() as cur:
        cur.execute("UPDATE snapshots SET parquet_path = '../../etc/passwd' WHERE id = (SELECT max(id) FROM snapshots)")
    pg_conn.commit()
    reported = [m for m in report_for(pg_conn, clean, registry).datasets if m.files.unreadable]
    assert len(reported) == 1 and reported[0].files.present == reported[0].files.snapshots - 1


def test_the_snapshot_time_is_shown_in_utc_whatever_the_session_time_zone_is(pg_dsn, seeded, registry):
    """Regression: a session in +05:30 once printed local time with a 'UTC' label."""
    _, clean = seeded
    # A start-up parameter, not SET TIME ZONE: it survives the rollback that read_only() does first.
    kolkata = psycopg2.connect(pg_dsn, options="-c TimeZone=Asia/Kolkata")
    try:
        with kolkata.cursor() as cur:
            cur.execute(
                "SELECT max(s.created_at) FROM snapshots s JOIN datasets d ON d.id = s.dataset_id WHERE d.slug = %s", (AQI,)
            )
            created = cur.fetchone()[0]
        kolkata.rollback()
        assert created.utcoffset().total_seconds() == 5.5 * 3600  # the session really is not in UTC
        text = metrics.render_data_section(report_for(kolkata, clean, registry), "x")
    finally:
        kolkata.close()
    assert f"11 rows, {created.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} UTC" in text


def test_collecting_metrics_cannot_change_the_database(pg_conn, seeded, registry):
    _, clean = seeded

    def fingerprint():
        with pg_conn.cursor() as cur:
            cur.execute("SELECT (SELECT count(*) FROM datasets), (SELECT count(*) FROM fetch_runs), (SELECT count(*) FROM snapshots)")
            return cur.fetchone()

    before = fingerprint()
    pg_conn.rollback()
    report_for(pg_conn, clean, registry)
    with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):  # the session it left behind is read only
        with pg_conn.cursor() as cur:
            cur.execute("DELETE FROM snapshots")
    pg_conn.rollback()
    pg_conn.set_session(readonly=False)
    assert fingerprint() == before


# --- seeding ------------------------------------------------------------------------------------------------

def test_seeding_touches_no_registry_file_and_never_writes_the_fake_resource_id_there(pg_conn, tmp_path):
    def registry_hash():
        return hashlib.sha256(b"".join(p.read_bytes() for p in sorted(REGISTRY_DIR.glob("*.yaml")))).hexdigest()

    before = registry_hash()
    metrics.seed_demo(pg_conn, tmp_path / "clean", tmp_path / "raw")
    assert registry_hash() == before
    assert metrics.FIXTURE_RESOURCE_ID not in "".join(p.read_text(encoding="utf-8") for p in REGISTRY_DIR.glob("*.yaml"))
    assert all(load_registry(REGISTRY_DIR)[s].resource_id is None for s in (MANDI, AQI))  # still unverified, still null


def test_the_seed_modifies_exactly_one_value_between_the_two_mandi_snapshots(pg_conn, seeded):
    from bharatdata.store import parquet

    _, clean = seeded
    entry = load_registry(REGISTRY_DIR)[MANDI]
    first, second = (parquet.read_records(p, entry.expected_schema) for p in sorted((clean / MANDI).glob("*.parquet")))
    differing = [(a, b) for a, b in zip(sorted(first, key=json.dumps), sorted(second, key=json.dumps)) if a != b]
    assert len(first) == len(second) == 8
    assert sorted(set(b["modal_price"] for _, b in differing)) == [1400.0]


# --- timing a request -------------------------------------------------------------------------------------

class _Handler(http.server.BaseHTTPRequestHandler):
    status, body = 200, b'{"rows": [{}, {}]}'

    def do_GET(self):
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(type(self).body)))
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *args):
        pass


@pytest.fixture
def tiny_server():
    handler = type("H", (_Handler,), {})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield handler, server.server_address[1]
    server.shutdown()
    server.server_close()


def connect(port):
    import http.client

    return http.client.HTTPConnection("127.0.0.1", port, timeout=5)


def test_a_good_request_is_timed_in_milliseconds(tiny_server):
    _, port = tiny_server
    elapsed = metrics.timed_get(connect(port), "/x", 2)
    assert 0 < elapsed < 5000


@pytest.mark.parametrize("status", [404, 500, 503])
def test_a_failed_request_is_an_error_never_a_fast_sample(tiny_server, status):
    handler, port = tiny_server
    handler.status = status
    with pytest.raises(RuntimeError, match=str(status)):
        metrics.timed_get(connect(port), "/x", 2)


def test_the_baseline_request_has_no_rows_to_check_but_must_still_be_a_200(tiny_server):
    handler, port = tiny_server
    handler.body = b'{"status": "ok"}'
    assert metrics.timed_get(connect(port), "/health", None) > 0
    handler.status = 500
    with pytest.raises(RuntimeError, match="500"):
        metrics.timed_get(connect(port), "/health", None)


def test_a_wrong_number_of_rows_is_an_error(tiny_server):
    _, port = tiny_server
    with pytest.raises(RuntimeError, match="returned 2 rows, expected 3"):
        metrics.timed_get(connect(port), "/x", 3)


def test_the_scenarios_expect_what_the_golden_files_contain_not_what_the_server_says():
    scenarios = metrics.default_scenarios("CURSOR")
    golden_mandi = json.loads((REPO_ROOT / "tests" / "golden" / MANDI / "expected_clean.json").read_text(encoding="utf-8"))
    golden_aqi = json.loads((REPO_ROOT / "tests" / "golden" / AQI / "expected_clean.json").read_text(encoding="utf-8"))
    in_range = [
        r for r in golden_mandi
        if r["state"].lower() == "maharashtra" and r["arrival_date"] and "2024-01-05" <= r["arrival_date"] <= "2024-01-07"
    ]
    assert in_range, "the golden data must have a matching row or the filter scenario proves nothing"
    # the first scenario is the /health baseline: no rows to expect
    assert [s.expect_rows for s in scenarios] == [None, len(golden_mandi), len(golden_aqi), len(in_range), 5]
    assert scenarios[0].path == "/health"
    assert scenarios[4].path.endswith("limit=5&cursor=CURSOR")
    assert all(s.path.startswith("/v1/datasets/") for s in scenarios[1:])  # everything after the baseline is a rows request


# --- the real API, a real process ------------------------------------------------------------------------------

def test_a_real_latency_run_against_the_seeded_api(pg_dsn, tmp_path):
    conn = psycopg2.connect(pg_dsn)
    try:
        steps = metrics.seed_demo(conn, tmp_path / "clean", tmp_path / "raw")
    finally:
        conn.close()
    report = metrics.measure(pg_dsn, tmp_path / "clean", requests=6, warmup=2, cold_runs=1, block_repeats=4)

    assert len(report.cold_ms) == 1 and report.cold_ms[0] > 0
    assert len(report.results) == 5 and report.results[0].scenario.path == "/health"
    assert len(report.blocks) == 3 and all(len(samples) == 4 and min(samples) > 0 for _, samples in report.blocks)
    for result in report.results:
        assert len(result.samples_ms) == 6 and all(v > 0 for v in result.samples_ms)
        p50, p95 = metrics.nearest_rank(result.samples_ms, 50), metrics.nearest_rank(result.samples_ms, 95)
        assert min(result.samples_ms) <= p50 <= p95 <= max(result.samples_ms)

    text = metrics.render_latency_section(report, steps)
    assert "**6 timed requests**" in text and "2 untimed warm-up requests" in text and "nearest-rank" in text
    assert "1 fresh server starts" in text and "Too few samples for a percentile" in text
    assert "p50" in text and "p95" in text and "8 mandi rows and 11 AQI rows" in text
    assert "not** how latency grows with dataset size" in text
    assert "baseline: `GET /health`" in text and "Where the time goes" in text
    assert "DuckDB: create a new in-memory database" in text and "paid per request" in text
    assert "| 5 | `realtime-aqi-by-station` | golden page again (nothing changed) | 11 | unchanged |" in text


def test_the_building_blocks_are_timed_with_the_libraries_the_api_uses(pg_conn, pg_dsn, tmp_path):
    metrics.seed_demo(pg_conn, tmp_path / "clean", tmp_path / "raw")
    blocks = metrics.measure_building_blocks(pg_dsn, tmp_path / "clean", repeats=3, warmup=1)
    labels = [label for label, _ in blocks]
    assert labels[0].startswith("Postgres") and labels[1].startswith("DuckDB: create a new") and labels[2].startswith("DuckDB: read")
    assert all(len(samples) == 3 and all(v > 0 for v in samples) for _, samples in blocks)


def test_the_blocks_labelled_as_connecting_really_connect_on_every_call(pg_conn, pg_dsn, tmp_path, monkeypatch):
    """The 'new database per call' rows must pay for a new connection each time, or they would measure nothing."""
    import duckdb

    metrics.seed_demo(pg_conn, tmp_path / "clean", tmp_path / "raw")
    calls = {"duckdb": 0, "postgres": 0}
    real_duckdb, real_pg = duckdb.connect, psycopg2.connect

    def counting_duckdb(*args, **kwargs):
        calls["duckdb"] += 1
        return real_duckdb(*args, **kwargs)

    def counting_pg(*args, **kwargs):
        calls["postgres"] += 1
        return real_pg(*args, **kwargs)

    monkeypatch.setattr(duckdb, "connect", counting_duckdb)
    monkeypatch.setattr(psycopg2, "connect", counting_pg)
    metrics.measure_building_blocks(pg_dsn, tmp_path / "clean", repeats=3, warmup=2)
    assert calls["postgres"] == 3 + 2  # one new connection per call, warm-up included
    assert calls["duckdb"] == 1 + (3 + 2)  # the one shared connection for the read block, plus one per call


def test_the_scenario_with_one_matching_row_says_row_not_rows():
    names = [s.name for s in metrics.default_scenarios("C")]
    assert any(name.endswith("(1 row)") for name in names) and not any("(1 rows)" in name for name in names)


def test_the_server_is_really_gone_when_the_block_ends(pg_dsn, tmp_path):
    """No uvicorn is left running on the machine after a measurement, even when the block raises."""
    import socket

    ports = []
    with pytest.raises(ZeroDivisionError):
        with metrics.running_api(pg_dsn, tmp_path) as port:
            ports.append(port)
            conn = connect(port)
            conn.request("GET", "/health")
            assert conn.getresponse().status == 200  # it was really up ...
            conn.close()
            raise ZeroDivisionError
    with pytest.raises(OSError):  # ... and now nothing listens there
        socket.create_connection(("127.0.0.1", ports[0]), timeout=1).close()


def test_a_server_that_does_not_answer_in_time_is_a_clear_error_not_a_hang(tmp_path):
    with pytest.raises(RuntimeError, match="did not answer /health"):
        with metrics.running_api("postgresql://nobody@127.0.0.1:1/none", tmp_path, startup_seconds=0.05):
            pass


def test_a_server_that_dies_during_start_up_is_reported_with_its_own_output(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(sys, "executable", shutil.which("false"))  # a "python" that exits at once, non-zero
    with pytest.raises(RuntimeError, match="exited during start-up"):
        with metrics.running_api("postgresql://nobody@127.0.0.1:1/none", tmp_path, startup_seconds=30):
            pass


# --- the whole command ------------------------------------------------------------------------------------------

def test_the_command_without_a_database_or_demo_is_a_usage_error(capsys):
    assert metrics.main([]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


@pytest.mark.parametrize("bad", [["--demo", "--requests", "0"], ["--demo", "--warmup", "-1"], ["--demo", "--cold-runs", "-2"]])
def test_nonsense_counts_are_a_usage_error(bad, capsys):
    assert metrics.main(bad) == 2


def test_demo_mode_writes_a_report_that_says_what_it_is(pg_server, tmp_path, capsys):
    out = tmp_path / "out" / "report.md"
    code = metrics.main(["--demo", "--admin-database-url", pg_server.get_uri(), "--output", str(out)])
    assert code == 0
    text = out.read_text(encoding="utf-8")
    assert text == capsys.readouterr().out  # the file is exactly what was printed
    assert "NOT production measurements" in text.splitlines()[4]
    assert "Fixture-based sections: section 1 (data)." in text
    assert "100.0% (3 of 3)" in text
    assert list(out.parent.glob("*.partial")) == []
    assert "python scripts/metrics.py --demo --admin-database-url" in text  # how to reproduce it


def test_the_report_on_a_configured_database_is_not_labelled_as_fixture_data(pg_dsn, seeded, monkeypatch, capsys):
    _, clean = seeded
    monkeypatch.setenv("DATABASE_URL", pg_dsn)
    assert metrics.main(["--clean-dir", str(clean)]) == 0
    text = capsys.readouterr().out
    assert "NOT production measurements" not in text and "Fixture-based sections" not in text
    assert "Source: database `bd_test_" in text  # which database, and nothing that could be a credential
    assert "postgres:" not in text and "host=" not in text and "password" not in text.lower()
    assert datetime.now(timezone.utc).strftime("%Y-%m-%d") in text
