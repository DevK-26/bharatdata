"""Container entry point: ``python -m bharatdata.serve``. Starts the API on ``$PORT`` (default 8000).

Why not a bare ``uvicorn ... --port 8000`` in the Dockerfile: hosts like Render choose the port and hand it over in
``$PORT``, and a hard-coded 8000 means the platform never finds the service. Unset ``PORT`` keeps the old behaviour
(8000), so ``docker run`` and local use are unchanged; docker-compose overrides the command and does not come here.

With ``BHARATDATA_SEED_ON_START=1`` (set in render.yaml only) it first runs :func:`bharatdata.seed.seed_on_start`,
which writes the sample snapshots' Parquet files back to a wiped, ephemeral disk. That step can never stop the
server from starting: if the database is down the API still boots and ``/health`` reports it.
"""

from __future__ import annotations

import logging
import os
import sys

import uvicorn

from bharatdata import seed

DEFAULT_PORT = 8000
APP = "bharatdata.api.main:app"


def port_from_env(env=os.environ) -> int:
    """``$PORT`` as an int; unset or empty means 8000; anything else that is not a port is a loud error."""
    raw = env.get("PORT", "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        raise SystemExit(f"PORT must be a number between 1 and 65535, got {raw!r}") from None
    if not 1 <= port <= 65535:
        raise SystemExit(f"PORT must be a number between 1 and 65535, got {raw!r}")
    return port


def seed_requested(env=os.environ) -> bool:
    return env.get(seed.SEED_ON_START_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    port = port_from_env()
    if seed_requested():
        outcomes = seed.seed_on_start()
        if outcomes is None:
            logging.getLogger(__name__).warning(
                "seed on start did not complete; starting anyway (see /health for the database state)"
            )
    uvicorn.run(APP, host="0.0.0.0", port=port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
