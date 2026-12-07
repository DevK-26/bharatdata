"""See the API and the dataset pages with FIXTURE data, on your own machine. Not real government data.

    python scripts/demo_serve.py                 # http://127.0.0.1:8000, Ctrl-C to stop

It starts a throwaway Postgres (``pgserver``, a dev dependency; Python < 3.13) or uses the server given with
``--admin-database-url``, runs the real fetch -> clean -> snapshot pipeline over the golden fixtures in tests/golden
through a MOCKED data.gov.in (no network), and serves the real API on top of the result. Everything it creates is
removed when you stop it. It exists so a fresh clone can show the product working before there is an API key or a
verified resource id; the numbers on the pages are the fixtures' numbers.
"""

from __future__ import annotations

import argparse
import contextlib
import signal
import sys
import tempfile
import time
from pathlib import Path

import metrics  # the sibling script: it owns the seeding and the API launcher
import psycopg2

DEFAULT_PORT = 8000


def _stop(signum, frame):
    """Ctrl-C, `kill` and a closed terminal all take the same road: unwind, so everything is cleaned up."""
    raise KeyboardInterrupt


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port on 127.0.0.1 (default {DEFAULT_PORT})")
    parser.add_argument("--admin-database-url", help="Postgres server to create the throwaway database on (default: a private pgserver)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Explicitly, not by default: a background job started from a non-interactive shell inherits "ignore SIGINT",
    # and SIGTERM / SIGHUP would otherwise kill the process before it could remove the database and stop the API.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop)
    try:
        with tempfile.TemporaryDirectory(prefix="bd-demo-") as work, contextlib.ExitStack() as stack:
            work_dir = Path(work)
            dsn = stack.enter_context(metrics.scratch_database(args.admin_database_url))
            conn = psycopg2.connect(dsn)
            try:
                steps = metrics.seed_demo(conn, work_dir / "clean", work_dir / "raw")
            finally:
                conn.close()
            port = stack.enter_context(metrics.running_api(dsn, work_dir / "clean", port=args.port))
            base = f"http://127.0.0.1:{port}"
            print(f"Seeded {len(steps)} fixture fetches (golden pages through a mocked data.gov.in; no network, not real data).")
            print(f"BharatData is up with FIXTURE data at {base}   (Ctrl-C to stop)")
            for path in ("/health", "/v1/datasets", f"/v1/datasets/{metrics.AQI}/rows?limit=3",
                         f"/datasets/{metrics.MANDI}", "/docs"):
                print(f"  {base}{path}")
            sys.stdout.flush()
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass  # every `with` above has unwound by now: the API is stopped, the database dropped, the files removed
    print("\nStopped. The throwaway database and the seeded files are removed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
