-- ============================================================================
-- hermes-on-alloydb-express :: 001_schema.sql
--
-- Bitter-Lesson raw event ledger + L0 memory mirror + zero-GCS text file store
-- + optional >64 KB GCS media pointer registry on AlloyDB Express (PG 18).
--
-- Design invariants:
--   1. Append-only canonical event log (zero LLM extraction in the write path).
--   2. Strict tenant/profile isolation via ENABLE + FORCE ROW LEVEL SECURITY
--      keyed on transaction-local `app.tenant_profile`.
--   3. Cardinality restraint: NO `USING scann`, `USING hnsw`, or `USING bm25`
--      indexes here (<2,000 rows use exact `<=>` SIMD scan + B-tree/GIN).
--      Apply `002_optional_scann_and_bm25.sql` once `hermes_events >= 2,000`.
--   4. Storage-tier hygiene: text config/skills capped at <=64 KB in Postgres;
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

-- ============================================================================
-- 1. Sessions (L1 signposts + compaction/subagent lineage via ltree)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_sessions (
    session_id          TEXT NOT NULL,
    tenant_profile      TEXT NOT NULL,
    user_id             TEXT,
    user_name           TEXT,
    platform            TEXT NOT NULL DEFAULT 'cli',
    gateway_session_key TEXT,
    parent_session_id   TEXT,
    lineage_path        ltree,
    title               TEXT,
    title_source        TEXT,
    model               TEXT,
    cwd                 TEXT,
    summary             TEXT, -- Optional L1 signpost derived from raw events (rebuildable)
    message_count       INTEGER NOT NULL DEFAULT 0,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    last_active_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (tenant_profile, session_id),
    FOREIGN KEY (tenant_profile, parent_session_id)
        REFERENCES hermes_sessions (tenant_profile, session_id)
        ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_hermes_sessions_active
    ON hermes_sessions (tenant_profile, last_active_at DESC);

CREATE INDEX IF NOT EXISTS idx_hermes_sessions_platform
    ON hermes_sessions (tenant_profile, platform, last_active_at DESC);

CREATE INDEX IF NOT EXISTS idx_hermes_sessions_lineage
    ON hermes_sessions USING gist (lineage_path);

CREATE INDEX IF NOT EXISTS idx_hermes_sessions_title_trgm
    ON hermes_sessions USING gin (title gin_trgm_ops);

-- ============================================================================
-- 2. Immutable Raw Event Ledger (L2 single source of truth)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_events (
    event_id        UUID PRIMARY KEY DEFAULT uuidv7(),
    tenant_profile  TEXT NOT NULL,
    session_id      TEXT NOT NULL,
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
    UNIQUE (tenant_profile, session_id, seq_no),
    FOREIGN KEY (tenant_profile, session_id)
        REFERENCES hermes_sessions (tenant_profile, session_id)
        ON DELETE CASCADE
);

-- Add nullable `embedding vector(768)` column if `vector` extension is present.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
             WHERE table_name = 'hermes_events' AND column_name = 'embedding'
        ) THEN
            ALTER TABLE hermes_events ADD COLUMN embedding vector(768);
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_hermes_events_session_seq
    ON hermes_events (tenant_profile, session_id, seq_no);

CREATE INDEX IF NOT EXISTS idx_hermes_events_created
    ON hermes_events (tenant_profile, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_hermes_events_role_tool
    ON hermes_events (tenant_profile, role, tool_name, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_hermes_events_tsv_gin
    ON hermes_events USING gin (tsv_content);

CREATE INDEX IF NOT EXISTS idx_hermes_events_content_trgm
    ON hermes_events USING gin (content gin_trgm_ops);

-- ============================================================================
-- 3. Fail-Closed Pre-Compress Checkpoints (Hermes MemoryProvider API v2)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_checkpoints (
    checkpoint_id     UUID PRIMARY KEY DEFAULT uuidv7(),
    tenant_profile    TEXT NOT NULL,
    session_id        TEXT NOT NULL,
    agent_context     TEXT NOT NULL DEFAULT 'primary',
    transcript_sha256 TEXT NOT NULL,
    message_count     INTEGER NOT NULL,
    payload           JSONB NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (tenant_profile, session_id, transcript_sha256)
);

CREATE INDEX IF NOT EXISTS idx_hermes_checkpoints_session
    ON hermes_checkpoints (tenant_profile, session_id, created_at DESC);

-- ============================================================================
-- 4. L0 Hot Cache Memory Mirror (`MEMORY.md` / `USER.md`)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_memory_entries (
    entry_id        UUID PRIMARY KEY DEFAULT uuidv7(),
    tenant_profile  TEXT NOT NULL,
    target          TEXT NOT NULL CHECK (target IN ('memory', 'user')),
    entry_sha256    TEXT NOT NULL,
    content         TEXT NOT NULL,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    source_event_id UUID REFERENCES hermes_events (event_id) ON DELETE SET NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (tenant_profile, target, entry_sha256)
);

CREATE INDEX IF NOT EXISTS idx_hermes_memory_entries_active
    ON hermes_memory_entries (tenant_profile, target, is_active, updated_at DESC);

-- ============================================================================
-- 5. Zero-GCS Text Config & Skills Store (`$HERMES_HOME` text files <= 64 KB)
--    Persists SOUL.md, MEMORY.md, USER.md, config.yaml, cron JSON, skills/*.md
--    without requiring a GCS FUSE volume mount.
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_agent_files (
    tenant_profile  TEXT NOT NULL,
    rel_path        TEXT NOT NULL,
    content         TEXT NOT NULL,
    content_sha256  TEXT NOT NULL,
    byte_size       INTEGER NOT NULL CHECK (byte_size >= 0 AND byte_size <= 65536),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_profile, rel_path)
);

-- ============================================================================
-- 6. Media Registry (>64 KB Payload Gate: STUB_ONLY by default, GCS if enabled)
-- ============================================================================
CREATE TABLE IF NOT EXISTS hermes_media_objects (
    object_id       UUID PRIMARY KEY DEFAULT uuidv7(),
    tenant_profile  TEXT NOT NULL,
    session_id      TEXT,
    event_id        UUID REFERENCES hermes_events (event_id) ON DELETE SET NULL,
    object_sha256   TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('STUB_ONLY', 'UPLOADING', 'READY', 'FAILED')),
    gcs_uri         TEXT,
    content_type    TEXT NOT NULL,
    byte_size       BIGINT NOT NULL CHECK (byte_size >= 0),
    summary_text    TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (tenant_profile, object_sha256)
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
    ON hermes_media_objects (tenant_profile, session_id, status);

-- ============================================================================
-- 7. Strict Transaction-Local Row-Level Security (`FORCE ROW LEVEL SECURITY`)
--    Every transaction sets: SELECT set_config('app.tenant_profile', $1, true)
-- ============================================================================
DO $$
DECLARE
    tbl TEXT;
BEGIN
    FOREACH tbl IN ARRAY ARRAY[
        'hermes_sessions',
        'hermes_events',
        'hermes_checkpoints',
        'hermes_memory_entries',
        'hermes_agent_files',
        'hermes_media_objects'
    ]
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', tbl);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', tbl);
        EXECUTE format('DROP POLICY IF EXISTS %I ON %I', tbl || '_tenant_rls', tbl);
        EXECUTE format(
            'CREATE POLICY %I ON %I USING (tenant_profile = current_setting(''app.tenant_profile'', true)) WITH CHECK (tenant_profile = current_setting(''app.tenant_profile'', true))',
            tbl || '_tenant_rls',
            tbl
        );
    END LOOP;
END $$;
