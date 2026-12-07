"""The store layer: versioned snapshots of CLEANED data.

- ``content``   — deterministic content hash + canonical row order of cleaned records.
- ``parquet``   — typed, atomic, immutable Parquet files (the "clean zone").
- ``snapshots`` — ``snapshots`` table logic: a snapshot exists only when the hash changed.
- ``query``     — read side: filtered, cursor-paginated reads of a snapshot's Parquet via DuckDB.

Postgres keeps the metadata (one ``snapshots`` row per version); the data itself is the Parquet
file, queried in place. Nothing here talks to data.gov.in or to the raw zone.
"""
