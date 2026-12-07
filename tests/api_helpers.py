"""Seeding helpers for the API / page tests: REAL snapshots in a REAL Postgres and REAL Parquet files.

The data is each connector's golden cleaned output (tests/golden/<slug>/expected_clean.json), written
through the real snapshot engine, so a test knows exactly which rows the API must return.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from conftest import REGISTRY_DIR
from bharatdata.ingest import runlog
from bharatdata.registry import DatasetEntry, load_registry
from bharatdata.store.snapshots import Snapshot, create_snapshot_if_changed
from bharatdata.sync_registry import upsert_entry

GOLDEN = Path(__file__).parent / "golden"
MANDI = "daily-mandi-prices-agmarknet"
AQI = "realtime-aqi-by-station"
OUT_OF_SCOPE = ["petrol-diesel-prices-by-city", "imd-rainfall", "pincode-directory"]


def real_entry(slug: str) -> DatasetEntry:
    return load_registry(REGISTRY_DIR)[slug]


def golden_clean(slug: str) -> list[dict[str, Any]]:
    return json.loads((GOLDEN / slug / "expected_clean.json").read_text(encoding="utf-8"))


def dataset_id_of(conn, entry: DatasetEntry) -> int:
    with conn.cursor() as cur:
        dataset_id, _ = upsert_entry(cur, entry)
    conn.commit()
    return dataset_id


def seed_snapshot(
    conn, entry: DatasetEntry, records: Sequence[dict[str, Any]], clean_dir: Path, *, with_run: bool = True
) -> Snapshot:
    """Snapshot ``records`` for ``entry`` (and log a succeeded run, so ``last_checked_at`` has a value)."""
    dataset_id = dataset_id_of(conn, entry)
    run_id = None
    if with_run:
        run_id = runlog.start_run(conn, dataset_id)
        runlog.finish_succeeded(conn, run_id, raw_paths=[], records_fetched=len(records))
    result = create_snapshot_if_changed(
        conn, dataset_id=dataset_id, entry=entry, records=list(records), fetch_run_id=run_id, clean_dir=clean_dir
    )
    return result.snapshot


def seed_golden(conn, slug: str, clean_dir: Path) -> Snapshot:
    return seed_snapshot(conn, real_entry(slug), golden_clean(slug), clean_dir)


def aqi_rows(count: int, *, station: str = "Station {i}") -> list[dict[str, Any]]:
    """``count`` distinct, valid, cleaned AQI rows (for tests that need more than a handful)."""
    return [
        {
            "country": "India", "state": "Delhi" if i % 2 else "Haryana", "city": "Delhi" if i % 2 else "Gurugram",
            "station": station.format(i=i), "last_update": f"2026-12-07T{i % 24:02d}:00:00",
            "pollutant_id": "PM2.5" if i % 3 else "PM10", "pollutant_min": float(i), "pollutant_max": float(i + 10),
            "pollutant_avg": float(i + 5), "aqi": i % 500, "aqi_category": "Poor",
        }
        for i in range(count)
    ]
