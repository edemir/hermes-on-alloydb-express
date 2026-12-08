-- ============================================================================
-- hermes-on-alloydb-express :: 001_schema.sql
--
-- Single-owner Bitter-Lesson raw event ledger + L0 memory mirror + zero-GCS
-- text file store + optional >64 KB GCS media pointer registry on
-- Google Cloud AlloyDB Express (PostgreSQL 18).
--
-- Architecture:
--   1 person / project -> 1 Hermes profile -> 1 dedicated AlloyDB Express
--   cluster behind Google Cloud Run IAP (physical DB isolation; no RLS).
--
-- Design invariants:
--   1. Append-only canonical event log (zero LLM extraction in the write path).
--   2. Cardinality restraint: NO `USING scann`, `USING hnsw`, or `USING bm25`
--      indexes here (<2,000 rows use exact `<=>` SIMD scan + B-tree/GIN).
--      Apply `002_optional_scann_and_bm25.sql` once `hermes_events >= 2,000`.
--   3. Storage-tier hygiene: text config/skills capped at <=64 KB in Postgres;
--      binary payloads >64 KB never stored as BYTEA/base64 (either STUB_ONLY
--      in zero-GCS mode or `gcs_uri` pointer when GCS offload is enabled).
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS ltree;

-- Optional AlloyDB / pgvector extensions: enable when available without
-- breaking local vanilla PG 18 development or CI testing.
DO $$
BEGIN
    CREATE EXTENSION IF NOT EXISTS vector;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'vector extension not installed; semantic embedding column omitted/disabled: %', SQLERRM;
END $$;

DO $$
BEGIN
    CREATE EXTENSION IF NOT EXISTS google_ml_integration CASCADE;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'google_ml_integration extension not installed; in-DB embedding() disabled: %', SQLERRM;
END $$;

-- ============================================================================
-- 1. Sessions (L1 signposts + compaction/subagent lineage via ltree)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_sessions (
    session_id          TEXT PRIMARY KEY,
    user_id             TEXT,
    user_name           TEXT,
    platform            TEXT NOT NULL DEFAULT 'cli',
    gateway_session_key TEXT,
    parent_session_id   TEXT REFERENCES hermes_sessions (session_id) ON DELETE SET NULL,
    lineage_path        ltree,
    title               TEXT,
    title_source        TEXT,
    model               TEXT,
    cwd                 TEXT,
    summary             TEXT, -- Optional L1 signpost derived from raw events (rebuildable)
    message_count       INTEGER NOT NULL DEFAULT 0,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    last_active_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_hermes_sessions_active
    ON hermes_sessions (last_active_at DESC);

CREATE INDEX IF NOT EXISTS idx_hermes_sessions_platform
    ON hermes_sessions (platform, last_active_at DESC);

CREATE INDEX IF NOT EXISTS idx_hermes_sessions_lineage
    ON hermes_sessions USING gist (lineage_path);

CREATE INDEX IF NOT EXISTS idx_hermes_sessions_title_trgm
    ON hermes_sessions USING gin (title gin_trgm_ops);

-- ============================================================================
-- 2. Immutable Raw Event Ledger (L2 single source of truth)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_events (
    event_id        UUID PRIMARY KEY DEFAULT uuidv7(),
    session_id      TEXT NOT NULL REFERENCES hermes_sessions (session_id) ON DELETE CASCADE,
    seq_no          INTEGER NOT NULL,
    turn_number     INTEGER,
    role            TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool', 'system', 'checkpoint')),
    author_id       TEXT,
    author_name     TEXT,
    author_is_bot   BOOLEAN NOT NULL DEFAULT FALSE,
    tool_name       TEXT,
    tool_call_id    TEXT,
    content         TEXT NOT NULL,
    tool_calls      JSONB,
    metadata        JSONB NOT NULL DEFAULT '{}'::jsonb,
    content_sha256  TEXT NOT NULL,
    tsv_content     TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('english', coalesce(content, '') || ' ' || coalesce(tool_name, ''))
    ) STORED,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (session_id, seq_no)
);

