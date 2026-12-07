"""scripts/demo_serve.py: a fresh clone can see the API and the pages with fixture data, and leaves nothing behind.

A real process, a real uvicorn behind it, a real Postgres: it is the README's first command, so it is run as written
(a subprocess, then Ctrl-C).
"""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time

import psycopg2
import pytest
from conftest import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "demo_serve.py"
AQI, MANDI = "realtime-aqi-by-station", "daily-mandi-prices-agmarknet"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def get(port: int, path: str):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path)
    response = conn.getresponse()
    return response.status, response.getheaders(), response.read()


def wait_until_up(proc: subprocess.Popen, port: int, seconds: float = 90.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"the demo exited early with {proc.returncode}:\n{proc.stdout.read()}\n{proc.stderr.read()}")
        try:
            if get(port, "/health")[0] == 200:
                return
        except OSError:
            time.sleep(0.2)
    raise AssertionError("the demo did not come up in time")


def leftover_databases(pg_server) -> int:
    conn = psycopg2.connect(pg_server.get_uri())
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_database WHERE datname LIKE 'bd\\_metrics\\_%'")
            return cur.fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP], ids=["ctrl-c", "kill", "terminal closed"])
def test_the_demo_serves_fixture_data_then_cleans_up_however_it_is_stopped(pg_server, tmp_path, stop_signal):
    port = free_port()
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--port", str(port), "--admin-database-url", pg_server.get_uri()],
        cwd=tmp_path, env={**os.environ, "TMPDIR": str(tmp)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        wait_until_up(proc, port)
        assert leftover_databases(pg_server) == 1  # the throwaway database exists while it runs

        status, _, body = get(port, "/v1/datasets")
        listing = json.loads(body)
        assert status == 200 and sorted(d["slug"] for d in listing["datasets"]) == sorted([AQI, MANDI])

        status, _, body = get(port, f"/v1/datasets/{AQI}/rows?limit=3")
        rows = json.loads(body)
        assert status == 200 and len(rows["rows"]) == 3 and rows["next_cursor"]
        assert rows["licence"] and rows["attribution"] and rows["source"]  # fixture data still carries its attribution

        status, headers, page = get(port, f"/datasets/{MANDI}")
        assert status == 200 and b"Not a Government of India product" in page
        assert dict(headers)["content-type"].startswith("text/html")

        status, _, _ = get(port, "/v1/datasets/imd-rainfall")
        assert status == 404  # out-of-scope datasets stay out, in the demo too
    finally:
        proc.send_signal(stop_signal)
    stdout, stderr = proc.communicate(timeout=60)
    assert proc.returncode == 0, stderr
    assert "FIXTURE data" in stdout and f"http://127.0.0.1:{port}" in stdout and "not real data" in stdout
    assert "Stopped. The throwaway database and the seeded files are removed." in stdout
    assert leftover_databases(pg_server) == 0  # the database is gone,
    assert list(tmp.iterdir()) == []  # and so is the seeded clean zone
    try:
        get(port, "/health")
    except OSError:
        pass
    else:
        raise AssertionError("the API is still answering after the demo stopped")
