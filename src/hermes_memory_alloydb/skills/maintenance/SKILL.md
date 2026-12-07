---
name: alloydb-ledger-query
description: Query your AlloyDB Express (PostgreSQL 18) raw event ledger effectively using hybrid search, verbatim window reads, and read-only SQL.
---

# AlloyDB Express Raw Event Ledger — Query Guide

Your past conversation turns, tool outputs, pre-compaction checkpoints, and L0 notes live verbatim in AlloyDB Express (PostgreSQL 18), automatically isolated to your active profile via Row-Level Security (`FORCE ROW LEVEL SECURITY`).

## Retrieval Playbook (Bitter Lesson Pattern)

1. **Start with `alloydb_search_events` or `alloydb_list_sessions`:**
   - Use `alloydb_search_events(query=..., after="14d")` for keywords, error codes, entity names, or concepts. It fuses BM25 (`pg_textsearch`), full-text `tsvector`, and `pg_trgm` fuzzy matching.
   - Use `exclude_session_ids` to iterate when a first search hits a noisy session.
2. **Always read verbatim context with `alloydb_read_window`:**
   - Never guess from a truncated snippet. Pass `session_id` + `around_seq_no` from a search hit to inspect exact surrounding user messages, assistant tool calls, and tool outputs.
3. **Escalate to `alloydb_sql_query` for structured, temporal, or cross-session questions:**
   - Only read-only `SELECT` / `WITH` queries are permitted (enforced by both validator and `SET LOCAL TRANSACTION READ ONLY`).
   - Tables available (all automatically RLS-filtered to your profile):
     - `hermes_sessions (session_id, platform, title, model, cwd, summary, parent_session_id, lineage_path, message_count, started_at, last_active_at)`
     - `hermes_events (event_id, session_id, seq_no, turn_number, role, author_name, tool_name, content, tool_calls, metadata, created_at)`
     - `hermes_checkpoints (checkpoint_id, session_id, agent_context, message_count, payload, created_at)`
     - `hermes_memory_entries (entry_id, target, content, is_active, updated_at)`
     - `hermes_media_objects (object_id, session_id, status, gcs_uri, content_type, byte_size, summary_text, created_at)`

## Example Read-Only SQL Queries

```sql
-- Find recent tool failures across all sessions
SELECT session_id, seq_no, tool_name, left(content, 200) AS preview, created_at
  FROM hermes_events
 WHERE role = 'tool'
   AND content ILIKE '%error%'
   AND created_at >= now() - interval '7 days'
 ORDER BY created_at DESC
 LIMIT 20;

-- Walk a compaction / subagent session lineage chain using ltree
SELECT session_id, parent_session_id, lineage_path::text, title, message_count
  FROM hermes_sessions
 WHERE lineage_path <@ (
     SELECT lineage_path FROM hermes_sessions WHERE session_id = 'my_root_session'
 )
 ORDER BY started_at ASC;
```
