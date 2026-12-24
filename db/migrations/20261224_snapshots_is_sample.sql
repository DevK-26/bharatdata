-- Migration: mark sample snapshots. For a database created from an OLDER db/schema.sql; a database created from
-- the current schema.sql already has the column. Safe to run more than once.
--
--   psql "$DATABASE_URL" -f db/migrations/20261224_snapshots_is_sample.sql
--
-- Every existing snapshot becomes is_sample = false, which is correct: until `python -m bharatdata.seed` existed,
-- the only way a snapshot came into being was the ingest pipeline.
ALTER TABLE snapshots ADD COLUMN IF NOT EXISTS is_sample boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN snapshots.is_sample IS 'true = illustrative sample data (python -m bharatdata.seed), not government data; labelled as such in every response.';
