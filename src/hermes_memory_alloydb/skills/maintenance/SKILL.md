---
name: alloydb-ledger-query
description: Query private episodic memory (`hermes_events`) and governed institutional memory (Apache Iceberg tables like `public.iceberg_loop_traces`) on AlloyDB Express PG 18.
---

# AlloyDB Express Memory & Institutional Lakehouse Guide

1. **Private Episodic Memory (`alloydb_search_events` + `alloydb_read_window`):**
   - Use `alloydb_search_events(query=..., after="14d")` for your owner's personal chats, preferences, drafts, and verbatim history (4-channel RRF: full-text + trigram + BM25 + `text-embedding-005` semantic vector search).
   - Always follow up with `alloydb_read_window(session_id=..., around_seq_no=...)` to read verbatim surrounding context.

2. **Governed Institutional Memory (`alloydb_sql_query` on `USING iceberg` tables):**
   - Use `alloydb_sql_query` for team-wide autonomous loop traces, verified error fixes, postmortems, and project reliability/cost metrics stored in registered Apache Iceberg tables (such as `public.iceberg_loop_traces`).
   - Always include partition filters (e.g., `WHERE dt_day >= CURRENT_DATE - 30`), explicit column lists, and `LIMIT <= 50`.

## Example Read-Only SQL Queries

```sql
-- Check recent team failures & verified fixes for a project before starting work
SELECT dt_day, loop_type, outcome, error_signature, fix_summary, artifact_url
  FROM public.iceberg_loop_traces
 WHERE project_name = 'Project Alloy'
   AND dt_day >= CURRENT_DATE - 30
 ORDER BY dt_day DESC
 LIMIT 20;

-- Compare project reliability, latency, and token spend across autonomous loops
SELECT project_name,
       COUNT(*) AS runs,
       COUNT(*) FILTER (WHERE outcome = 'SUCCESS') AS successes,
       ROUND(AVG(duration_ms)) AS avg_ms,
       SUM(tokens_used) AS total_tokens
  FROM public.iceberg_loop_traces
 WHERE dt_day >= CURRENT_DATE - 30
 GROUP BY project_name
 ORDER BY runs DESC;
```
