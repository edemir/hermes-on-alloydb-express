-- ============================================================================
-- hermes-on-alloydb-express :: 002_optional_scann_and_bm25.sql
--
-- Cardinality-Gated AlloyDB Express PostgreSQL 18 Accelerator Indexes
--
-- IMPORTANT ENGINEERING GUARDRAIL:
--   Do NOT apply ScaNN or BM25 indexes when `hermes_events` has < 2,000 rows.
--   Below 2,000 rows, exact sequential `<=>` SIMD scan + B-tree/GIN is < 2ms
--   with 100% recall and zero ANN/BM25 maintenance overhead.
--
--   This script checks actual table cardinality before creating BM25 / ScaNN
--   indexes and skips safely if the ledger is still small.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pg_textsearch;
CREATE EXTENSION IF NOT EXISTS rum;
CREATE EXTENSION IF NOT EXISTS alloydb_scann;
CREATE EXTENSION IF NOT EXISTS google_ml_integration;

-- RUM index attaching `created_at` to `tsv_content` for zero-heap-sort
-- phrase + recency event ordering (safe at any scale):
CREATE INDEX IF NOT EXISTS idx_hermes_events_rum_ts
    ON hermes_events
    USING rum (tsv_content rum_tsvector_addon_ops, created_at)
    WITH (attach = 'created_at', to = 'tsv_content');

-- Cardinality-gated BM25 (`pg_textsearch`) and ScaNN (`alloydb_scann`):
-- Reminder: `pg_textsearch` `<@>` returns NEGATIVE BM25 scores
-- (more negative = better match). Always query:
--   WHERE (content <@> $q) < 0 ORDER BY content <@> $q ASC LIMIT K
DO $$
DECLARE
    event_count BIGINT;
    embedded_count BIGINT;
BEGIN
    SELECT COUNT(*) INTO event_count FROM hermes_events;

    IF event_count >= 2000 THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes WHERE indexname = 'idx_hermes_events_bm25'
        ) THEN
            EXECUTE 'CREATE INDEX idx_hermes_events_bm25 ON hermes_events USING bm25 (content)';
            RAISE NOTICE 'Created BM25 index idx_hermes_events_bm25 (% rows).', event_count;
        END IF;
    ELSE
        RAISE NOTICE 'Skipping BM25 index: hermes_events has % rows (< 2,000 threshold).', event_count;
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'hermes_events' AND column_name = 'embedding'
    ) THEN
        EXECUTE 'SELECT COUNT(*) FROM hermes_events WHERE embedding IS NOT NULL' INTO embedded_count;
        IF embedded_count >= 2000 THEN
            -- For actively growing 2k-10k tables, enable dynamic maintenance
            -- (keep scann.allow_blocked_operations = off!).
            PERFORM set_config('scann.enable_index_maintenance', 'on', true);
            PERFORM set_config('scann.enable_index_with_insufficient_data', 'on', true);
            IF NOT EXISTS (
                SELECT 1 FROM pg_indexes WHERE indexname = 'idx_hermes_events_scann'
            ) THEN
                EXECUTE 'CREATE INDEX idx_hermes_events_scann ON hermes_events USING scann (embedding cosine) WITH (mode = ''AUTO'', quantizer = ''sq8'')';
                RAISE NOTICE 'Created ScaNN SQ8 index idx_hermes_events_scann (% embedded rows).', embedded_count;
            END IF;
        ELSE
            RAISE NOTICE 'Skipping ScaNN index: % embedded rows (< 2,000 threshold; using exact <=> scan).', embedded_count;
        END IF;
    END IF;
END $$;