-- Add nullable `embedding vector(768)` column (native dimension of `text-embedding-005`,
-- 4x smaller & faster than 3072-d) if `vector` extension is present, and idempotently
-- align any mismatched legacy dimension (e.g. vector(3072) -> vector(768)).
DO $$
DECLARE
    col_type TEXT;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        SELECT format_type(a.atttypid, a.atttypmod) INTO col_type
          FROM pg_attribute a
          JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public'
           AND c.relname = 'hermes_events'
           AND a.attname = 'embedding'
           AND NOT a.attisdropped;

        IF col_type IS NULL THEN
            ALTER TABLE hermes_events ADD COLUMN embedding vector(768);
        ELSIF col_type <> 'vector(768)' THEN
            DROP INDEX IF EXISTS idx_hermes_events_scann;
            ALTER TABLE hermes_events
                ALTER COLUMN embedding TYPE vector(768) USING NULL;
            RAISE NOTICE 'Aligned hermes_events.embedding from % to vector(768).', col_type;
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_hermes_events_session_seq
    ON hermes_events (session_id, seq_no);

CREATE INDEX IF NOT EXISTS idx_hermes_events_created
    ON hermes_events (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_hermes_events_role_tool
    ON hermes_events (role, tool_name, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_hermes_events_tsv_gin
    ON hermes_events USING gin (tsv_content);

CREATE INDEX IF NOT EXISTS idx_hermes_events_content_trgm
    ON hermes_events USING gin (content gin_trgm_ops);

-- ============================================================================
-- 3. Fail-Closed Pre-Compress Checkpoints (Hermes MemoryProvider API v2)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_checkpoints (
    checkpoint_id     UUID PRIMARY KEY DEFAULT uuidv7(),
    session_id        TEXT NOT NULL,
    agent_context     TEXT NOT NULL DEFAULT 'primary',
    transcript_sha256 TEXT NOT NULL,
    message_count     INTEGER NOT NULL,
    payload           JSONB NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (session_id, transcript_sha256)
);

CREATE INDEX IF NOT EXISTS idx_hermes_checkpoints_session
    ON hermes_checkpoints (session_id, created_at DESC);

-- ============================================================================
-- 4. L0 Hot Cache Memory Mirror (`MEMORY.md` / `USER.md`)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_memory_entries (
    entry_id        UUID PRIMARY KEY DEFAULT uuidv7(),
    target          TEXT NOT NULL CHECK (target IN ('memory', 'user')),
    entry_sha256    TEXT NOT NULL,
    content         TEXT NOT NULL,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    source_event_id UUID REFERENCES hermes_events (event_id) ON DELETE SET NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (target, entry_sha256)
);

CREATE INDEX IF NOT EXISTS idx_hermes_memory_entries_active
    ON hermes_memory_entries (target, is_active, updated_at DESC);

-- ============================================================================
-- 5. Zero-GCS Text Config & Skills Store (`$HERMES_HOME` text files <= 64 KB)
--    Persists SOUL.md, MEMORY.md, USER.md, config.yaml, cron JSON, skills/*.md
--    without requiring a GCS FUSE volume mount.
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_agent_files (
    rel_path        TEXT PRIMARY KEY,
    content         TEXT NOT NULL,
    content_sha256  TEXT NOT NULL,
    byte_size       INTEGER NOT NULL CHECK (byte_size >= 0 AND byte_size <= 65536),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

-- ============================================================================
-- 6. Media Registry (>64 KB Payload Gate: STUB_ONLY by default, GCS if enabled)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_media_objects (
    object_id       UUID PRIMARY KEY DEFAULT uuidv7(),
    session_id      TEXT,
    event_id        UUID REFERENCES hermes_events (event_id) ON DELETE SET NULL,
    object_sha256   TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL CHECK (status IN ('STUB_ONLY', 'UPLOADING', 'READY', 'FAILED')),
    gcs_uri         TEXT,
    content_type    TEXT NOT NULL,
    byte_size       BIGINT NOT NULL CHECK (byte_size >= 0),
    summary_text    TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
             WHERE table_name = 'hermes_media_objects' AND column_name = 'multimodal_embedding'
        ) THEN
            ALTER TABLE hermes_media_objects ADD COLUMN multimodal_embedding vector(1408);
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_hermes_media_session
    ON hermes_media_objects (session_id, status);
